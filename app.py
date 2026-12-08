import os
import tempfile
import urllib.parse
from flask import Flask, request, jsonify, send_file, after_this_request
import yt_dlp

app = Flask(__name__)

# 1. Health check endpoint for getServerUrl()
@app.route("/", methods=["GET"])
def health_check():
    return jsonify({"status": "online"}), 200

# 2. Metadata endpoint for getVideoDetails()
@app.route("/info", methods=["POST"])
def get_info():
    data = request.get_json(silent=True) or {}
    url = data.get("url")
    if not url:
        return jsonify({"error": "Missing URL"}), 400

    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
    }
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

# 3. Audio download endpoint for downloadToDrive()
@app.route("/download", methods=["POST"])
def download_audio():
    data = request.get_json(silent=True) or {}
    url = data.get("url")
    if not url:
        return jsonify({"error": "Missing URL"}), 400

    temp_dir = tempfile.mkdtemp()
    output_template = os.path.join(temp_dir, "%(id)s.%(ext)s")

    ydl_opts = {
        "format": "bestaudio/best",
        "outtmpl": output_template,
        "quiet": True,
        "postprocessors": [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }],
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            video_id = info.get("id")
            raw_title = info.get("title", "download")
            mp3_path = os.path.join(temp_dir, f"{video_id}.mp3")

        # Clean up the temporary file after sending it to Google Drive
        @after_this_request
        def cleanup(response):
            try:
                if os.path.exists(mp3_path):
                    os.remove(mp3_path)
                os.rmdir(temp_dir)
            except Exception:
                pass
            return response

        # Sanitize filename for HTTP headers (ASCII-safe)
        safe_title = "".join(c for c in raw_title if c.isalnum() or c in " -_").strip()
        file_name = f"{safe_title or 'download'}.mp3"

        response = send_file(
            mp3_path,
            mimetype="audio/mpeg",
            as_attachment=True,
            download_name=file_name
        )
        # Set the exact header your Apps Script looks for
        response.headers["X-File-Name"] = file_name
        return response

    except Exception as e:
        return jsonify({"error": str(e)}), 500

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    app.run(host="0.0.0.0", port=port)
