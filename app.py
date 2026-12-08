import os
import base64
import re
import tempfile
from flask import Flask, request, jsonify, send_file, after_this_request
import yt_dlp

app = Flask(__name__)

COOKIE_PATH = "/tmp/cookies.txt"


def _write_raw_cookies(raw: str) -> bool:
    """Write the env var as-is (Netscape cookies.txt text)."""
    try:
        with open(COOKIE_PATH, "w", encoding="utf-8") as f:
            f.write(raw)
        print(f"[cookies] Wrote raw text ({len(raw)} chars) to {COOKIE_PATH}.")
        return True
    except Exception as e:
        print(f"[cookies] Failed to write raw cookies: {e}")
        return False


def _load_cookies() -> bool:
    cookies_env = os.environ.get("YOUTUBE_COOKIES_B64", "").strip()

    if not cookies_env:
        print("[cookies] YOUTUBE_COOKIES_B64 not set — running without cookies.")
        return False

    # Guard 1: raw Netscape cookies.txt pasted directly into the env var.
    # A real cookies.txt starts with a '#' comment header and has tab-separated
    # columns. If either is present, treat the env var as plain text.
    looks_like_raw = cookies_env.startswith("#") or "\t" in cookies_env
    if looks_like_raw:
        print("[cookies] Detected raw cookies.txt content — using as-is.")
        return _write_raw_cookies(cookies_env)

    # Guard 2: strict base64 character check before we even try to decode.
    cleaned = "".join(cookies_env.split())
    if not re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", cleaned):
        print("[cookies] Env var is not valid base64 — treating as raw text.")
        return _write_raw_cookies(cookies_env)

    # Restore missing '=' padding.
    pad = len(cleaned) % 4
    if pad:
        cleaned += "=" * (4 - pad)

    try:
        # validate=True raises on any stray character — no silent stripping.
        decoded = base64.b64decode(cleaned, validate=True)
    except Exception as e:
        print(f"[cookies] Base64 decode failed ({e}) — treating as raw text.")
        return _write_raw_cookies(cookies_env)

    # Guard 3: cookies.txt is a UTF-8 text file. If the decoded bytes aren't
    # valid UTF-8, they can't be cookies — the base64 was coincidental garbage
    # (this is exactly the case that produced your 0xdd error).
    try:
        decoded.decode("utf-8")
    except UnicodeDecodeError as e:
        print(f"[cookies] Base64 decoded to non-UTF-8 data ({e}) — treating as raw text.")
        return _write_raw_cookies(cookies_env)

    try:
        with open(COOKIE_PATH, "wb") as f:
            f.write(decoded)
        print(f"[cookies] Loaded {len(decoded)} decoded bytes into {COOKIE_PATH}.")
        return True
    except Exception as e:
        print(f"[cookies] Failed to write decoded cookies: {e}")
        return False


_cookies_ok = _load_cookies()


def get_base_ydl_opts():
    opts = {
        "quiet": True,
        "no_warnings": True,
    }
    if os.path.exists(COOKIE_PATH):
        opts["cookiefile"] = COOKIE_PATH
    return opts


# 1. Health check endpoint (for Render health checks & Apps Script ping)
@app.route("/", methods=["GET"])
def health_check():
    return jsonify({
        "status": "online",
        "cookies_loaded": os.path.exists(COOKIE_PATH)
    }), 200


# 1b. Non-sensitive cookie-file snapshot for debugging
@app.route("/debug/cookies", methods=["GET"])
def debug_cookies():
    """Non-sensitive snapshot of the cookie file state — never echoes contents."""
    env_set = bool(os.environ.get("YOUTUBE_COOKIES_B64", "").strip())
    if not os.path.exists(COOKIE_PATH):
        return jsonify({"exists": False, "env_set": env_set}), 200
    try:
        with open(COOKIE_PATH, "rb") as f:
            raw = f.read()
        utf8_ok = True
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            utf8_ok = False
            text = ""
        first_line = text.splitlines()[0] if text else ""
        return jsonify({
            "exists": True,
            "env_set": env_set,
            "size_bytes": len(raw),
            "utf8_valid": utf8_ok,
            "starts_with_hash": first_line.startswith("#"),
            "line_count": text.count("\n") if text else 0,
            "header_preview": first_line[:40] if first_line.startswith("#") else "",
        }), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# 2. Metadata endpoint for getVideoDetails()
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
                "duration": info.get("duration")
            }), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# 3. M4A audio download endpoint for downloadToDrive()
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
            download_name=file_name
        )
        response.headers["X-File-Name"] = file_name
        return response

    except Exception as e:
        return jsonify({"error": str(e)}), 500


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    app.run(host="0.0.0.0", port=port)
