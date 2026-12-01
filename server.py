"""
YouTube UHD Cloud Engine v3
- Strict 1080p, 2K (1440p), and 4K (2160p) Only
- Extracts official YouTube chapters + description timestamps
- Downloads ONLY selected timestamp clips via yt-dlp download_ranges + FFmpeg (skips full video)
- Ready for 1-click Docker deployment on Render, Railway, SnapDeploy, or VPS (zero local PC link)
"""
import base64
import os
import re
import shutil
import tempfile
from urllib.parse import quote

from flask import Flask, jsonify, request, send_file, after_this_request
from flask_cors import CORS
import yt_dlp
from yt_dlp.utils import download_range_func

app = Flask(__name__)
CORS(app, expose_headers=["Content-Disposition", "X-Resolved-Quality"])

API_TOKEN = os.environ.get("API_TOKEN", "").strip()
ALLOWED_ORIGINS = os.environ.get("ALLOWED_ORIGINS", "*").strip()

ALLOWED_TIERS = {
    2160: "4K (2160p)",
    1440: "2K (1440p)",
    1080: "1080p Full HD",
}


def get_cookie_file_path():
    """Supports optional cookies via YT_COOKIES_B64 env var or local cookies.txt for cloud IPs."""
    local_cookies = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookies.txt")
    if os.path.isfile(local_cookies):
        return local_cookies
    b64 = os.environ.get("YT_COOKIES_B64", "").strip()
    if b64:
        target = "/tmp/yt_uhd_cookies.txt"
        try:
            decoded = base64.b64decode(b64)
            with open(target, "wb") as f:
                f.write(decoded)
            return target
        except Exception:
            return None
    return None


@app.before_request
def verify_token():
    if request.method == "OPTIONS":
        return ("", 204)
    if API_TOKEN and request.path.startswith("/api/"):
        provided = request.headers.get("X-API-Token", "").strip()
        if provided != API_TOKEN:
            return jsonify({"error": "Unauthorized: invalid API token."}), 401


@app.after_request
def add_cors_headers(response):
    origin = request.headers.get("Origin", "*")
    if ALLOWED_ORIGINS == "*":
        response.headers["Access-Control-Allow-Origin"] = origin or "*"
    else:
        allowed = [o.strip() for o in ALLOWED_ORIGINS.split(",") if o.strip()]
        if origin in allowed:
            response.headers["Access-Control-Allow-Origin"] = origin
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-API-Token"
    response.headers["Access-Control-Expose-Headers"] = "Content-Disposition, X-Resolved-Quality"
    response.headers["Access-Control-Allow-Private-Network"] = "true"
    return response


def has_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None


def sanitize_filename(name: str, max_len: int = 120) -> str:
    cleaned = re.sub(r'[\\/*?:"<>|]', "", name or "youtube_video").strip()
    return cleaned[:max_len] or "youtube_video"


def format_ts(seconds: float) -> str:
    total = max(0, int(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}h{m:02d}m{s:02d}s" if h else f"{m:02d}m{s:02d}s"


def parse_timestamp_str(ts: str) -> int:
    parts = [int(p) for p in ts.strip().split(":")]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    return 0


def extract_description_timestamps(description: str, duration: int):
    """Fallback timestamp parser for long videos that list timestamps in description instead of chapters."""
    if not description:
        return []
    pattern = re.compile(r"(?:^|\s)((?:\d{1,2}:)?\d{1,2}:\d{2})\s*[-–—:|]?\s*([^\n\r]{2,90})", re.MULTILINE)
    raw_marks = []
    seen_starts = set()
    for match in pattern.finditer(description):
        start_sec = parse_timestamp_str(match.group(1))
        title = match.group(2).strip(" -–—:|•\t")
        if not title or start_sec in seen_starts:
            continue
        if duration and start_sec >= duration:
            continue
        seen_starts.add(start_sec)
        raw_marks.append((start_sec, title))

    raw_marks.sort(key=lambda x: x[0])
    if len(raw_marks) < 2:
        return []

    chapters = []
    for i, (start_sec, title) in enumerate(raw_marks):
        if i + 1 < len(raw_marks):
            end_sec = raw_marks[i + 1][0]
        elif duration and duration > start_sec:
            end_sec = duration
        else:
            end_sec = start_sec + 60
        if end_sec > start_sec:
            chapters.append({
                "title": title,
                "start_time": start_sec,
                "end_time": end_sec,
                "source": "description",
            })
    return chapters


def classify_tier(width: int, height: int):
    """Identify resolution tier using the shorter side (supports 16:9 widescreen & 9:16 Shorts)."""
    if not width or not height:
        return None
    short_side = min(width, height)
    if short_side >= 2000:
        return 2160
    if short_side >= 1350:
        return 1440
    if short_side >= 1000:
        return 1080
    return None


def base_ydl_opts():
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
    }
    cookie_path = get_cookie_file_path()
    if cookie_path:
        opts["cookiefile"] = cookie_path
    return opts


def inspect_video(url: str):
    opts = base_ydl_opts()
    opts["skip_download"] = True

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)

    best_by_tier = {}
    for fmt in info.get("formats", []):
        if fmt.get("vcodec") in (None, "none"):
            continue
        # Prefer HTTPS progressive/DASH streams over HLS so FFmpeg byte-range clipping never fails
        proto = (fmt.get("protocol") or "").lower()
        is_https = 1 if proto in ("https", "http") else 0
        w = fmt.get("width") or 0
        h = fmt.get("height") or 0
        tier = classify_tier(w, h)
        if tier not in ALLOWED_TIERS:
            continue
        fps = int(round(fmt.get("fps") or 0))
        tbr = fmt.get("tbr") or 0
        prev = best_by_tier.get(tier)
        if prev is None or (is_https, fps, tbr) > (prev["is_https"], prev["fps"], prev["tbr"]):
            best_by_tier[tier] = {
                "tier": tier,
                "label": ALLOWED_TIERS[tier],
                "format_id": fmt.get("format_id"),
                "width": w,
                "height": h,
                "fps": fps,
                "tbr": tbr,
                "is_https": is_https,
                "ext": fmt.get("ext"),
            }

    ordered = [best_by_tier[t] for t in sorted(best_by_tier.keys(), reverse=True)]
    duration = int(info.get("duration") or 0)

    chapters = []
    raw_chapters = info.get("chapters") or []
    for ch in raw_chapters:
        st = int(ch.get("start_time") or 0)
        en = int(ch.get("end_time") or 0)
        if en > st:
            chapters.append({
                "title": ch.get("title") or f"Section {format_ts(st)}",
                "start_time": st,
                "end_time": en,
                "source": "chapter",
            })

    if not chapters:
        chapters = extract_description_timestamps(info.get("description") or "", duration)

    return {
        "id": info.get("id"),
        "title": info.get("title") or "YouTube Video",
        "duration": duration,
        "duration_string": info.get("duration_string") or "",
        "uhd_qualities": ordered,
        "chapters": chapters,
    }


@app.route("/", methods=["GET"])
def root():
    return jsonify({
        "service": "YouTube UHD Cloud Engine v3",
        "status": "ok",
        "ffmpeg": has_ffmpeg(),
        "endpoints": ["/api/health", "/api/probe", "/api/download"],
    })


@app.route("/api/health", methods=["GET", "OPTIONS"])
def health():
    return jsonify({
        "status": "ok",
        "ffmpeg": has_ffmpeg(),
        "allowed_qualities": ["1080p", "2K (1440p)", "4K (2160p)"],
        "clipping": True,
    })


@app.route("/api/probe", methods=["GET", "OPTIONS"])
def probe():
    url = (request.args.get("url") or "").strip()
    if not url:
        return jsonify({"error": "Missing YouTube URL."}), 400
    try:
        return jsonify(inspect_video(url))
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/download", methods=["POST", "OPTIONS"])
def download():
    if not has_ffmpeg():
        return jsonify({
            "error": "FFmpeg is missing on the server. Deploy using the included Dockerfile."
        }), 500

    payload = request.get_json(silent=True) or {}
    url = (payload.get("url") or "").strip()
    requested_quality = str(payload.get("quality") or "best_uhd")
    strict = bool(payload.get("strict", True))
    accurate_cuts = bool(payload.get("accurate_cuts", False))
    start_time = payload.get("start_time")
    end_time = payload.get("end_time")
    clip_title = (payload.get("clip_title") or "").strip()

    if not url:
        return jsonify({"error": "Missing YouTube URL."}), 400

    is_clip = start_time is not None and end_time is not None
    if is_clip:
        try:
            start_sec = float(start_time)
            end_sec = float(end_time)
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid start_time or end_time."}), 400
        if start_sec < 0 or end_sec <= start_sec:
            return jsonify({"error": "end_time must be greater than start_time."}), 400

    try:
        probe_data = inspect_video(url)
    except Exception as exc:
        return jsonify({"error": f"Failed to read video metadata: {exc}"}), 500

    available = probe_data["uhd_qualities"]
    if not available:
        return jsonify({
            "error": "Blocked: This video has no 1080p, 2K (1440p), or 4K (2160p) stream available."
        }), 422

    chosen = None
    if requested_quality == "best_uhd":
        chosen = available[0]
    else:
        try:
            target_tier = int(requested_quality)
        except ValueError:
            return jsonify({"error": "Invalid quality. Only 1080, 1440 (2K), 2160 (4K), or best_uhd allowed."}), 400
        if target_tier not in ALLOWED_TIERS:
            return jsonify({"error": "Only 1080p, 2K (1440p), and 4K (2160p) downloads are permitted."}), 400

        exact = [q for q in available if q["tier"] == target_tier]
        if exact:
            chosen = exact[0]
        elif not strict:
            lower_or_equal = [q for q in available if q["tier"] <= target_tier]
            chosen = lower_or_equal[0] if lower_or_equal else available[0]
        else:
            avail_labels = ", ".join(q["label"] for q in available)
            return jsonify({
                "error": f"Strict Mode: {ALLOWED_TIERS[target_tier]} is not available. Available UHD: {avail_labels}."
            }), 422

    tmpdir = tempfile.mkdtemp(prefix="yt_uhd_")
    safe_title = sanitize_filename(probe_data["title"], 90)
    tier_tag = f"{chosen['tier']}p"

    if is_clip:
        clip_slug = sanitize_filename(clip_title, 45) if clip_title else f"{format_ts(start_sec)}-{format_ts(end_sec)}"
        out_template = os.path.join(tmpdir, f"{safe_title} - {clip_slug} [{tier_tag}].%(ext)s")
    else:
        out_template = os.path.join(tmpdir, f"{safe_title} [{tier_tag}].%(ext)s")

    fmt_selector = f"{chosen['format_id']}+bestaudio[ext=m4a]/{chosen['format_id']}+bestaudio"

    ydl_opts = base_ydl_opts()
    ydl_opts.update({
        "format": fmt_selector,
        "format_sort": ["proto:https"],
        "merge_output_format": "mp4",
        "outtmpl": out_template,
        "postprocessor_args": {"ffmpeg": ["-movflags", "+faststart"]},
    })

    if is_clip:
        # Downloads ONLY the selected byte range via FFmpeg without downloading the full video
        ydl_opts["download_ranges"] = download_range_func(None, [(start_sec, end_sec)])
        ydl_opts["force_keyframes_at_cuts"] = accurate_cuts

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([url])

        files = [os.path.join(tmpdir, f) for f in os.listdir(tmpdir) if os.path.isfile(os.path.join(tmpdir, f))]
        if not files:
            shutil.rmtree(tmpdir, ignore_errors=True)
            return jsonify({"error": "Download completed but output file was empty or not found."}), 500

        output_path = max(files, key=os.path.getsize)
        if os.path.getsize(output_path) == 0:
            shutil.rmtree(tmpdir, ignore_errors=True)
            return jsonify({"error": "Clip produced an empty file. Try enabling Exact Frame Cuts."}), 500

        download_name = os.path.basename(output_path)

        @after_this_request
        def cleanup(response):
            try:
                shutil.rmtree(tmpdir, ignore_errors=True)
            except Exception:
                pass
            return response

        response = send_file(output_path, as_attachment=True, download_name=download_name)
        ascii_name = download_name.encode("ascii", "ignore").decode("ascii") or "clip.mp4"
        response.headers["Content-Disposition"] = (
            f'attachment; filename="{ascii_name}"; '
            f"filename*=UTF-8''{quote(download_name)}"
        )
        response.headers["X-Resolved-Quality"] = chosen["label"]
        return response

    except Exception as exc:
        shutil.rmtree(tmpdir, ignore_errors=True)
        return jsonify({"error": f"Download failed: {exc}"}), 500


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8765"))
    print(f"YouTube UHD Cloud Engine v3 listening on 0.0.0.0:{port} (FFmpeg={has_ffmpeg()})")
    app.run(host="0.0.0.0", port=port, threaded=True)
