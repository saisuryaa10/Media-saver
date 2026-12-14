"""Media Saver: paste a link, get the video (MP4) or audio (MP3) on your device.

Run locally:  uvicorn main:app --reload
Needs ffmpeg installed (the Dockerfile handles this for hosting).
"""

import ipaddress
import mimetypes
import os
import re
import shutil
import socket
import tempfile
import time
from collections import defaultdict, deque
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

# Settings you can change with environment variables
MAX_MINUTES = int(os.getenv("MAX_MINUTES", "60"))      # longest media allowed
DOWNLOADS_PER_WINDOW = int(os.getenv("RATE_LIMIT", "10"))  # per visitor
INFO_PER_WINDOW = 30
RATE_WINDOW_SECONDS = 600

INDEX_FILE = Path(__file__).parent / "index.html"
BASE_OPTS = {
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,       # one item per link, never a whole playlist
    "socket_timeout": 20,
}

app = FastAPI(title="Media Saver")
_hits: dict = defaultdict(deque)


# ---------- helpers ----------

def client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def check_rate(request: Request, kind: str, limit: int) -> None:
    key = (kind, client_ip(request))
    now = time.time()
    q = _hits[key]
    while q and now - q[0] > RATE_WINDOW_SECONDS:
        q.popleft()
    if len(q) >= limit:
        raise HTTPException(429, "Too many requests. Wait a few minutes and try again.")
    q.append(now)


def validate_url(raw: str) -> str:
    url = raw.strip()
    parts = urlparse(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise HTTPException(400, "Enter a full link that starts with http:// or https://")
    try:
        addresses = socket.getaddrinfo(parts.hostname, None)
    except socket.gaierror:
        raise HTTPException(400, "That link's website couldn't be found. Check the address.")
    for info in addresses:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast):
            raise HTTPException(400, "Links to private or local addresses aren't allowed.")
    return url


def clean_error(err: Exception) -> str:
    text = re.sub(r"\x1b\[[0-9;]*m", "", str(err))
    text = text.replace("ERROR: ", "").strip()
    return (text[:220] + "…") if len(text) > 220 else text or "Couldn't read that link."


def safe_name(title: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "", title).strip(" .")
    return name[:120] or "download"


def extract(url: str, opts: dict, download: bool):
    try:
        with yt_dlp.YoutubeDL({**BASE_OPTS, **opts}) as ydl:
            return ydl.extract_info(url, download=download)
    except yt_dlp.utils.DownloadError as err:
        raise HTTPException(422, clean_error(err))


# ---------- API ----------

@app.get("/api/info")
def info(request: Request, url: str = Query(..., max_length=2000)):
    check_rate(request, "info", INFO_PER_WINDOW)
    url = validate_url(url)
    data = extract(url, {"skip_download": True}, download=False)
    duration = data.get("duration") or 0
    return {
        "title": data.get("title") or "Untitled",
        "uploader": data.get("uploader") or data.get("channel") or "",
        "thumbnail": data.get("thumbnail") or "",
        "duration": duration,
        "too_long": bool(duration and duration > MAX_MINUTES * 60),
        "max_minutes": MAX_MINUTES,
    }


@app.get("/api/download")
def download(
    request: Request,
    url: str = Query(..., max_length=2000),
    kind: str = Query("video", pattern="^(video|audio)$"),
    quality: str = Query("720", pattern="^(360|720|1080|best)$"),
):
    check_rate(request, "download", DOWNLOADS_PER_WINDOW)
    url = validate_url(url)

    meta = extract(url, {"skip_download": True}, download=False)
    if (meta.get("duration") or 0) > MAX_MINUTES * 60:
        raise HTTPException(413, f"That's longer than the {MAX_MINUTES}-minute limit.")

    workdir = tempfile.mkdtemp(prefix="dl_")
    opts = {"outtmpl": f"{workdir}/%(id)s.%(ext)s"}
    if kind == "audio":
        opts.update({
            "format": "bestaudio/best",
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }],
        })
    else:
        h = "" if quality == "best" else f"[height<={quality}]"
        opts.update({
            "format": f"bv*{h}[ext=mp4]+ba[ext=m4a]/b{h}[ext=mp4]/bv*{h}+ba/b{h}",
            "merge_output_format": "mp4",
        })

    try:
        extract(url, opts, download=True)
        files = [p for p in Path(workdir).iterdir() if p.is_file()]
        if not files:
            raise HTTPException(500, "The download finished but no file was produced.")
        path = max(files, key=lambda p: p.stat().st_size)
    except Exception:
        shutil.rmtree(workdir, ignore_errors=True)
        raise

    filename = f"{safe_name(meta.get('title') or 'download')}{path.suffix}"
    media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return FileResponse(
        path,
        filename=filename,
        media_type=media_type,
        background=BackgroundTask(shutil.rmtree, workdir, True),
    )


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/")
def home():
    return FileResponse(INDEX_FILE)
