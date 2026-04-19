#!/usr/bin/env python3
"""
ICT Transcript Database Builder
================================
Flask server + extraction pipeline for building a searchable library
of ICT YouTube transcripts stored as .md files.

Usage:
    python build_transcript_db.py              # Start Flask server on port 5001
    python build_transcript_db.py --port 8080  # Custom port

Dependencies:
    pip install -r requirements.txt
"""

import os
import re
import sys
import json
import time
import logging
import argparse
import threading
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, jsonify, request, send_from_directory
from youtube_transcript_api import YouTubeTranscriptApi

# Always invoke yt-dlp via the same Python that runs this script so it works
# whether the venv is activated or not (no dependency on PATH having yt-dlp).
_YT_DLP = [sys.executable, "-m", "yt_dlp"]

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).parent.resolve()
TRANSCRIPTS_DIR = BASE_DIR / "transcripts"
INDEX_JSON = BASE_DIR / "index.json"
INDEX_MD = BASE_DIR / "INDEX.md"
ERRORS_LOG = BASE_DIR / "errors.log"

INITIAL_DELAY = 1.5       # seconds between requests
MAX_DELAY = 30.0           # max backoff delay
BACKOFF_FACTOR = 2.0       # multiply delay on error
COOLDOWN_FACTOR = 0.8      # reduce delay on consecutive successes
MAX_RETRIES = 3            # retries per video before marking error

# ---------------------------------------------------------------------------
# Logging (file handler added inside main() so log file isn't created on import)
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("ict-db")

# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------

def sanitise_filename(title: str, max_len: int = 80) -> str:
    """Convert video title to a safe filename slug."""
    s = title.lower()
    s = re.sub(r"[^a-z0-9\s\-]", "", s)
    s = re.sub(r"[\s]+", "-", s.strip())
    s = re.sub(r"-+", "-", s).strip("-")
    return s[:max_len]


def parse_video_id(url: str) -> str | None:
    """Extract video ID from various YouTube URL formats."""
    patterns = [
        r"(?:v=|/v/)([a-zA-Z0-9_-]{11})",
        r"youtu\.be/([a-zA-Z0-9_-]{11})",
        r"(?:shorts|live|embed)/([a-zA-Z0-9_-]{11})",
    ]
    for p in patterns:
        m = re.search(p, url)
        if m:
            return m.group(1)
    return None


def parse_playlist_id(url: str) -> str | None:
    """Extract playlist ID from URL."""
    m = re.search(r"list=([a-zA-Z0-9_-]+)", url)
    return m.group(1) if m else None


def format_duration(seconds: float) -> str:
    """Convert seconds to H:MM:SS or M:SS."""
    s = int(seconds)
    h, remainder = divmod(s, 3600)
    m, sec = divmod(remainder, 60)
    if h > 0:
        return f"{h}:{m:02d}:{sec:02d}"
    return f"{m}:{sec:02d}"


def format_timestamp(seconds: float) -> str:
    """Convert seconds to (H:MM:SS) or (M:SS) timestamp."""
    s = int(seconds)
    h, remainder = divmod(s, 3600)
    m, sec = divmod(remainder, 60)
    if h > 0:
        return f"({h}:{m:02d}:{sec:02d})"
    return f"({m}:{sec:02d})"


# ---------------------------------------------------------------------------
# Index Management
# ---------------------------------------------------------------------------

def load_index() -> dict:
    """Load or initialise the master index."""
    if INDEX_JSON.exists():
        try:
            with open(INDEX_JSON, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            log.error(f"index.json corrupt ({e}); resetting. Backup saved to index.json.bak")
            try:
                INDEX_JSON.replace(INDEX_JSON.with_suffix(".json.bak"))
            except Exception:
                pass
    return {"version": 1, "last_updated": None, "playlists": {}, "videos": {}}


def save_index(index: dict):
    """Write master index to disk atomically (temp-file + rename)."""
    index["last_updated"] = datetime.now(timezone.utc).isoformat()
    tmp = INDEX_JSON.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(index, f, indent=2, ensure_ascii=False)
    os.replace(tmp, INDEX_JSON)


def rebuild_index_md(index: dict):
    """Generate human-readable INDEX.md from index.json."""
    lines = ["# ICT Transcript Database Index", ""]
    lines.append(f"Last updated: {index.get('last_updated', 'never')}")
    lines.append(f"Total videos: {len(index.get('videos', {}))}")
    lines.append("")

    # Group by playlist
    by_playlist: dict[str, list] = {}
    for vid_id, info in sorted(index.get("videos", {}).items(), key=lambda x: x[1].get("upload_date", "")):
        pl = info.get("playlist_id") or "individual"
        by_playlist.setdefault(pl, []).append((vid_id, info))

    for pl_id, videos in by_playlist.items():
        pl_title = index.get("playlists", {}).get(pl_id, {}).get("title", "Individual Videos")
        lines.append(f"## {pl_title}")
        lines.append("")
        for vid_id, info in videos:
            status = info.get("status", "unknown")
            marker = "✓" if status == "done" else "✗"
            lines.append(f"- [{marker}] {info.get('title', vid_id)} ({info.get('upload_date', '?')})")
        lines.append("")

    with open(INDEX_MD, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


def log_error(video_id: str, url: str, reason: str):
    """Append error to errors.log."""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(ERRORS_LOG, "a", encoding="utf-8") as f:
        f.write(f"[{ts}] ERROR video_id={video_id} reason=\"{reason}\" url={url}\n")


# ---------------------------------------------------------------------------
# Video Metadata via yt-dlp
# ---------------------------------------------------------------------------

def fetch_playlist_videos(playlist_url: str) -> tuple[list[dict], str | None]:
    """
    Use yt-dlp to enumerate all videos in a playlist via JSON output.
    Returns (videos, playlist_title).
    videos = list of {id, title, upload_date, duration, sequence}
    """
    import subprocess

    cmd = [
        *_YT_DLP,
        "--flat-playlist",
        "--no-download",
        "--print-json",
        "--no-warnings",
        playlist_url,
    ]

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    except FileNotFoundError:
        log.error("yt-dlp module not found. Install with: pip install yt-dlp")
        return [], None
    except subprocess.TimeoutExpired:
        log.error(f"yt-dlp timed out fetching playlist: {playlist_url}")
        return [], None

    if result.returncode != 0:
        log.error(f"yt-dlp failed (rc={result.returncode}): {result.stderr[:300]}")
        return [], None

    videos = []
    playlist_title = None

    for line in result.stdout.strip().split("\n"):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue

        # Capture playlist title from first entry that has it
        if playlist_title is None:
            playlist_title = entry.get("playlist_title") or entry.get("playlist")

        upload_date = entry.get("upload_date")
        if upload_date and len(upload_date) == 8:
            upload_date = f"{upload_date[:4]}-{upload_date[4:6]}-{upload_date[6:]}"
        elif upload_date == "":
            upload_date = None

        duration = entry.get("duration")
        if isinstance(duration, str):
            try:
                duration = float(duration)
            except (ValueError, TypeError):
                duration = None

        vid_id = entry.get("id") or entry.get("url", "").split("?v=")[-1]
        if not vid_id:
            continue

        videos.append({
            "id": vid_id,
            "title": entry.get("title") or vid_id,
            "upload_date": upload_date,
            "duration": duration,
            "sequence": entry.get("playlist_index"),
        })

    return videos, playlist_title


def fetch_video_metadata(video_id: str) -> dict | None:
    """Fetch metadata for a single video via yt-dlp JSON output."""
    import subprocess

    url = f"https://www.youtube.com/watch?v={video_id}"
    cmd = [
        *_YT_DLP,
        "--no-download",
        "--print-json",
        "--no-warnings",
        url,
    ]

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if result.returncode != 0:
            log.warning(f"yt-dlp failed for {video_id} (rc={result.returncode})")
            return None
        line = result.stdout.strip().split("\n")[0]
        if not line:
            return None
        entry = json.loads(line)
        upload_date = entry.get("upload_date")
        if upload_date and len(upload_date) == 8:
            upload_date = f"{upload_date[:4]}-{upload_date[4:6]}-{upload_date[6:]}"
        duration = entry.get("duration")
        if isinstance(duration, str):
            try:
                duration = float(duration)
            except (ValueError, TypeError):
                duration = None
        return {
            "id": entry.get("id", video_id),
            "title": entry.get("title") or video_id,
            "upload_date": upload_date,
            "duration": duration,
        }
    except Exception as e:
        log.warning(f"yt-dlp metadata failed for {video_id}: {e}")
    return None


# ---------------------------------------------------------------------------
# Transcript Extraction (youtube-transcript-api v1.x)
# ---------------------------------------------------------------------------

def fetch_transcript(video_id: str) -> tuple[list[dict] | None, str, str]:
    """
    Fetch transcript for a video using youtube-transcript-api v1.x.
    Returns: (segments, language, caption_type)
    segments = list of {text, start, duration}
    """
    try:
        ytt = YouTubeTranscriptApi()
        transcript_list = ytt.list(video_id)

        # Prefer manually created English
        try:
            t = transcript_list.find_manually_created_transcript(["en"])
            return t.fetch().to_raw_data(), "en", "manual"
        except Exception:
            pass

        # Fall back to auto-generated English
        try:
            t = transcript_list.find_generated_transcript(["en"])
            return t.fetch().to_raw_data(), "en", "auto-generated"
        except Exception:
            pass

        # Try any available language — per-transcript try/except so one bad entry doesn't abort
        for t in transcript_list:
            try:
                segs = t.fetch().to_raw_data()
                ctype = "auto-generated" if t.is_generated else "manual"
                log.info(f"Using {t.language_code} transcript for {video_id} (no English available)")
                return segs, t.language_code, ctype
            except Exception:
                continue

        return None, "", ""
    except Exception as e:
        log.warning(f"Transcript fetch failed for {video_id}: {e}")
        return None, "", ""


def segments_to_body(segments: list[dict]) -> str:
    """Convert transcript segments to timestamped text body."""
    lines = []
    for seg in segments:
        ts = format_timestamp(seg["start"])
        text = seg["text"].strip()
        if text:
            lines.append(f"{ts} {text}")
    return "\n\n".join(lines)


def build_md_content(meta: dict, segments: list[dict], language: str, caption_type: str,
                     playlist_id: str | None = None, playlist_title: str | None = None,
                     sequence: int | None = None) -> str:
    """Build complete .md file content with YAML frontmatter."""
    duration_str = format_duration(meta["duration"]) if meta.get("duration") is not None else "unknown"
    today = datetime.now().strftime("%Y-%m-%d")

    frontmatter = [
        "---",
        f'title: {json.dumps(meta.get("title", "Unknown"))}',  # json.dumps escapes quotes/backslashes
        f'video_id: "{meta["id"]}"',
        f'url: "https://www.youtube.com/watch?v={meta["id"]}"',
        f'playlist_id: {json.dumps(playlist_id)}',
        f'playlist_title: {json.dumps(playlist_title)}',
        f'upload_date: "{meta.get("upload_date", "unknown")}"',
        f'duration: "{duration_str}"',
        f'sequence: {sequence if sequence is not None else "null"}',
        f'extracted: "{today}"',
        f'language: "{language}"',
        f'caption_type: "{caption_type}"',
        "---",
    ]

    body = segments_to_body(segments)
    title = meta.get("title", "Unknown")

    return "\n".join(frontmatter) + f"\n\n# {title}\n\n{body}\n"


# ---------------------------------------------------------------------------
# Extraction Job (runs in background thread)
# ---------------------------------------------------------------------------

class ExtractionJob:
    """Manages a background extraction task."""

    def __init__(self):
        self.running = False
        self.current_title = ""
        self.completed = 0
        self.total = 0
        self.errors = 0
        self.lock = threading.Lock()

    def get_progress(self) -> dict:
        with self.lock:
            return {
                "running": self.running,
                "current": self.current_title,
                "completed": self.completed,
                "total": self.total,
                "errors": self.errors,
            }

    def run_playlist(self, playlist_url: str):
        """Extract all transcripts from a playlist."""
        try:
            playlist_id = parse_playlist_id(playlist_url)
            if not playlist_id:
                log.error(f"Could not parse playlist ID from: {playlist_url}")
                return

            log.info(f"Fetching playlist metadata: {playlist_id}")

            with self.lock:
                self.current_title = "Fetching playlist metadata..."

            videos, playlist_title = fetch_playlist_videos(playlist_url)

            if not videos:
                log.error(f"No videos found in playlist: {playlist_url}")
                return

            with self.lock:
                self.total = len(videos)

            # Create playlist subfolder
            folder_name = sanitise_filename(playlist_title) if playlist_title else playlist_id
            pl_dir = TRANSCRIPTS_DIR / folder_name
            pl_dir.mkdir(parents=True, exist_ok=True)

            index = load_index()

            # Register playlist in index
            index.setdefault("playlists", {})[playlist_id] = {
                "title": playlist_title,
                "folder": folder_name,
                "video_count": len(videos),
                "last_synced": datetime.now(timezone.utc).isoformat(),
            }

            delay = INITIAL_DELAY
            consecutive_ok = 0

            for video in videos:
                vid_id = video["id"]

                # Skip already-extracted
                if vid_id in index.get("videos", {}) and index["videos"][vid_id].get("status") == "done":
                    log.info(f"Skipping (already extracted): {vid_id}")
                    with self.lock:
                        self.completed += 1
                    continue

                with self.lock:
                    self.current_title = video.get("title", vid_id)

                success = self._extract_single(
                    video, index, playlist_id=playlist_id, playlist_title=playlist_title,
                    output_dir=pl_dir, is_playlist=True,
                )

                if success:
                    consecutive_ok += 1
                    if consecutive_ok >= 3 and delay > INITIAL_DELAY:
                        delay = max(INITIAL_DELAY, delay * COOLDOWN_FACTOR)
                    with self.lock:
                        self.completed += 1
                else:
                    consecutive_ok = 0
                    delay = min(MAX_DELAY, delay * BACKOFF_FACTOR)
                    with self.lock:
                        self.completed += 1
                        self.errors += 1

                save_index(index)
                time.sleep(delay)

            rebuild_index_md(index)
            log.info(f"Playlist extraction complete: {self.completed}/{self.total} ({self.errors} errors)")

        except Exception:
            log.exception("Playlist extraction crashed unexpectedly")
        finally:
            with self.lock:
                self.running = False

    def run_individual(self, urls: list[str]):
        """Extract transcripts for individual video URLs."""
        try:
            ind_dir = TRANSCRIPTS_DIR / "individual"
            ind_dir.mkdir(parents=True, exist_ok=True)

            index = load_index()
            delay = INITIAL_DELAY
            consecutive_ok = 0

            for url in urls:
                vid_id = parse_video_id(url)
                if not vid_id:
                    log.warning(f"Could not parse video ID from: {url}")
                    with self.lock:
                        self.completed += 1
                        self.errors += 1
                    continue

                # Skip already-extracted
                if vid_id in index.get("videos", {}) and index["videos"][vid_id].get("status") == "done":
                    log.info(f"Skipping (already extracted): {vid_id}")
                    with self.lock:
                        self.completed += 1
                    continue

                with self.lock:
                    self.current_title = f"Fetching metadata for {vid_id}..."

                meta = fetch_video_metadata(vid_id)
                if not meta:
                    meta = {"id": vid_id, "title": vid_id, "upload_date": None, "duration": None}

                video = {**meta, "sequence": None}

                with self.lock:
                    self.current_title = meta.get("title", vid_id)

                success = self._extract_single(
                    video, index, playlist_id=None, playlist_title=None,
                    output_dir=ind_dir, is_playlist=False,
                )

                if success:
                    consecutive_ok += 1
                    if consecutive_ok >= 3 and delay > INITIAL_DELAY:
                        delay = max(INITIAL_DELAY, delay * COOLDOWN_FACTOR)
                    with self.lock:
                        self.completed += 1
                else:
                    consecutive_ok = 0
                    delay = min(MAX_DELAY, delay * BACKOFF_FACTOR)
                    with self.lock:
                        self.completed += 1
                        self.errors += 1

                save_index(index)
                time.sleep(delay)

            rebuild_index_md(index)
            log.info(f"Individual extraction complete: {self.completed}/{self.total} ({self.errors} errors)")

        except Exception:
            log.exception("Individual extraction crashed unexpectedly")
        finally:
            with self.lock:
                self.running = False

    def _extract_single(self, video: dict, index: dict,
                        playlist_id: str | None, playlist_title: str | None,
                        output_dir: Path, is_playlist: bool) -> bool:
        """Extract a single video transcript. Returns True on success."""
        vid_id = video["id"]
        url = f"https://www.youtube.com/watch?v={vid_id}"

        for attempt in range(1, MAX_RETRIES + 1):
            segments, language, caption_type = fetch_transcript(vid_id)

            if segments:
                md_content = build_md_content(
                    meta=video,
                    segments=segments,
                    language=language,
                    caption_type=caption_type,
                    playlist_id=playlist_id,
                    playlist_title=playlist_title,
                    sequence=video.get("sequence"),
                )

                # vid_id suffix prevents collisions; fallback slug to vid_id if title is non-ASCII
                slug = sanitise_filename(video.get("title", vid_id)) or vid_id
                if is_playlist and video.get("sequence") is not None:
                    filename = f"{video['sequence']:03d}_{slug}_{vid_id}.md"
                else:
                    filename = f"{vid_id}.md"

                filepath = output_dir / filename
                with open(filepath, "w", encoding="utf-8") as f:
                    f.write(md_content)

                # Update index
                index.setdefault("videos", {})[vid_id] = {
                    "title": video.get("title", vid_id),
                    "playlist_id": playlist_id,
                    "upload_date": video.get("upload_date"),
                    "duration": format_duration(video["duration"]) if video.get("duration") is not None else None,
                    "file_path": str(filepath.relative_to(BASE_DIR)),
                    "status": "done",
                    "extracted": datetime.now().strftime("%Y-%m-%d"),
                }

                log.info(f"✓ Extracted: {video.get('title', vid_id)}")
                return True

            if attempt < MAX_RETRIES:
                backoff = INITIAL_DELAY * (BACKOFF_FACTOR ** attempt)
                log.warning(f"Retry {attempt}/{MAX_RETRIES} for {vid_id} (waiting {backoff:.1f}s)")
                time.sleep(backoff)

        # All retries failed
        reason = "No captions available after retries"
        log_error(vid_id, url, reason)

        index.setdefault("videos", {})[vid_id] = {
            "title": video.get("title", vid_id),
            "playlist_id": playlist_id,
            "upload_date": video.get("upload_date"),
            "duration": format_duration(video["duration"]) if video.get("duration") is not None else None,
            "file_path": None,
            "status": "error",
            "error": reason,
            "extracted": datetime.now().strftime("%Y-%m-%d"),
        }

        log.error(f"✗ Failed: {video.get('title', vid_id)} — {reason}")
        return False


# ---------------------------------------------------------------------------
# Flask Application
# ---------------------------------------------------------------------------

app = Flask(__name__, static_folder=str(BASE_DIR))
job = ExtractionJob()


@app.route("/")
def serve_ui():
    return send_from_directory(str(BASE_DIR), "index.html")


@app.route("/api/status")
def api_status():
    index = load_index()
    videos_list = []

    for vid_id, info in index.get("videos", {}).items():
        videos_list.append({
            "seq": len(videos_list) + 1,
            "title": info.get("title", vid_id),
            "playlist": index.get("playlists", {}).get(info.get("playlist_id", ""), {}).get("title", "Individual"),
            "date": info.get("upload_date") or "unknown",
            "status": info.get("status", "unknown"),
            "video_id": vid_id,
            "error": info.get("error"),
        })

    # Sort by date descending
    videos_list.sort(key=lambda v: v.get("date") or "0000", reverse=True)

    # Reassign sequence numbers after sort
    for i, v in enumerate(videos_list, 1):
        v["seq"] = i

    done = sum(1 for v in videos_list if v["status"] == "done")
    errors = sum(1 for v in videos_list if v["status"] == "error")
    playlists = len(index.get("playlists", {}))

    return jsonify({
        "total": len(videos_list),
        "extracted": done,
        "errors": errors,
        "playlists": playlists,
        "videos": videos_list,
    })


@app.route("/api/extract", methods=["POST"])
def api_extract():
    data = request.get_json()
    if not data:
        return jsonify({"error": "Invalid JSON body"}), 400

    mode = data.get("mode")
    urls = data.get("urls", [])

    if not urls:
        return jsonify({"error": "No URLs provided"}), 400

    # Check-and-set running flag atomically inside the lock to prevent race conditions
    with job.lock:
        if job.running:
            return jsonify({"error": "Extraction already in progress"}), 409
        job.running = True
        job.completed = 0
        job.errors = 0
        job.total = len(urls) if mode == "videos" else 0
        job.current_title = "Starting..."

    if mode == "playlist":
        t = threading.Thread(target=job.run_playlist, args=(urls[0],), daemon=True)
    elif mode == "videos":
        t = threading.Thread(target=job.run_individual, args=(urls,), daemon=True)
    else:
        with job.lock:
            job.running = False
        return jsonify({"error": f"Invalid mode: {mode}"}), 400

    t.start()
    return jsonify({"status": "started", "mode": mode, "url_count": len(urls)})


@app.route("/api/progress")
def api_progress():
    return jsonify(job.get_progress())


@app.route("/api/errors")
def api_errors():
    if ERRORS_LOG.exists():
        with open(ERRORS_LOG, "r", encoding="utf-8") as f:
            return jsonify({"errors": f.read().strip().split("\n")})
    return jsonify({"errors": []})


# ---------------------------------------------------------------------------
# Entry Point
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="ICT Transcript Database Builder")
    parser.add_argument("--port", type=int, default=5001, help="Flask server port (default: 5001)")
    parser.add_argument("--host", default="127.0.0.1", help="Flask server host (default: 127.0.0.1)")
    args = parser.parse_args()

    # Add file handler so extraction logs persist across server restarts
    fh = logging.FileHandler(BASE_DIR / "extraction.log", encoding="utf-8")
    fh.setFormatter(logging.Formatter("[%(asctime)s] %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S"))
    logging.getLogger().addHandler(fh)

    # Ensure directories exist
    TRANSCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
    (TRANSCRIPTS_DIR / "individual").mkdir(exist_ok=True)

    # Initialise index if missing
    if not INDEX_JSON.exists():
        save_index(load_index())

    log.info(f"Database directory: {BASE_DIR}")
    log.info(f"Starting server on http://{args.host}:{args.port}")
    app.run(host=args.host, port=args.port, debug=False)


if __name__ == "__main__":
    main()
