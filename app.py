import os
import base64
import re
import tempfile
from flask import Flask, request, jsonify, send_file, after_this_request
import yt_dlp

app = Flask(__name__)

COOKIE_PATH = "/tmp/cookies.txt"


# ---------------------------------------------------------------------------
# Cookie loading — robust against base64, urlsafe base64, and raw text.
# ---------------------------------------------------------------------------

def _looks_like_netscape(text):
    """True if text resembles a Netscape cookies.txt file."""
    if not text:
        return False
    first_line = text.split("\n", 1)[0] if text else ""
    if "Netscape HTTP Cookie File" in first_line:
        return True
    # Fallback: any early non-comment line with >=5 tabs looks like cookies.
    for line in text.split("\n")[:20]:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and stripped.count("\t") >= 5:
            return True
    return False


def _try_decode_base64(raw):
    """Try standard and urlsafe base64. Returns bytes or None."""
    cleaned = "".join(raw.split())
    if not cleaned:
        return None
    padded = cleaned + "=" * (-len(cleaned) % 4)
    for name, decoder, kwargs in (
        ("std",     base64.b64decode,         {"validate": True}),
        ("urlsafe", base64.urlsafe_b64decode, {}),
    ):
        try:
            decoded = decoder(padded, **kwargs)
            if decoded:
                print(f"[cookies] {name} base64 decode OK: {len(decoded)} bytes", flush=True)
                return decoded
        except Exception as e:
            print(f"[cookies] {name} base64 decode failed: {e}", flush=True)
    return None


def _load_cookies():
    raw = os.environ.get("YOUTUBE_COOKIES_B64", "").strip()
    print(f"[cookies] YOUTUBE_COOKIES_B64 length={len(raw)}", flush=True)
    if not raw:
        print("[cookies] env var is empty — running without cookies.", flush=True)
        return False
    print(f"[cookies] first 12 chars: {raw[:12]!r}", flush=True)

    # Strategy 1: base64 decode
    decoded_bytes = _try_decode_base64(raw)
    if decoded_bytes:
        try:
            text = decoded_bytes.decode("utf-8")
        except UnicodeDecodeError as e:
            print(f"[cookies] decoded bytes are not UTF-8: {e}", flush=True)
            text = None
        if text is not None:
            if _looks_like_netscape(text):
                with open(COOKIE_PATH, "w", encoding="utf-8") as f:
                    f.write(text)
                print(f"[cookies] WROTE via base64 ({len(text)} chars).", flush=True)
                return True
            print(f"[cookies] decoded text does NOT look like cookies. first 60: {text[:60]!r}",
                  flush=True)

    # Strategy 2: raw text (user pasted cookies.txt directly into the env var)
    if _looks_like_netscape(raw):
        with open(COOKIE_PATH, "w", encoding="utf-8") as f:
            f.write(raw)
        print(f"[cookies] WROTE via raw text ({len(raw)} chars).", flush=True)
        return True

    print("[cookies] COULD NOT interpret YOUTUBE_COOKIES_B64 — no cookie file written.",
          flush=True)
    return False


def _is_cookie_file_valid():
    if not os.path.exists(COOKIE_PATH):
        return False
    try:
        with open(COOKIE_PATH, "r", encoding="utf-8", errors="replace") as f:
            return _looks_like_netscape(f.read(500))
    except Exception:
        return False


# Run once at import. Never crash the app; yt-dlp just runs without cookies.
try:
    _cookies_ok = _load_cookies()
except Exception as e:
    print(f"[cookies] fatal during load: {e}", flush=True)
    _cookies_ok = False


def get_base_ydl_opts():
    opts = {"quiet": True, "no_warnings": True}
    if os.path.exists(COOKIE_PATH):
        if _is_cookie_file_valid():
            opts["cookiefile"] = COOKIE_PATH
        else:
            print(f"[cookies] {COOKIE_PATH} exists but is not Netscape format — "
                  f"ignoring it.", flush=True)
    return opts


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
    """Non-sensitive snapshot of cookie-loading state."""
    raw_env = os.environ.get("YOUTUBE_COOKIES_B64", "")
    stripped = raw_env.strip()
    out = {
        "env_var_length": len(raw_env),
        "env_var_stripped_length": len(stripped),
        "env_first_12": stripped[:12],
        "file_exists": os.path.exists(COOKIE_PATH),
    }
    if out["file_exists"]:
        try:
            with open(COOKIE_PATH, "rb") as f:
                content = f.read()
            out["file_size"] = len(content)
            try:
                text = content.decode("utf-8")
                out["file_utf8"] = True
                out["file_first_line"] = text.split("\n", 1)[0][:100]
                out["file_looks_netscape"] = _looks_like_netscape(text[:500])
            except UnicodeDecodeError:
                out["file_utf8"] = False
        except Exception as e:
            out["file_read_error"] = str(e)
    return jsonify(out), 200


@app.route("/reload-cookies", methods=["POST", "GET"])
def reload_cookies():
    ok = _load_cookies()
    return jsonify({
        "loaded": ok,
        "file_exists": os.path.exists(COOKIE_PATH),
        "valid": _is_cookie_file_valid(),
    }), 200


@app.route("/info", methods=["POST"])
def get_info():
    data = request.get_json(silent=True) or {}
    url = data.get("url")
    if not url:
        return jsonify({"error": "Missing URL"}), 400

    ydl_opts = get_base_ydl_opts()
    ydl_opts["skip_download"] = True

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            return jsonify({
                "title": info.get("title"),
                "author": info.get("uploader") or info.get("channel"),
                "thumbnail": info.get("thumbnail"),
                "duration": info.get("duration"),
            }), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/download", methods=["POST"])
def download_audio():
    data = request.get_json(silent=True) or {}
    url = data.get("url")
    if not url:
        return jsonify({"error": "Missing URL"}), 400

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
            info = ydl.extract_info(url, download=True)
            video_id = info.get("id")
            raw_title = info.get("title", "download")
            m4a_path = os.path.join(temp_dir, f"{video_id}.m4a")

        @after_this_request
        def cleanup(response):
            try:
                if os.path.exists(m4a_path):
                    os.remove(m4a_path)
                os.rmdir(temp_dir)
            except Exception:
                pass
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
        return jsonify({"error": str(e)}), 500


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    app.run(host="0.0.0.0", port=port)
