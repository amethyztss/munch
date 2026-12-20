#!/usr/bin/env python3
"""
Munch - a small web app that turns a link into an MP4 or MP3.

The browser talks to this server; the server runs yt-dlp + FFmpeg.

    pip install -r requirements.txt        (and install FFmpeg)
    python app.py                          -> http://127.0.0.1:5000

Production: see Dockerfile / README.md. Run ONE gunicorn worker (jobs are kept
in memory) with several threads.

Only convert content you own, that is freely licensed, or that you have
permission to download. DRM-protected services (Spotify, Netflix...) are blocked.
"""

import ipaddress
import os
import re
import secrets
import shutil
import socket
import tempfile
import threading
import time
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from flask import Flask, jsonify, request, send_file, send_from_directory

# --------------------------------------------------------------------------- #
# Configuration (override with environment variables)
# --------------------------------------------------------------------------- #
MAX_FILESIZE_MB = int(os.environ.get("MAX_FILESIZE_MB", "500"))
MAX_DURATION_S = int(os.environ.get("MAX_DURATION_MIN", "180")) * 60
FILE_TTL_S = int(os.environ.get("FILE_TTL_MIN", "30")) * 60
MAX_WORKERS = int(os.environ.get("MAX_WORKERS", "2"))          # simultaneous conversions
MAX_ACTIVE_JOBS = int(os.environ.get("MAX_ACTIVE_JOBS", "20"))  # queued + running
INFO_PER_10MIN = int(os.environ.get("INFO_PER_10MIN", "40"))    # per IP
JOBS_PER_10MIN = int(os.environ.get("JOBS_PER_10MIN", "10"))    # per IP
ALLOW_PRIVATE_URLS = os.environ.get("ALLOW_PRIVATE_URLS") == "1"  # testing only
COOKIES_FILE = os.environ.get("YTDLP_COOKIES_FILE")             # optional
WORK_DIR = Path(os.environ.get("WORK_DIR", Path(tempfile.gettempdir()) / "munch"))

VIDEO_QUALITIES = ("best", "1080", "720", "480", "360")
AUDIO_QUALITIES = ("320", "192", "128")

# DRM-protected services: not downloadable, and this app won't try.
DRM_DOMAINS = (
    "spotify.com", "netflix.com", "music.apple.com", "tv.apple.com", "disneyplus.com",
    "primevideo.com", "hulu.com", "tidal.com", "deezer.com", "max.com", "hbomax.com",
)

SITE_NAMES = {
    "youtube.com": "YouTube", "youtu.be": "YouTube", "tiktok.com": "TikTok",
    "instagram.com": "Instagram", "facebook.com": "Facebook", "fb.watch": "Facebook",
    "soundcloud.com": "SoundCloud", "twitter.com": "X", "x.com": "X",
    "vimeo.com": "Vimeo", "twitch.tv": "Twitch", "reddit.com": "Reddit",
    "bandcamp.com": "Bandcamp",
}

# --------------------------------------------------------------------------- #
# App + state
# --------------------------------------------------------------------------- #
app = Flask(__name__, static_folder="static", static_url_path="/static")
if os.environ.get("TRUST_PROXY") == "1":  # behind nginx / Render / Fly / Cloudflare
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

shutil.rmtree(WORK_DIR, ignore_errors=True)
WORK_DIR.mkdir(parents=True, exist_ok=True)

JOBS: dict = {}
JOBS_LOCK = threading.Lock()
EXECUTOR = ThreadPoolExecutor(max_workers=MAX_WORKERS)


class UserError(Exception):
    """An error whose message is safe and useful to show to the person."""


class RateLimiter:
    def __init__(self, limit: int, window_s: int = 600):
        self.limit, self.window = limit, window_s
        self.hits = defaultdict(deque)
        self.lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.time()
        with self.lock:
            q = self.hits[key]
            while q and q[0] < now - self.window:
                q.popleft()
            if len(q) >= self.limit:
                return False
            q.append(now)
            return True


info_limiter = RateLimiter(INFO_PER_10MIN)
job_limiter = RateLimiter(JOBS_PER_10MIN)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
ANSI = re.compile(r"\x1b\[[0-9;]*m")
BAD_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def err(message: str, code: int = 400):
    return jsonify(error=message), code


def host_matches(host: str, domains) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def is_public_host(host: str) -> bool:
    try:
        addrs = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            addrs = [ipaddress.ip_address(a[4][0]) for a in socket.getaddrinfo(host, None)]
        except socket.gaierror:
            return True  # can't resolve; the downloader will report it
    for ip in addrs:
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        if not ip.is_global:
            return False
    return True


def clean_url(raw):
    """Return (url, None) or (None, friendly_error)."""
    bad = "That doesn’t look like a link. Paste a full web address, like https://…"
    if not isinstance(raw, str):
        return None, "Paste a link first."
    raw = raw.strip()
    if not raw or len(raw) > 2048 or any(c.isspace() for c in raw):
        return None, bad
    if "://" not in raw:
        raw = "https://" + raw
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not host or "." not in host:
        if not (ALLOW_PRIVATE_URLS and host == "localhost"):
            return None, bad
    if host_matches(host, DRM_DOMAINS):
        return None, ("That service locks its audio and video with DRM, so it can’t be "
                      "converted here. Try the service’s own offline mode, or paste a "
                      "link from a site like YouTube, SoundCloud or Bandcamp.")
    if not ALLOW_PRIVATE_URLS and not is_public_host(host):
        return None, "That address points to a private network, so it can’t be fetched."
    return raw, None


def sanitize_name(name, limit: int = 120):
    if not isinstance(name, str):
        return None
    name = BAD_FILENAME_CHARS.sub("", name)
    name = re.sub(r"\.(mp4|mp3)$", "", name.strip(), flags=re.I)
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name[:limit].rstrip(" .") or None


def friendly(exc) -> str:
    text = ANSI.sub("", str(exc)).strip()
    last = text.splitlines()[-1] if text else ""
    msg = re.sub(r"^ERROR:\s*(\[[^\]]+\]\s*[\w-]*:?\s*)?", "", last).strip() or "unknown error"
    low = text.lower()
    if "unsupported url" in low:
        return "I don’t know how to read that link yet. Check that it points to a video or audio page."
    if any(k in low for k in ("login", "log in", "sign in", "cookies", "private", "authentication",
                              "members-only", "confirm your age", "age-restricted")):
        return ("That one needs a login (private, age-gated or members-only), and the server "
                "can’t sign in. Try a public link.")
    if "larger than max-filesize" in low or "max-filesize" in low:
        return f"That file is over the {MAX_FILESIZE_MB} MB limit. Try a lower quality."
    if any(k in low for k in ("geo", "not available in your country", "blocked it in your country")):
        return "That video isn’t available from the server’s region."
    if "429" in low or "too many requests" in low or "rate-limit" in low:
        return "The site is rate-limiting the server right now. Wait a minute and try again."
    if "ffmpeg" in low or "ffprobe" in low:
        return "The server is missing FFmpeg, which is needed for conversion."
    if "video unavailable" in low or "has been removed" in low or "does not exist" in low or "404" in low:
        return "That video is unavailable. It may have been removed or made private."
    return f"The download failed: {msg[:160]}"


def prettify_site(info: dict, url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    for dom, name in SITE_NAMES.items():
        if host_matches(host, (dom,)):
            return name
    key = info.get("extractor_key") or ""
    return host.removeprefix("www.") if key.lower() == "generic" or not key else key


def base_opts() -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "noprogress": True,
        "windowsfilenames": True,
        "socket_timeout": 20,
        "retries": 3,
        "cachedir": False,
        # YouTube needs a JavaScript runtime. Deno is yt-dlp's default; Node is the
        # fallback (works on 32-bit Raspberry Pis too). Unavailable ones are ignored.
        "js_runtimes": {"deno": {}, "node": {}},
        "max_filesize": MAX_FILESIZE_MB * 1024 * 1024,
    }
    if COOKIES_FILE and Path(COOKIES_FILE).is_file():
        opts["cookiefile"] = COOKIES_FILE
    return opts


def probe(url: str) -> dict:
    opts = base_opts()
    opts["skip_download"] = True
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False)


def check_limits(info: dict):
    if info.get("entries"):
        return "That’s a playlist. Paste the link to a single video or track."
    if info.get("is_live"):
        return "Live streams can’t be converted. Try again once the stream has ended."
    dur = info.get("duration")
    if dur and dur > MAX_DURATION_S:
        return f"That’s longer than the {MAX_DURATION_S // 60}-minute limit."
    return None


def has_video(info: dict) -> bool:
    formats = info.get("formats") or []
    return not formats or any(f.get("vcodec") != "none" for f in formats)


def summarize(info: dict, url: str) -> dict:
    thumb = info.get("thumbnail")
    if not thumb and info.get("thumbnails"):
        thumb = info["thumbnails"][-1].get("url")
    return {
        "title": info.get("title") or "Untitled",
        "uploader": info.get("uploader") or info.get("channel") or "",
        "duration": info.get("duration"),
        "thumbnail": thumb if isinstance(thumb, str) and thumb.startswith(("http://", "https://")) else None,
        "site": prettify_site(info, url),
        "has_video": has_video(info),
    }


def ydl_options(fmt: str, quality: str, jobdir: Path) -> dict:
    opts = base_opts()
    opts["outtmpl"] = str(jobdir / "media.%(ext)s")
    opts["concurrent_fragment_downloads"] = 4
    if fmt == "audio":
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": quality,
        }]
    else:
        cap = "" if quality == "best" else f"[height<=?{quality}]"
        opts["format"] = f"bv*{cap}+ba/b{cap}"
        # Prefer H.264 + AAC so the MP4 plays on phones, TVs and Windows without codecs.
        opts["format_sort"] = ["vcodec:h264", "res", "acodec:m4a"]
        opts["merge_output_format"] = "mp4"
        opts["postprocessors"] = [{"key": "FFmpegVideoConvertor", "preferedformat": "mp4"}]
    return opts


# --------------------------------------------------------------------------- #
# Jobs
# --------------------------------------------------------------------------- #
def update(job: dict, **fields):
    with JOBS_LOCK:
        job.update(fields)


def run_job(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        return
    jobdir = WORK_DIR / job_id
    jobdir.mkdir(parents=True, exist_ok=True)
    fmt, quality = job["format"], job["quality"]

    try:
        update(job, status="downloading", progress=1)
        info = probe(job["url"])
        problem = check_limits(info)
        if problem:
            raise UserError(problem)

        if fmt == "video" and not has_video(info):
            fmt, quality = "audio", "192"
            update(job, format="audio", note="That link is audio-only, so I made an MP3.")

        streams_done = {"n": 0}

        def on_progress(d):
            if d["status"] == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                if total:
                    frac = (d.get("downloaded_bytes") or 0) / total
                elif d.get("fragment_count"):
                    frac = (d.get("fragment_index") or 0) / d["fragment_count"]
                else:
                    frac = 0
                n = len((d.get("info_dict") or {}).get("requested_formats") or [1])
                overall = (streams_done["n"] + min(frac, 1.0)) / n
                update(job, status="downloading",
                       progress=max(job["progress"], round(2 + overall * 88, 1)))
            elif d["status"] == "finished":
                streams_done["n"] += 1

        def on_postprocess(d):
            if d["status"] == "started":
                update(job, status="converting", progress=max(job["progress"], 92))

        opts = ydl_options(fmt, quality, jobdir)
        opts["progress_hooks"] = [on_progress]
        opts["postprocessor_hooks"] = [on_postprocess]
        with yt_dlp.YoutubeDL(opts) as ydl:
            result = ydl.extract_info(job["url"], download=True)

        ext = ".mp3" if fmt == "audio" else ".mp4"
        files = sorted(p for p in jobdir.iterdir() if p.is_file() and p.suffix.lower() == ext)
        if not files:
            raise UserError(f"No file came out the other end. It may be over the "
                            f"{MAX_FILESIZE_MB} MB limit. Try a lower quality.")
        base = job["name"] or sanitize_name((result or {}).get("title")) or "munch-download"
        update(job, status="done", progress=100, path=str(files[0]),
               filename=base + ext, size=files[0].stat().st_size)

    except UserError as e:
        update(job, status="error", error=str(e))
    except yt_dlp.utils.DownloadError as e:
        update(job, status="error", error=friendly(e))
    except Exception as e:  # noqa: BLE001 - never leak a stack trace to the browser
        app.logger.exception("job %s failed", job_id)
        update(job, status="error", error=friendly(e))


def janitor():
    while True:
        time.sleep(60)
        cutoff = time.time() - FILE_TTL_S
        with JOBS_LOCK:
            stale = [jid for jid, j in JOBS.items()
                     if j["created"] < cutoff and j["status"] in ("done", "error")]
            for jid in stale:
                JOBS.pop(jid, None)
        for jid in stale:
            shutil.rmtree(WORK_DIR / jid, ignore_errors=True)
        for d in WORK_DIR.iterdir():  # orphans (e.g. a crashed job)
            try:
                if d.is_dir() and d.name not in JOBS and d.stat().st_mtime < cutoff:
                    shutil.rmtree(d, ignore_errors=True)
            except OSError:
                pass


threading.Thread(target=janitor, daemon=True).start()


def public_job(job: dict) -> dict:
    out = {k: job.get(k) for k in ("id", "status", "progress", "format", "filename", "size", "error", "note")}
    out["ttl_min"] = FILE_TTL_S // 60
    return out


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #
@app.after_request
def security_headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/api/health")
def health():
    return jsonify(ok=True, ffmpeg=shutil.which("ffmpeg") is not None)


@app.post("/api/info")
def api_info():
    if not info_limiter.allow(request.remote_addr or "?"):
        return err("Slow down a little. Too many link checks in a short time.", 429)
    body = request.get_json(silent=True) or {}
    url, problem = clean_url(body.get("url"))
    if problem:
        return err(problem)
    try:
        info = probe(url)
    except Exception:  # noqa: BLE001 - preview is optional; the conversion will try anyway
        return jsonify(url=url, preview=None,
                       note="I can’t preview this one, but I’ll still try to convert it.")
    problem = check_limits(info)
    if problem:
        return err(problem)
    return jsonify(url=url, preview=summarize(info, url), note=None)


@app.post("/api/jobs")
def api_create_job():
    if not job_limiter.allow(request.remote_addr or "?"):
        return err("That’s a lot of conversions in a row. Wait a few minutes and try again.", 429)
    body = request.get_json(silent=True) or {}
    url, problem = clean_url(body.get("url"))
    if problem:
        return err(problem)

    fmt = body.get("format")
    if fmt not in ("video", "audio"):
        return err("Choose video or audio.")
    allowed = VIDEO_QUALITIES if fmt == "video" else AUDIO_QUALITIES
    quality = str(body.get("quality") or "")
    if quality not in allowed:
        quality = "best" if fmt == "video" else "192"

    with JOBS_LOCK:
        active = sum(1 for j in JOBS.values() if j["status"] in ("queued", "downloading", "converting"))
        if active >= MAX_ACTIVE_JOBS:
            return err("The kitchen is full right now. Try again in a minute.", 503)
        job_id = secrets.token_urlsafe(12)
        JOBS[job_id] = {
            "id": job_id, "url": url, "format": fmt, "quality": quality,
            "name": sanitize_name(body.get("name")), "status": "queued", "progress": 0,
            "created": time.time(), "filename": None, "size": None, "error": None,
            "note": None, "path": None,
        }
    EXECUTOR.submit(run_job, job_id)
    return jsonify(id=job_id), 202


@app.get("/api/jobs/<job_id>")
def api_job(job_id):
    job = JOBS.get(job_id)
    if not job:
        return err("That conversion has expired. Start a new one.", 404)
    return jsonify(public_job(job))


@app.get("/api/jobs/<job_id>/file")
def api_job_file(job_id):
    job = JOBS.get(job_id)
    if not job or job["status"] != "done" or not job.get("path") or not Path(job["path"]).is_file():
        return err("That file has expired. Start a new conversion.", 404)
    mimetype = "audio/mpeg" if job["filename"].lower().endswith(".mp3") else "video/mp4"
    return send_file(job["path"], mimetype=mimetype, as_attachment=True, download_name=job["filename"])


if __name__ == "__main__":
    # HOST=0.0.0.0 lets phones on the same Wi-Fi use it: http://<your-pc-ip>:5000
    app.run(host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "5000")),
            threaded=True)
