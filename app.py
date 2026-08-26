"""
Vyral Labs — TikTok Video Downloader (MVP 1)
Backend server: accepts TikTok URLs, downloads HD videos without watermark,
organises by creator username, and serves a ZIP file.
"""

import csv
import io
import os
import re
import uuid
import shutil
import zipfile
import threading
import time
from pathlib import Path

from flask import Flask, request, jsonify, send_file, send_from_directory, session, redirect, url_for
from flask_cors import CORS

import requests
import yt_dlp

# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------

# Auto-detect whether frontend files are in a "static/" subfolder or at root.
# (GitHub upload sometimes flattens folder structure.)
_app_dir = os.path.dirname(os.path.abspath(__file__))
_static_dir = "static" if os.path.isdir(os.path.join(_app_dir, "static")) else "."

app = Flask(__name__, static_folder=_static_dir, static_url_path="/static")
app.secret_key = os.environ.get("SECRET_KEY", "vyral-labs-tiktok-downloader-default-key")
CORS(app)

# Set the real password via the SITE_PASSWORD env var — don't hardcode it here,
# this file is in a public repo.
SITE_PASSWORD = os.environ.get("SITE_PASSWORD", "changeme")

DOWNLOAD_DIR = Path(os.environ.get("DOWNLOAD_DIR", "/tmp/vyral_downloads"))
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

MAX_VIDEOS = int(os.environ.get("MAX_VIDEOS_PER_BATCH", 50))
JOB_EXPIRY_HOURS = 2

# Instagram and TikTok are scraped via Apify's hosted actors instead of yt-dlp.
# yt-dlp's TikTok/Instagram extractors are in a constant arms race against
# each platform's anti-bot challenges and break every few weeks; Apify runs
# these through their own managed proxy pool and maintains the scrapers
# themselves, so there's no account-ban risk and no shared-IP rate limiting
# on our side.
APIFY_API_TOKEN = os.environ.get("APIFY_API_TOKEN", "")
APIFY_INSTAGRAM_ACTOR = "apify~instagram-scraper"
APIFY_TIKTOK_ACTOR = "clockworks~tiktok-scraper"

# In-memory job store (fine for MVP — no database needed)
jobs: dict = {}
jobs_lock = threading.Lock()

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def cleanup_old_jobs():
    """Delete jobs (and their ZIP files) older than JOB_EXPIRY_HOURS."""
    now = time.time()
    with jobs_lock:
        expired = [
            jid
            for jid, job in jobs.items()
            if now - job["created_at"] > JOB_EXPIRY_HOURS * 3600
        ]
        for jid in expired:
            job = jobs.pop(jid)
            zip_path = job.get("zip_path")
            if zip_path and os.path.exists(zip_path):
                os.remove(zip_path)
            job_dir = DOWNLOAD_DIR / jid
            if job_dir.exists():
                shutil.rmtree(job_dir, ignore_errors=True)


def sanitize(name: str, max_length: int = 80) -> str:
    """Make a string safe for use as a filename."""
    name = re.sub(r"[^\w\s\-]", "", name)
    name = re.sub(r"\s+", "_", name.strip())
    return name[:max_length] if name else "untitled"


def username_from_url(url: str) -> str | None:
    """Extract @username from a full TikTok URL (won't work for short links)."""
    m = re.search(r"tiktok\.com/@([^/?#]+)", url)
    return m.group(1) if m else None


def apify_scrape_instagram(url: str) -> dict:
    """Scrape a single Instagram post/reel via Apify's hosted Instagram Scraper actor."""
    if not APIFY_API_TOKEN:
        raise RuntimeError("APIFY_API_TOKEN is not configured.")

    results_type = "reels" if ("/reel/" in url or "/reels/" in url) else "posts"

    resp = requests.post(
        f"https://api.apify.com/v2/acts/{APIFY_INSTAGRAM_ACTOR}/run-sync-get-dataset-items",
        params={"token": APIFY_API_TOKEN},
        json={"directUrls": [url], "resultsType": results_type, "resultsLimit": 1},
        timeout=90,
    )
    resp.raise_for_status()
    items = resp.json()
    if not items:
        raise RuntimeError(
            "Apify returned no data for this URL — the post may be private, "
            "deleted, or the link is invalid."
        )
    return items[0]


def apify_scrape_tiktok(url: str) -> dict:
    """Scrape a single TikTok video via Apify's hosted TikTok Scraper actor.

    shouldDownloadVideos re-hosts the video on Apify's own storage, since
    TikTok's raw CDN links are short-lived and signed to the scraping
    session — the Apify-hosted copy stays fetchable afterwards.
    """
    if not APIFY_API_TOKEN:
        raise RuntimeError("APIFY_API_TOKEN is not configured.")

    resp = requests.post(
        f"https://api.apify.com/v2/acts/{APIFY_TIKTOK_ACTOR}/run-sync-get-dataset-items",
        params={"token": APIFY_API_TOKEN},
        json={"postURLs": [url], "shouldDownloadVideos": True, "resultsPerPage": 1},
        timeout=180,
    )
    resp.raise_for_status()
    items = resp.json()
    if not items:
        raise RuntimeError(
            "Apify returned no data for this URL — the video may be private, "
            "deleted, or the link is invalid."
        )
    return items[0]


# ---------------------------------------------------------------------------
# Download worker (runs in a background thread)
# ---------------------------------------------------------------------------


def process_job(job_id: str):
    with jobs_lock:
        job = jobs.get(job_id)
    if not job:
        return

    job["status"] = "processing"
    job_dir = DOWNLOAD_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    for video in job["videos"]:
        video["status"] = "downloading"
        url = video["url"]
        is_instagram = "instagram.com" in url
        is_tiktok = "tiktok.com" in url

        try:
            if is_tiktok:
                # --- TikTok: scrape + download via Apify --------------------
                item = apify_scrape_tiktok(url)

                author = item.get("authorMeta") or {}
                username = (author.get("name") or username_from_url(url) or "unknown").lstrip("@")
                username_safe = sanitize(username)

                video_id = str(item.get("id") or "")
                title = item.get("text") or video_id or "video"
                title_safe = sanitize(title, max_length=60)

                user_dir = job_dir / username_safe
                user_dir.mkdir(exist_ok=True)

                media_urls = item.get("mediaUrls") or []
                media_url = media_urls[0] if media_urls else None
                if not media_url:
                    raise RuntimeError("No downloadable media found for this video.")

                filename = f"{title_safe}_{video_id}" if video_id else title_safe
                output_path = user_dir / f"{filename}.mp4"

                media_resp = requests.get(
                    media_url, params={"token": APIFY_API_TOKEN}, stream=True, timeout=60
                )
                media_resp.raise_for_status()
                with open(output_path, "wb") as f:
                    for chunk in media_resp.iter_content(chunk_size=256 * 1024):
                        f.write(chunk)

                video_meta = item.get("videoMeta") or {}
                video["status"] = "done"
                video["username"] = username
                video["caption"] = (item.get("text") or "")[:500]
                video["views"] = item.get("playCount")
                video["comments"] = item.get("commentCount")
                video["reposts"] = item.get("shareCount")
                video["duration"] = video_meta.get("duration")
                video["upload_date"] = item.get("createTimeISO") or ""

            elif is_instagram:
                # --- Instagram: scrape + download via Apify -----------------
                item = apify_scrape_instagram(url)

                username = (item.get("ownerUsername") or username_from_url(url) or "unknown").lstrip("@")
                username_safe = sanitize(username)

                title = item.get("caption") or item.get("shortCode") or "video"
                title_safe = sanitize(title, max_length=60)
                video_id = item.get("shortCode") or str(item.get("id") or "")

                user_dir = job_dir / username_safe
                user_dir.mkdir(exist_ok=True)

                media_url = item.get("videoUrl") or item.get("displayUrl")
                if not media_url:
                    raise RuntimeError("No downloadable media found for this post.")
                ext = "mp4" if item.get("videoUrl") else "jpg"

                filename = f"{title_safe}_{video_id}" if video_id else title_safe
                output_path = user_dir / f"{filename}.{ext}"

                media_resp = requests.get(media_url, stream=True, timeout=60)
                media_resp.raise_for_status()
                with open(output_path, "wb") as f:
                    for chunk in media_resp.iter_content(chunk_size=256 * 1024):
                        f.write(chunk)

                video["status"] = "done"
                video["username"] = username
                video["caption"] = (item.get("caption") or "")[:500]
                video["views"] = item.get("videoViewCount") or item.get("videoPlayCount")
                video["comments"] = item.get("commentsCount")
                video["reposts"] = None
                video["duration"] = item.get("videoDuration")
                video["upload_date"] = item.get("timestamp") or ""

            else:
                # --- YouTube Shorts / Facebook: yt-dlp -----------------------
                with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True}) as ydl:
                    info = ydl.extract_info(url, download=False)

                username = (
                    info.get("uploader")
                    or info.get("creator")
                    or info.get("channel")
                    or username_from_url(info.get("webpage_url", url))
                    or username_from_url(url)
                    or "unknown"
                )
                username = username.lstrip("@")
                username_safe = sanitize(username)

                title = info.get("title") or info.get("id") or "video"
                title_safe = sanitize(title, max_length=60)
                video_id = info.get("id", "")

                user_dir = job_dir / username_safe
                user_dir.mkdir(exist_ok=True)

                filename = f"{title_safe}_{video_id}" if video_id else title_safe
                output_tpl = str(user_dir / f"{filename}.%(ext)s")

                ydl_opts = {
                    "format": "best[ext=mp4]/best",
                    "outtmpl": output_tpl,
                    "quiet": True,
                    "no_warnings": True,
                    "socket_timeout": 30,
                    "retries": 3,
                }

                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    ydl.download([url])

                video["status"] = "done"
                video["username"] = username
                video["caption"] = (info.get("description") or info.get("title") or "")[:500]
                video["views"] = info.get("view_count") or info.get("play_count")
                video["comments"] = info.get("comment_count")
                video["reposts"] = info.get("repost_count")
                video["duration"] = info.get("duration")  # seconds
                video["upload_date"] = info.get("upload_date") or ""  # YYYYMMDD

        except Exception as exc:
            video["status"] = "failed"
            video["error"] = str(exc)[:300]

    # --- Step 4: zip everything up -----------------------------------------
    done_count = sum(1 for v in job["videos"] if v["status"] == "done")

    if done_count > 0:
        zip_path = DOWNLOAD_DIR / f"{job_id}.zip"
        with zipfile.ZipFile(str(zip_path), "w", zipfile.ZIP_DEFLATED) as zf:
            for root, _dirs, files in os.walk(str(job_dir)):
                for fname in files:
                    full = os.path.join(root, fname)
                    arcname = os.path.relpath(full, str(job_dir))
                    zf.write(full, arcname)

            # Write report.csv into the ZIP
            buf = io.StringIO()
            writer = csv.DictWriter(
                buf,
                fieldnames=["Username", "Caption", "URL", "Views", "Comments", "Reposts", "Duration (s)", "Date"],
                lineterminator="\r\n",
            )
            writer.writeheader()
            for v in job["videos"]:
                if v["status"] == "done":
                    raw_date = v.get("upload_date") or ""
                    date_str = (
                        f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:]}"
                        if len(raw_date) == 8
                        else raw_date
                    )
                    writer.writerow({
                        "Username": f"@{v.get('username', '')}",
                        "Caption": v.get("caption", ""),
                        "URL": v["url"],
                        "Views": v.get("views") if v.get("views") is not None else "",
                        "Comments": v.get("comments") if v.get("comments") is not None else "",
                        "Reposts": v.get("reposts") if v.get("reposts") is not None else "",
                        "Duration (s)": v.get("duration") if v.get("duration") is not None else "",
                        "Date": date_str,
                    })
            zf.writestr("report.csv", buf.getvalue())
        job["zip_path"] = str(zip_path)

    # clean up the unzipped folder
    shutil.rmtree(str(job_dir), ignore_errors=True)
    job["status"] = "completed"


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


LOGIN_PAGE = """
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>Vyral Labs — Login</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    height: 100%;
    font-family: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
    background: #09090b;
    color: #fafafa;
  }}
  body {{ display: flex; align-items: center; justify-content: center; }}
  .card {{
    width: 100%;
    max-width: 360px;
    background: #18181b;
    border: 1px solid #27272a;
    border-radius: 12px;
    padding: 32px;
  }}
  h1 {{ font-size: 20px; margin-bottom: 24px; text-align: center; }}
  input {{
    width: 100%;
    background: #0f0f12;
    border: 1px solid #27272a;
    border-radius: 8px;
    color: #fafafa;
    padding: 12px 14px;
    font-size: 15px;
    margin-bottom: 12px;
  }}
  input:focus {{ outline: none; border-color: #8b5cf6; }}
  button {{
    width: 100%;
    background: #8b5cf6;
    border: none;
    border-radius: 8px;
    color: #fafafa;
    padding: 12px 14px;
    font-size: 15px;
    font-weight: 600;
    cursor: pointer;
  }}
  button:hover {{ background: #a78bfa; }}
  .error {{ color: #ef4444; font-size: 13px; margin-bottom: 12px; text-align: center; }}
</style>
</head>
<body>
  <form class="card" method="POST">
    <h1>Vyral Labs</h1>
    {error_html}
    <input type="password" name="password" placeholder="Password" autofocus>
    <button type="submit">Enter</button>
  </form>
</body>
</html>
"""


@app.before_request
def require_login():
    if request.endpoint in ("login", "static"):
        return
    if not session.get("authed"):
        return redirect(url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    error = ""
    if request.method == "POST":
        if request.form.get("password") == SITE_PASSWORD:
            session["authed"] = True
            return redirect(url_for("index"))
        error = '<p class="error">Incorrect password.</p>'
    return LOGIN_PAGE.format(error_html=error)


@app.route("/")
def index():
    return send_from_directory(_static_dir, "index.html")


@app.route("/api/download", methods=["POST"])
def start_download():
    cleanup_old_jobs()

    data = request.get_json(force=True)
    raw_urls = data.get("urls", [])

    if not raw_urls:
        return jsonify({"error": "No URLs provided."}), 400

    urls = []
    for url in raw_urls:
        url = url.strip()
        if url and ("tiktok.com" in url or "instagram.com" in url or "youtube.com/shorts" in url or "youtu.be" in url or "facebook.com" in url or "fb.watch" in url):
            urls.append(url)

    if not urls:
        return (
            jsonify(
                {
                    "error": "No valid URLs found. "
                    "Make sure each URL contains tiktok.com, instagram.com, youtube.com/shorts, or facebook.com."
                }
            ),
            400,
        )

    if len(urls) > MAX_VIDEOS:
        return (
            jsonify({"error": f"Too many URLs. Maximum is {MAX_VIDEOS} per batch."}),
            400,
        )

    job_id = uuid.uuid4().hex[:12]
    job = {
        "id": job_id,
        "status": "pending",
        "created_at": time.time(),
        "videos": [
            {"url": u, "status": "pending", "username": None, "error": None}
            for u in urls
        ],
        "zip_path": None,
    }

    with jobs_lock:
        jobs[job_id] = job

    thread = threading.Thread(target=process_job, args=(job_id,), daemon=True)
    thread.start()

    return jsonify({"job_id": job_id})


@app.route("/api/status/<job_id>")
def get_status(job_id):
    with jobs_lock:
        job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "Job not found."}), 404
    return jsonify(
        {
            "id": job["id"],
            "status": job["status"],
            "videos": job["videos"],
            "zip_ready": job["zip_path"] is not None,
        }
    )


@app.route("/api/debug")
def debug():
    return jsonify({
        "apify_token_set": bool(APIFY_API_TOKEN),
        "yt_dlp_version": yt_dlp.version.__version__,
    })


@app.route("/api/download-zip/<job_id>")
def download_zip(job_id):
    with jobs_lock:
        job = jobs.get(job_id)
    if not job or not job.get("zip_path"):
        return jsonify({"error": "ZIP not ready or job not found."}), 404
    return send_file(
        job["zip_path"],
        mimetype="application/zip",
        as_attachment=True,
        download_name="tiktok_videos.zip",
    )


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    print(f"Vyral Labs TikTok Downloader running on http://localhost:{port}")
    app.run(host="0.0.0.0", port=port, debug=True)
