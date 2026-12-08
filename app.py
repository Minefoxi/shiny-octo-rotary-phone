import os
import base64
import tempfile
from flask import Flask, request, jsonify, send_file, after_this_request
import yt_dlp

app = Flask(__name__)

# Decode cookies from Render environment variable on startup
COOKIE_PATH = "/tmp/cookies.txt"
cookies_env = os.environ.get("YOUTUBE_COOKIES_B64", "").strip()

if cookies_env:
    try:
        # Strip accidental whitespace/newlines and auto-fix missing '=' padding
        cleaned = "".join(cookies_env.split())
        missing_padding = len(cleaned) % 4
        if missing_padding:
            cleaned += "=" * (4 - missing_padding)
        decoded_bytes = base64.b64decode(cleaned)
        with open(COOKIE_PATH, "wb") as f:
            f.write(decoded_bytes)
    except Exception:
        # Fallback: write raw text directly if plain cookies.txt was pasted
        with open(COOKIE_PATH, "w", encoding="utf-8") as f:
            f.write(cookies_env)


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
