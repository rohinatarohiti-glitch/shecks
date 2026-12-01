"""
YouTube Extension-Style Player & Downloader Backend (v3 — Render Multi-Client Fix)
Fixes "Requested format is not available" on cloud hosts (Render) by:
1. Enabling Deno JS runtime + remote EJS challenge solver components (ejs:github)
2. Passing ignore_no_formats_error during metadata inspection so yt-dlp never aborts before scanning formats
3. Automatically cycling YouTube player clients (tv, web_safari, mweb, android_vr, web) with/without cookies
   so datacenter IPs don't get stuck on storyboard-only responses
4. Keeping strict YouTube/Google-only cookie filtering (supports Netscape cookies.txt & Cookie-Editor JSON)
"""
import http.cookiejar
import json
import os
import re
import shutil
import tempfile
import time
import urllib.request
import uuid
from urllib.parse import quote

from flask import Flask, Response, jsonify, request, send_file, after_this_request
from flask_cors import CORS
import yt_dlp
from yt_dlp.utils import download_range_func

app = Flask(__name__)
CORS(app, expose_headers=["Content-Disposition", "X-Resolved-Quality", "X-Player-Client"])

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MAX_COOKIES_BYTES = 5 * 1024 * 1024  # 5 MB raw cap before YouTube-only filtering
STREAM_TICKETS = {}

YT_COOKIE_DOMAINS = (
    "youtube.com",
    "youtu.be",
    "googlevideo.com",
    "ytimg.com",
    "google.com",
)


@app.after_request
def add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = request.headers.get("Origin", "*")
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Range"
    response.headers["Access-Control-Expose-Headers"] = (
        "Content-Disposition, X-Resolved-Quality, X-Player-Client, Content-Range, Accept-Ranges"
    )
    response.headers["Access-Control-Allow-Private-Network"] = "true"
    return response


def has_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None


def has_deno() -> bool:
    return shutil.which("deno") is not None


def is_yt_cookie_domain(domain: str) -> bool:
    d = (domain or "").strip().lower().lstrip(".")
    if not d:
        return False
    return any(d == allowed or d.endswith("." + allowed) for allowed in YT_COOKIE_DOMAINS)


def human_size(num_bytes):
    if not num_bytes or num_bytes <= 0:
        return ""
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0:
            return f"~{size:.1f} {unit}" if unit in ("MB", "GB") else f"~{int(size)} {unit}"
        size /= 1024.0
    return f"~{size:.1f} TB"


def human_views(n):
    if not n:
        return ""
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.1f}B"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def convert_cookies_to_netscape(raw_input: str):
    """Accepts Netscape cookies.txt OR Cookie-Editor JSON, filters to YouTube/Google domains only."""
    if not raw_input or not isinstance(raw_input, str):
        return None, 0
    s = raw_input.strip()
    if not s or len(s.encode("utf-8")) > MAX_COOKIES_BYTES:
        return None, 0

    if s.startswith("[") or s.startswith("{"):
        try:
            data = json.loads(s)
            items = data if isinstance(data, list) else (data.get("cookies") if isinstance(data, dict) else [])
            lines = ["# Netscape HTTP Cookie File"]
            count = 0
            for c in items:
                if not isinstance(c, dict):
                    continue
                domain = str(c.get("domain") or "").strip()
                name = str(c.get("name") or "").strip()
                value = str(c.get("value") or "")
                if not domain or not name or not is_yt_cookie_domain(domain):
                    continue
                include_sub = "TRUE" if domain.startswith(".") else "FALSE"
                path = str(c.get("path") or "/")
                secure = "TRUE" if c.get("secure") else "FALSE"
                exp = c.get("expirationDate", c.get("expiry", 0))
                try:
                    exp_int = int(float(exp)) if exp else 0
                except (TypeError, ValueError):
                    exp_int = 0
                lines.append(f"{domain}\t{include_sub}\t{path}\t{secure}\t{exp_int}\t{name}\t{value}")
                count += 1
            if count > 0:
                return "\n".join(lines) + "\n", count
        except Exception:
            pass

    filtered = ["# Netscape HTTP Cookie File"]
    valid_lines = 0
    for line in s.splitlines():
        t = line.strip()
        if not t:
            continue
        if t.startswith("#HttpOnly_"):
            raw_line = t
            parts = t.split("\t")
            domain_check = parts[0][len("#HttpOnly_"):]
        elif t.startswith("#"):
            continue
        else:
            raw_line = t
            parts = t.split("\t")
            domain_check = parts[0] if parts else ""
        if len(parts) >= 6 and is_yt_cookie_domain(domain_check):
            filtered.append(raw_line)
            valid_lines += 1

    if valid_lines == 0:
        return None, 0
    return "\n".join(filtered) + "\n", valid_lines


def write_cookie_file(raw_cookies: str, workdir: str):
    netscape_txt, count = convert_cookies_to_netscape(raw_cookies)
    if not netscape_txt:
        return None, 0
    path = os.path.join(workdir, "cookies.txt")
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(netscape_txt)
    return path, count


def verify_youtube_session(cookie_path: str):
    jar = http.cookiejar.MozillaCookieJar()
    jar.load(cookie_path, ignore_discard=True, ignore_expires=True)
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    opener.addheaders = [
        ("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
        ("Accept-Language", "en-US,en;q=0.9"),
    ]
    req = urllib.request.Request("https://www.youtube.com/account", method="GET")
    with opener.open(req, timeout=15) as resp:
        final_url = resp.geturl()
        html = resp.read(600000).decode("utf-8", errors="ignore")

    if "accounts.google.com" in final_url:
        return False, None

    logged_in = '"LOGGED_IN":true' in html or '"loggedIn":true' in html
    handle_m = re.search(r'"channelHandle"\s*:\s*\{\s*"simpleText"\s*:\s*"([^"]{2,60})"', html)
    name_m = re.search(r'"accountName"\s*:\s*\{\s*"simpleText"\s*:\s*"([^"]{1,60})"', html)
    label = None
    if handle_m:
        label = handle_m.group(1)
    elif name_m:
        label = name_m.group(1)
    elif logged_in:
        label = "Active"
    return bool(logged_in or label), label


def parse_description_timestamps(description: str, duration: int):
    if not description:
        return []
    pat = re.compile(r"(?:^|\s)((?:\d{1,2}:)?\d{1,2}:\d{2})\s*[-–—:|]?\s*([^\n\r]{2,80})", re.MULTILINE)
    marks = []
    seen = set()
    for m in pat.finditer(description):
        parts = [int(p) for p in m.group(1).split(":")]
        sec = parts[0] * 60 + parts[1] if len(parts) == 2 else parts[0] * 3600 + parts[1] * 60 + parts[2]
        title = m.group(2).strip(" -–—:|•\t")
        if not title or sec in seen or (duration and sec >= duration):
            continue
        seen.add(sec)
        marks.append((sec, title))
    marks.sort(key=lambda x: x[0])
    if len(marks) < 2:
        return []
    out = []
    for i, (st, title) in enumerate(marks):
        en = marks[i + 1][0] if i + 1 < len(marks) else (duration if duration > st else st + 60)
        if en > st:
            out.append({"title": title, "start_time": st, "end_time": en})
    return out


def resolution_labels(tier: int):
    if tier >= 2160:
        return "2160p (4K)", "4K MP4"
    if tier >= 1440:
        return "1440p (2K)", "2K MP4"
    if tier >= 1080:
        return "1080p Full HD", "1080p MP4"
    if tier >= 720:
        return "720p HD", "720p MP4"
    return f"{tier}p", f"{tier}p MP4"


def is_playable_video_format(fmt: dict) -> bool:
    """True for real video streams (excludes mhtml storyboards and audio-only)."""
    if not fmt:
        return False
    vcodec = fmt.get("vcodec")
    ext = (fmt.get("ext") or "").lower()
    if vcodec in (None, "none") or ext == "mhtml":
        return False
    h = fmt.get("height") or 0
    w = fmt.get("width") or 0
    return max(h, w) >= 144


def is_playable_audio_format(fmt: dict) -> bool:
    if not fmt:
        return False
    acodec = fmt.get("acodec")
    ext = (fmt.get("ext") or "").lower()
    return acodec not in (None, "none") and ext != "mhtml"


def build_client_strategies(cookie_path):
    """
    Ordered list of yt-dlp extraction strategies designed for Render/cloud IPs.
    YouTube often strips formats from 'web' with cookies unless a PO token is provided,
    whereas 'tv', 'web_safari', 'mweb', or 'android_vr' (cookie-less) still serve full HD/UHD streams.
    """
    strategies = []
    if cookie_path:
        strategies.append({
            "name": "cookies+tv+web_safari",
            "use_cookies": True,
            "clients": ["tv", "web_safari", "mweb", "web"],
        })
        strategies.append({
            "name": "cookies+default",
            "use_cookies": True,
            "clients": None,
        })
        strategies.append({
            "name": "cookies+web_embedded",
            "use_cookies": True,
            "clients": ["web_embedded", "tv_embedded", "web_creator"],
        })
    # Cookie-less mobile/VR clients often succeed on public videos when datacenter cookies get throttled
    strategies.append({
        "name": "android_vr+tv",
        "use_cookies": False,
        "clients": ["android_vr", "tv", "web_safari"],
    })
    strategies.append({
        "name": "ios+mweb",
        "use_cookies": False,
        "clients": ["ios", "mweb", "web"],
    })
    return strategies


def make_ydl_base_opts(strategy: dict, cookie_path):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "geo_bypass": True,
        "remote_components": ["ejs:github"],
        "socket_timeout": 20,
    }
    if has_deno():
        opts["js_runtimes"] = {"deno": {}}
    if strategy.get("use_cookies") and cookie_path:
        opts["cookiefile"] = cookie_path
    clients = strategy.get("clients")
    if clients:
        opts["extractor_args"] = {
            "youtube": {
                "player_client": clients,
            }
        }
    return opts


def extract_with_fallback(url: str, cookie_path):
    """
    Tries each client strategy until one returns real playable video or audio formats.
    Returns (info_dict, winning_strategy).
    """
    strategies = build_client_strategies(cookie_path)
    last_error = None
    best_partial = None
    best_strategy = None

    for strat in strategies:
        opts = make_ydl_base_opts(strat, cookie_path)
        opts["skip_download"] = True
        opts["ignore_no_formats_error"] = True
        opts["check_formats"] = False

        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
            if not info:
                continue

            formats = info.get("formats") or []
            has_video = any(is_playable_video_format(f) for f in formats)
            has_audio = any(is_playable_audio_format(f) for f in formats)

            if has_video:
                return info, strat
            if has_audio and best_partial is None:
                best_partial = info
                best_strategy = strat
        except Exception as exc:
            last_error = str(exc)
            continue

    if best_partial is not None:
        return best_partial, best_strategy

    raise RuntimeError(
        last_error
        or "YouTube returned no playable video formats from this cloud IP. Try exporting fresh YouTube cookies from an Incognito window."
    )


def cleanup_tickets():
    now = time.time()
    for k in [k for k, v in STREAM_TICKETS.items() if v["exp"] < now]:
        STREAM_TICKETS.pop(k, None)


@app.route("/", methods=["GET"])
def home():
    idx = os.path.join(BASE_DIR, "index.html")
    if os.path.isfile(idx):
        return send_file(idx)
    return jsonify({"status": "ok", "service": "YouTube Extension-Style Player v3"})


@app.route("/api/health", methods=["GET", "OPTIONS"])
def health():
    if request.method == "OPTIONS":
        return ("", 204)
    return jsonify({
        "status": "ok",
        "version": "3.0.0",
        "ffmpeg": has_ffmpeg(),
        "deno": has_deno(),
        "yt_dlp_version": getattr(yt_dlp.version, "__version__", "unknown"),
    })


@app.route("/api/verify-cookies", methods=["POST", "OPTIONS"])
def verify_cookies():
    if request.method == "OPTIONS":
        return ("", 204)
    payload = request.get_json(silent=True) or {}
    tmpdir = tempfile.mkdtemp(prefix="yt_ck_")
    try:
        cookie_path, count = write_cookie_file(payload.get("cookies_txt") or "", tmpdir)
        if not cookie_path:
            return jsonify({"error": "No valid YouTube/Google cookies found. Export cookies from youtube.com."}), 400
        logged_in, label = verify_youtube_session(cookie_path)
        return jsonify({
            "logged_in": logged_in,
            "account_label": label,
            "cookie_count": count,
            "message": None if logged_in else "Cookies loaded, but YouTube did not recognize an active login (expired or logged out).",
        })
    except Exception as exc:
        return jsonify({"error": f"Cookie check failed: {exc}"}), 500
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@app.route("/api/info", methods=["POST", "OPTIONS"])
def info_route():
    if request.method == "OPTIONS":
        return ("", 204)
    payload = request.get_json(silent=True) or {}
    url = (payload.get("url") or "").strip()
    if not url:
        return jsonify({"error": "Missing YouTube URL."}), 400

    tmpdir = tempfile.mkdtemp(prefix="yt_inf_")
    try:
        cookie_path, _ = write_cookie_file(payload.get("cookies_txt") or "", tmpdir)
        info, strat = extract_with_fallback(url, cookie_path)

        duration = int(info.get("duration") or 0)
        formats = info.get("formats") or []

        best_audio_bytes = 0
        for fmt in formats:
            if fmt.get("vcodec") in (None, "none") and is_playable_audio_format(fmt):
                sz = fmt.get("filesize") or fmt.get("filesize_approx") or 0
                if not sz and fmt.get("abr") and duration:
                    sz = int((fmt["abr"] * 1000 / 8) * duration)
                if sz > best_audio_bytes:
                    best_audio_bytes = sz

        best_by_tier = {}
        for fmt in formats:
            if not is_playable_video_format(fmt):
                continue
            w = fmt.get("width") or 0
            h = fmt.get("height") or 0
            short_side = min(w, h) if (w and h) else h
            if short_side < 240:
                continue
            if short_side >= 2000:
                tier = 2160
            elif short_side >= 1350:
                tier = 1440
            elif short_side >= 1000:
                tier = 1080
            elif short_side >= 680:
                tier = 720
            elif short_side >= 450:
                tier = 480
            elif short_side >= 340:
                tier = 360
            else:
                tier = short_side

            fps = int(round(fmt.get("fps") or 0))
            tbr = fmt.get("tbr") or 0
            proto = (fmt.get("protocol") or "").lower()
            is_https = 1 if proto in ("https", "http") else 0

            v_bytes = fmt.get("filesize") or fmt.get("filesize_approx") or 0
            if not v_bytes and tbr and duration:
                v_bytes = int((tbr * 1000 / 8) * duration)
            total_bytes = v_bytes + (best_audio_bytes if fmt.get("acodec") in (None, "none") else 0)

            prev = best_by_tier.get(tier)
            if prev is None or (is_https, fps, tbr) > (prev["_https"], prev["fps"], prev["_tbr"]):
                label, short_label = resolution_labels(tier)
                best_by_tier[tier] = {
                    "height": tier,
                    "label": label,
                    "short_label": short_label,
                    "fps": fps,
                    "size_text": human_size(total_bytes),
                    "_https": is_https,
                    "_tbr": tbr,
                }

        video_formats = []
        for k in sorted(best_by_tier.keys(), reverse=True):
            item = dict(best_by_tier[k])
            item.pop("_https", None)
            item.pop("_tbr", None)
            video_formats.append(item)

        audio_formats = [
            {"id": "mp3_320", "label": "MP3 320 kbps", "sub": "Highest quality MP3 audio"},
            {"id": "mp3_192", "label": "MP3 192 kbps", "sub": "Standard compact MP3"},
            {"id": "m4a", "label": "M4A Original", "sub": "Direct YouTube AAC stream (fast)"},
        ]

        chapters = []
        for ch in (info.get("chapters") or []):
            st = int(ch.get("start_time") or 0)
            en = int(ch.get("end_time") or 0)
            if en > st:
                chapters.append({"title": ch.get("title") or "Chapter", "start_time": st, "end_time": en})
        if not chapters:
            chapters = parse_description_timestamps(info.get("description") or "", duration)

        subtitles = []
        seen_sub = set()
        for lang_code in list((info.get("subtitles") or {}).keys())[:12]:
            if lang_code in seen_sub:
                continue
            seen_sub.add(lang_code)
            subtitles.append({"code": lang_code, "label": lang_code.upper(), "auto": False})
        for preferred in ("en", "en-orig", "ne", "hi", "es", "fr", "de"):
            if preferred in (info.get("automatic_captions") or {}) and preferred not in seen_sub:
                seen_sub.add(preferred)
                subtitles.append({"code": preferred, "label": preferred.upper(), "auto": True})

        return jsonify({
            "id": info.get("id"),
            "title": info.get("title") or "YouTube Video",
            "uploader": info.get("uploader") or "",
            "duration": duration,
            "duration_string": info.get("duration_string") or "",
            "view_count_text": human_views(info.get("view_count")),
            "player_client": strat["name"] if strat else "default",
            "video_formats": video_formats,
            "audio_formats": audio_formats,
            "chapters": chapters,
            "subtitles": subtitles,
        })
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@app.route("/api/thumbnail", methods=["GET"])
def thumbnail_proxy():
    vid = re.sub(r"[^a-zA-Z0-9_-]", "", request.args.get("id") or "")
    if len(vid) != 11:
        return jsonify({"error": "Invalid video ID."}), 400
    for variant in ("maxresdefault.jpg", "sddefault.jpg", "hqdefault.jpg"):
        url = f"https://i.ytimg.com/vi/{vid}/{variant}"
        try:
            with urllib.request.urlopen(url, timeout=10) as resp:
                data = resp.read()
                if len(data) > 2000:
                    return Response(
                        data,
                        mimetype="image/jpeg",
                        headers={"Content-Disposition": f'attachment; filename="{vid}_thumbnail.jpg"'},
                    )
        except Exception:
            continue
    return jsonify({"error": "Thumbnail not found."}), 404


@app.route("/api/stream-ticket", methods=["POST", "OPTIONS"])
def stream_ticket():
    if request.method == "OPTIONS":
        return ("", 204)
    cleanup_tickets()
    payload = request.get_json(silent=True) or {}
    url = (payload.get("url") or "").strip()
    if not url:
        return jsonify({"error": "Missing YouTube URL."}), 400

    tmpdir = tempfile.mkdtemp(prefix="yt_st_")
    try:
        cookie_path, _ = write_cookie_file(payload.get("cookies_txt") or "", tmpdir)
        info, _ = extract_with_fallback(url, cookie_path)
        formats = info.get("formats") or []
        muxed = [
            f for f in formats
            if is_playable_video_format(f) and is_playable_audio_format(f) and f.get("url")
            and (f.get("protocol") or "").lower() in ("https", "http")
        ]
        if not muxed:
            return jsonify({"error": "No direct muxed HTTP stream available for in-browser playback; use Download instead."}), 500

        muxed.sort(key=lambda f: (f.get("height") or 0, f.get("tbr") or 0), reverse=True)
        chosen = muxed[0]
        ticket = uuid.uuid4().hex
        STREAM_TICKETS[ticket] = {
            "url": chosen["url"],
            "headers": chosen.get("http_headers") or info.get("http_headers") or {},
            "exp": time.time() + 1800,
        }
        h = chosen.get("height") or 0
        return jsonify({"ticket": ticket, "resolution": f"{h}p" if h else "HD"})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@app.route("/api/stream/<ticket>", methods=["GET"])
def stream_proxy(ticket):
    cleanup_tickets()
    entry = STREAM_TICKETS.get(ticket)
    if not entry:
        return jsonify({"error": "Stream expired."}), 404
    headers = dict(entry["headers"])
    if "Range" in request.headers:
        headers["Range"] = request.headers["Range"]
    req = urllib.request.Request(entry["url"], headers=headers)
    try:
        upstream = urllib.request.urlopen(req, timeout=20)
    except Exception as exc:
        return jsonify({"error": f"Stream error: {exc}"}), 502

    def generate():
        try:
            while True:
                chunk = upstream.read(65536)
                if not chunk:
                    break
                yield chunk
        finally:
            upstream.close()

    resp_headers = {
        h: upstream.headers.get(h)
        for h in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges")
        if upstream.headers.get(h)
    }
    return Response(generate(), status=upstream.status, headers=resp_headers)


@app.route("/api/download", methods=["POST", "OPTIONS"])
def download_route():
    if request.method == "OPTIONS":
        return ("", 204)
    payload = request.get_json(silent=True) or {}
    url = (payload.get("url") or "").strip()
    mode = (payload.get("mode") or "video").strip().lower()
    quality = str(payload.get("quality") or "best")
    start_time = payload.get("start_time")
    end_time = payload.get("end_time")

    if not url:
        return jsonify({"error": "Missing YouTube URL."}), 400
    if mode in ("video", "audio") and not has_ffmpeg():
        return jsonify({"error": "FFmpeg is required on the server for MP4 merging and MP3 conversion."}), 500

    is_clip = start_time is not None and end_time is not None
    if is_clip:
        try:
            start_sec = float(start_time)
            end_sec = float(end_time)
            if start_sec < 0 or end_sec <= start_sec:
                return jsonify({"error": "End time must be greater than Start time."}), 400
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid clip timestamps."}), 400

    tmpdir = tempfile.mkdtemp(prefix="yt_dl_")
    out_dir = os.path.join(tmpdir, "out")
    os.makedirs(out_dir, exist_ok=True)
    cookie_path, _ = write_cookie_file(payload.get("cookies_txt") or "", tmpdir)

    try:
        # First detect which client strategy unlocks real formats on this Render IP
        _, winning_strat = extract_with_fallback(url, cookie_path)
    except Exception as exc:
        shutil.rmtree(tmpdir, ignore_errors=True)
        return jsonify({"error": f"Could not unlock video formats: {exc}"}), 500

    ydl_opts = make_ydl_base_opts(winning_strat, cookie_path)

    if mode == "subtitle":
        lang = (payload.get("sub_lang") or "en").strip()
        is_auto = bool(payload.get("sub_auto", False))
        ydl_opts.update({
            "skip_download": True,
            "writesubtitles": not is_auto,
            "writeautomaticsub": is_auto,
            "subtitleslangs": [lang],
            "subtitlesformat": "srt/vtt/best",
            "convertsubtitles": "srt",
            "outtmpl": os.path.join(out_dir, "%(title).90s.%(ext)s"),
        })
    elif mode == "audio":
        if quality == "m4a":
            ydl_opts.update({
                "format": "bestaudio[ext=m4a]/bestaudio/best",
                "format_sort": ["proto:https"],
                "outtmpl": os.path.join(out_dir, "%(title).95s.%(ext)s"),
            })
        else:
            bitrate = "192" if quality == "mp3_192" else "320"
            ydl_opts.update({
                "format": "bestaudio/best",
                "format_sort": ["proto:https"],
                "outtmpl": os.path.join(out_dir, "%(title).95s.%(ext)s"),
                "postprocessors": [{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": bitrate,
                }],
            })
        if is_clip:
            ydl_opts["download_ranges"] = download_range_func(None, [(start_sec, end_sec)])
    else:
        if quality in ("best", "best_uhd"):
            fmt = "bestvideo*+bestaudio/best"
        else:
            try:
                target = int(quality)
            except ValueError:
                shutil.rmtree(tmpdir, ignore_errors=True)
                return jsonify({"error": "Invalid video quality."}), 400
            fmt = (
                f"bestvideo[height<={target}]+bestaudio/"
                f"bestvideo[width<={target}]+bestaudio/"
                f"best[height<={target}]/"
                f"bestvideo*+bestaudio/best"
            )

        clip_suffix = f" [clip {int(start_sec)}s-{int(end_sec)}s]" if is_clip else ""
        ydl_opts.update({
            "format": fmt,
            "format_sort": ["proto:https"],
            "merge_output_format": "mp4",
            "outtmpl": os.path.join(out_dir, f"%(title).90s{clip_suffix} [%(height)sp].%(ext)s"),
            "postprocessor_args": {"ffmpeg": ["-movflags", "+faststart"]},
        })
        if is_clip:
            ydl_opts["download_ranges"] = download_range_func(None, [(start_sec, end_sec)])

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([url])

        files = [os.path.join(out_dir, f) for f in os.listdir(out_dir) if os.path.isfile(os.path.join(out_dir, f))]
        if not files:
            shutil.rmtree(tmpdir, ignore_errors=True)
            return jsonify({"error": "No output file generated for this selection."}), 500

        output_path = max(files, key=os.path.getsize)
        download_name = os.path.basename(output_path)

        @after_this_request
        def cleanup(response):
            shutil.rmtree(tmpdir, ignore_errors=True)
            return response

        response = send_file(output_path, as_attachment=True, download_name=download_name)
        ascii_name = download_name.encode("ascii", "ignore").decode("ascii") or "download.mp4"
        response.headers["Content-Disposition"] = (
            f'attachment; filename="{ascii_name}"; '
            f"filename*=UTF-8''{quote(download_name)}"
        )
        response.headers["X-Player-Client"] = winning_strat["name"]
        return response
    except Exception as exc:
        shutil.rmtree(tmpdir, ignore_errors=True)
        return jsonify({"error": f"Download failed: {exc}"}), 500


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8765"))
    print(f"YouTube Extension-Style Player v3 running at http://localhost:{port}")
    print(f"FFmpeg: {has_ffmpeg()} | Deno: {has_deno()}")
    app.run(host="0.0.0.0", port=port, threaded=True)
