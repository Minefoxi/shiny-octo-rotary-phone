import os
import base64
import tempfile
from flask import Flask, request, jsonify, send_file, after_this_request
import yt_dlp

app = Flask(__name__)

COOKIE_PATH = "/tmp/cookies.txt"


# ---------------------------------------------------------------------------
# Cookie loading — UTF-8 first, Latin-1 fallback per line, drop garbage lines.
# ---------------------------------------------------------------------------

def _looks_like_netscape(text):
    """True if text resembles a Netscape cookies.txt file."""
    if not text:
        return False
    first_line = text.split("\n", 1)[0] if text else ""
    if "Netscape HTTP Cookie File" in first_line:
        return True
    for line in text.split("\n")[:20]:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and stripped.count("\t") >= 5:
            return True
    return False


def _byte_is_text(b):
    """
    Plausible text byte in a cookies.txt file:
      - tab (0x09)
      - printable ASCII (0x20-0x7E)
      - printable Latin-1 (0xA0-0xFF)
    Rejects NULs, other control chars, DEL, and C1 controls (0x80-0x9F).
    """
    return b == 0x09 or 0x20 <= b <= 0x7E or 0xA0 <= b <= 0xFF


def _scan_and_salvage(decoded_bytes):
    """
    Line-by-line decode:
      - UTF-8 if possible
      - Latin-1 if every byte is text-plausible
      - Drop the line if it contains genuine garbage
    Returns (text, report_dict).
    """
    report = {
        "utf8_lines": 0,
        "latin1_lines": 0,
        "dropped_lines": 0,
        "dropped_details": [],
        "first_bad_offset": None,
        "first_bad_byte_hex": None,
        "first_bad_class": None,
    }

    lines = decoded_bytes.split(b"\n")
    byte_offset = 0
    out = []

    for lineno, line in enumerate(lines, start=1):
        line_len = len(line) + 1  # include the '\n' we split on
        trailing_cr = line.endswith(b"\r")
        core = line[:-1] if trailing_cr else line

        if not core:
            out.append("")
            byte_offset += line_len
            continue

        # 1. UTF-8 attempt for the whole line
        try:
            text = core.decode("utf-8")
            report["utf8_lines"] += 1
            out.append(text + ("\r" if trailing_cr else ""))
            byte_offset += line_len
            continue
        except UnicodeDecodeError as e:
            if report["first_bad_offset"] is None:
                report["first_bad_offset"] = byte_offset + e.start
                bad = core[e.start]
                report["first_bad_byte_hex"] = f"0x{bad:02x}"
                report["first_bad_class"] = (
                    "latin1-text" if _byte_is_text(bad) else "garbage"
                )

        # 2. Latin-1 attempt (only if every byte is plausible text)
        if all(_byte_is_text(b) for b in core):
            text = core.decode("latin-1")
            report["latin1_lines"] += 1
            out.append(text + ("\r" if trailing_cr else ""))
            byte_offset += line_len
            continue

        # 3. Genuine garbage — drop the line
        bad = [(j, b) for j, b in enumerate(core) if not _byte_is_text(b)]
        report["dropped_lines"] += 1
        report["dropped_details"].append({
            "line": lineno,
            "bad_count": len(bad),
            "bad_hex": " ".join(f"{b:02x}" for _, b in bad[:8]),
            "preview": core[:80].decode("latin-1", errors="replace"),
        })
        byte_offset += line_len

    return "\n".join(out), report


def _try_decode_base64(raw):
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
                print(f"[cookies] {name} base64 decode OK: {len(decoded)} bytes",
                      flush=True)
                return decoded
        except Exception as e:
            print(f"[cookies] {name} base64 decode failed: {e}", flush=True)
    return None


def _write_cookie_file(text, source_label):
    with open(COOKIE_PATH, "w", encoding="utf-8") as f:
        f.write(text)
    print(f"[cookies] WROTE via {source_label} ({len(text)} chars).", flush=True)


def _load_cookies():
    raw = os.environ.get("YOUTUBE_COOKIES_B64", "").strip()
    print(f"[cookies] YOUTUBE_COOKIES_B64 length={len(raw)}", flush=True)
    if not raw:
        print("[cookies] env var is empty — running without cookies.", flush=True)
        return False
    print(f"[cookies] first 12 chars: {raw[:12]!r}", flush=True)

    # Strategy 1: base64 decode
    decoded = _try_decode_base64(raw)
    if decoded:
        # 1a. Full UTF-8 fast path
        try:
            text_full = decoded.decode("utf-8")
            if _looks_like_netscape(text_full):
                _write_cookie_file(text_full, "base64 UTF-8")
                return True
            print(
                f"[cookies] UTF-8 decode OK but not Netscape format. "
                f"first 80: {text_full[:80]!r}",
                flush=True,
            )
        except UnicodeDecodeError:
            pass  # fall through to salvage

        # 1b. Line-by-line salvage (UTF-8 → Latin-1 → drop)
        text, report = _scan_and_salvage(decoded)
        print(
            f"[cookies] salvage: utf8={report['utf8_lines']} "
            f"latin1={report['latin1_lines']} dropped={report['dropped_lines']}",
            flush=True,
        )
        if report["first_bad_offset"] is not None:
            print(
                f"[cookies] first bad byte at offset {report['first_bad_offset']} "
                f"= {report['first_bad_byte_hex']} "
                f"({report['first_bad_class']})",
                flush=True,
            )
        for d in report["dropped_details"]:
            print(
                f"[cookies]   dropped line {d['line']}: "
                f"{d['bad_count']} bad bytes [{d['bad_hex']}] "
                f"preview={d['preview']!r}",
                flush=True,
            )

        if _looks_like_netscape(text):
            _write_cookie_file(text, "salvage")
            return True
        print(
            f"[cookies] salvage result does NOT look like Netscape. "
            f"first 80: {text[:80]!r}",
            flush=True,
        )

    # Strategy 2: env var contains raw cookies.txt text (no base64)
    if _looks_like_netscape(raw):
        _write_cookie_file(raw, "raw env text")
        return True

    print(
        "[cookies] COULD NOT recover cookies from YOUTUBE_COOKIES_B64. "
        "Re-generate: `base64 -w 0 cookies.txt` (Linux) / "
        "`base64 -i cookies.txt` (Mac), then paste into the Render env var.",
        flush=True,
    )
    return False


def _is_cookie_file_valid():
    if not os.path.exists(COOKIE_PATH):
        return False
    try:
        with open(COOKIE_PATH, "r", encoding="utf-8", errors="replace") as f:
            return _looks_like_netscape(f.read(500))
    except Exception:
        return False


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
            print(
                f"[cookies] {COOKIE_PATH} exists but is not Netscape format — ignoring.",
                flush=True,
            )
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
    """Non-sensitive snapshot: shows WHERE base64/UTF-8 fails, never values."""
    raw = os.environ.get("YOUTUBE_COOKIES_B64", "")
    cleaned = "".join(raw.split())
    out = {
        "env_var_len": len(raw),
        "env_var_stripped_len": len(cleaned),
        "env_first_16": cleaned[:16],
        "file_exists": os.path.exists(COOKIE_PATH),
    }

    if cleaned:
        try:
            padded = cleaned + "=" * (-len(cleaned) % 4)
            decoded = base64.b64decode(padded, validate=True)
            out["decoded_bytes"] = len(decoded)

            try:
                decoded.decode("utf-8")
                out["full_utf8_valid"] = True
            except UnicodeDecodeError as e:
                out["full_utf8_valid"] = False
                out["first_fail_pos"] = e.start
                out["first_fail_byte_hex"] = f"0x{decoded[e.start]:02x}"
                out["first_fail_class"] = (
                    "latin1-text" if _byte_is_text(decoded[e.start]) else "garbage"
                )
                lo = max(0, e.start - 8)
                hi = min(len(decoded), e.start + 8)
                out["hex_around_fail"] = " ".join(f"{b:02x}" for b in decoded[lo:hi])

            text, report = _scan_and_salvage(decoded)
            out["salvage"] = {
                "utf8_lines": report["utf8_lines"],
                "latin1_lines": report["latin1_lines"],
                "dropped_lines": report["dropped_lines"],
                "first_bad_offset": report["first_bad_offset"],
                "first_bad_byte_hex": report["first_bad_byte_hex"],
                "first_bad_class": report["first_bad_class"],
                "dropped_details": report["dropped_details"],
                "looks_like_netscape": _looks_like_netscape(text),
            }
        except Exception as e:
            out["base64_error"] = str(e)

    if out["file_exists"]:
        with open(COOKIE_PATH, "rb") as f:
            out["file_size"] = len(f.read())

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
