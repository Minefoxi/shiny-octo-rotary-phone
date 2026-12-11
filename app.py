import os
import json
import shutil
import tempfile
import urllib.parse
import urllib.request
from flask import Flask, request, jsonify, send_file, after_this_request
import yt_dlp

app = Flask(__name__)

COOKIE_PATH = "/tmp/cookies.txt"


# ---------------------------------------------------------------------------
# Cookie loading — Reads plain text directly from YOUTUBE_COOKIES
# ---------------------------------------------------------------------------

def _looks_like_netscape(text):
    """True if text resembles a Netscape cookies.txt file."""
    if not text:
        return False
    first_line = text.split("\n", 1)[0]
    if "Netscape HTTP Cookie File" in first_line or "HTTP Cookie File" in first_line:
        return True
    for line in text.split("\n")[:20]:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and stripped.count("\t") >= 5:
            return True
    return False


def _load_cookies():
    raw = os.environ.get("YOUTUBE_COOKIES", "").strip()
    print(f"[cookies] YOUTUBE_COOKIES length={len(raw)}", flush=True)

    if not raw:
        print("[cookies] YOUTUBE_COOKIES env var is empty — running without cookies.", flush=True)
        return False

    normalized = raw.replace("\r\n", "\n").replace("\r", "\n")
    if "\n" not in normalized and "\\n" in normalized:
        normalized = normalized.replace("\\n", "\n")

    if not _looks_like_netscape(normalized):
        print(
            f"[cookies] Text does NOT look like Netscape format. First 80 chars: {normalized[:80]!r}",
            flush=True,
        )
        return False

    with open(COOKIE_PATH, "w", encoding="utf-8", newline="\n") as f:
        f.write(normalized)
        if not normalized.endswith("\n"):
            f.write("\n")

    print(f"[cookies] WROTE plain-text cookies ({len(normalized)} chars) to {COOKIE_PATH}.", flush=True)
    return True


def _is_cookie_file_valid():
    if not os.path.exists(COOKIE_PATH):
        return False
    try:
        with open(COOKIE_PATH, "r", encoding="utf-8", errors="replace") as f:
            return _looks_like_netscape(f.read(1000))
    except Exception:
        return False


try:
    _cookies_ok = _load_cookies()
except Exception as e:
    print(f"[cookies] fatal during load: {e}", flush=True)
    _cookies_ok = False


def get_base_ydl_opts():
    opts = {
        "quiet": True,
        "no_warnings": True,
        'writethumbnail': True,  # Required for EmbedThumbnail to work in Python API
        'postprocessors': [
            {
                'key': 'FFmpegExtractAudio',
                'preferredcodec': 'm4a',
            },
            {
                'key': 'FFmpegThumbnailsConvertor',
                'format': 'jpg',  # Converts WebP thumbnail to JPG
            },
            {
                'key': 'FFmpegMetadata',
                'add_metadata': True,
            },
            {
                'key': 'EmbedThumbnail',  # Injects the JPG into the M4A
                'already_have_thumbnail': False,
            },
        ],
    }
    if os.path.exists(COOKIE_PATH):
        if _is_cookie_file_valid():
            opts["cookiefile"] = COOKIE_PATH
        else:
            print(
                f"[cookies] {COOKIE_PATH} exists but is not Netscape format — ignoring.",
                flush=True,
            )
    return opts


# ---------------------------------------------------------------------------
# URL helpers
# ---------------------------------------------------------------------------

def _normalize_youtube_url(url):
    """
    Accepts any of:
      - full URL:    https://www.youtube.com/watch?v=ID   or  https://youtu.be/ID
      - bare ID:     dQw4w9WgXcQ                          (11 chars)
      - path frag:   watch?v=ID   /   /watch?v=ID
    Returns a full https://www.youtube.com/... URL, or None if it can't be parsed.
    """
    if not url:
        return None
    url = url.strip()
    if not url:
        return None
    if url.startswith(("http://", "https://")):
        return url
    # Bare 11-char YouTube video ID
    if len(url) == 11 and all(c.isalnum() or c in "-_" for c in url):
        return f"https://www.youtube.com/watch?v={url}"
    # Path fragment such as "watch?v=ID" or "/watch?v=ID"
    return f"https://www.youtube.com/{url.lstrip('/')}"


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route("/", methods=["GET"])
def health_check():
    return jsonify({
        "status": "online",
        "cookies_loaded": os.path.exists(COOKIE_PATH),
        "cookies_valid": _is_cookie_file_valid(),
    }), 200


@app.route("/debug/cookies", methods=["GET"])
def debug_cookies():
    """Non-sensitive snapshot: shows line count and format validity, never cookie values."""
    raw = os.environ.get("YOUTUBE_COOKIES", "").strip()
    lines = [l for l in raw.splitlines() if l.strip()]
    cookie_lines = [l for l in lines if not l.startswith("#") and "\t" in l]

    out = {
        "env_var_len": len(raw),
        "total_lines": len(lines),
        "cookie_entries_count": len(cookie_lines),
        "file_exists": os.path.exists(COOKIE_PATH),
        "cookies_valid": _is_cookie_file_valid(),
    }

    if out["file_exists"]:
        out["file_size"] = os.path.getsize(COOKIE_PATH)

    return jsonify(out), 200


@app.route("/reload-cookies", methods=["POST", "GET"])
def reload_cookies():
    ok = _load_cookies()
    return jsonify({
        "loaded": ok,
        "file_exists": os.path.exists(COOKIE_PATH),
        "valid": _is_cookie_file_valid(),
    }), 200


@app.route("/info", methods=["GET", "POST"])
def get_info():
    data = request.get_json(silent=True) or {}
    url = data.get("url") or request.form.get("url") or request.args.get("url")
    if not url:
        return jsonify({"error": "Missing URL"}), 400

    full_url = _normalize_youtube_url(url)
    if not full_url:
        return jsonify({"error": "Invalid URL"}), 400

    # 1. Fast, zero-memory oEmbed lookup — no yt-dlp startup.
    #    Correct endpoint: https://www.youtube.com/oembed?url=<encoded>&format=json
    try:
        oembed_url = "https://www.youtube.com/oembed?" + urllib.parse.urlencode({
            "url": full_url,
            "format": "json",
        })
        req = urllib.request.Request(
            oembed_url,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            meta = json.loads(resp.read().decode("utf-8"))
            author = meta.get("author_name")
            # Return both 'author' and 'uploader' so the Apps Script frontend
            # works whether it reads data.author or data.uploader.
            return jsonify({
                "title": meta.get("title"),
                "author": author,
                "uploader": author,
                "thumbnail": meta.get("thumbnail_url"),
                "duration": None,  # oEmbed doesn't expose duration
            }), 200
    except Exception as e:
        print(f"[info] oEmbed failed, falling back to yt-dlp: {e}", flush=True)

    # 2. Fallback to yt-dlp for age-restricted / private videos or duration.
    ydl_opts = get_base_ydl_opts()
    ydl_opts.update({
        "skip_download": True,
        "noplaylist": True,
        "extractor_args": {"youtube": {"skip": ["dash", "hls"]}},
    })

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(full_url, download=False)
            author = info.get("uploader") or info.get("channel")
            return jsonify({
                "title": info.get("title"),
                "author": author,
                "uploader": author,
                "thumbnail": info.get("thumbnail"),
                "duration": info.get("duration"),
            }), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/download", methods=["GET", "POST"])
def download_audio():
    data = request.get_json(silent=True) or {}
    url = data.get("url") or request.form.get("url") or request.args.get("url")
    if not url:
        return jsonify({"error": "Missing URL"}), 400

    full_url = _normalize_youtube_url(url)
    if not full_url:
        return jsonify({"error": "Invalid URL"}), 400

    temp_dir = tempfile.mkdtemp()
    output_template = os.path.join(temp_dir, "%(id)s.%(ext)s")

    ydl_opts = get_base_ydl_opts()
    ydl_opts.update({
        "format": "bestaudio[ext=m4a]/bestaudio/best",
        "outtmpl": output_template,
        "postprocessors": [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "m4a",
            "preferredquality": "192",
        }],
    })

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(full_url, download=True)
            video_id = info.get("id")
            raw_title = info.get("title", "download")
            m4a_path = os.path.join(temp_dir, f"{video_id}.m4a")

        @after_this_request
        def cleanup(response):
            shutil.rmtree(temp_dir, ignore_errors=True)
            return response

        safe_title = "".join(c for c in raw_title if c.isalnum() or c in " -_").strip()
        file_name = f"{safe_title or 'download'}.m4a"

        response = send_file(
            m4a_path,
            mimetype="audio/mp4",
            as_attachment=True,
            download_name=file_name,
        )
        response.headers["X-File-Name"] = file_name
        return response

    except Exception as e:
        shutil.rmtree(temp_dir, ignore_errors=True)
        return jsonify({"error": str(e)}), 500


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    app.run(host="0.0.0.0", port=port)
