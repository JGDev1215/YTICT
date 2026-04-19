# ICT Transcript Database — Claude Code Task Guide

## Objective

Build a local web application that extracts YouTube video transcripts and stores them as `.md` files in an organised library. The system has two components:

1. **Python backend** (`build_transcript_db.py`) — Flask server that handles extraction, serves the UI, and manages the transcript database
2. **HTML frontend** (`index.html`) — Browser UI for submitting URLs and viewing extraction status

## Installation Location

All project files and output go to:

```
/Users/soonjeongguan/Desktop/ict-transcript-db/
```

### Directory Structure

```
ict-transcript-db/
├── build_transcript_db.py          # Main Python script (Flask backend)
├── index.html                      # Web UI
├── transcripts/                    # All .md transcript files
│   ├── PLVgHx4Z63pa.../           # Subfolder per playlist (playlist ID)
│   │   ├── 001_video-title.md
│   │   ├── 002_video-title.md
│   │   └── ...
│   └── individual/                 # Videos submitted individually (no playlist)
│       ├── aQrd75xwBS4.md
│       └── ...
├── index.json                      # Master catalog (machine-readable)
├── INDEX.md                        # Human-readable catalog
└── errors.log                      # Videos that failed extraction
```

## Dependencies

Install before running:

```bash
pip install flask youtube-transcript-api yt-dlp
```

No YouTube API key or login required. All data is publicly accessible.

## How It Works

### Startup

```bash
cd /Users/soonjeongguan/Desktop/ict-transcript-db
python build_transcript_db.py
```

This starts a Flask server on `http://localhost:5000`. Open in browser to access the UI.

### Two Input Modes

1. **Playlist mode** — User pastes a YouTube playlist URL. Backend uses `yt-dlp` to enumerate all video IDs, titles, dates, and order, then extracts transcripts for each.

2. **Individual Videos mode** — User pastes one or more YouTube video URLs (one per line). Backend extracts transcripts for each video independently.

### Extraction Pipeline (per video)

1. Fetch video metadata (title, upload date, duration) via `yt-dlp`
2. Fetch transcript via `youtube-transcript-api`
3. Format as `.md` with YAML frontmatter
4. Save to appropriate subfolder
5. Update `index.json` and `INDEX.md`
6. Log errors for videos with no available captions

### Rate Limiting Strategy

- **Adaptive delay**: Start at 1.5s between requests. On 429/error, exponential backoff (×2, max 30s). On success after backoff, gradually reduce delay.
- **Retry logic**: 3 retries per video with exponential backoff before marking as error.
- **Checkpointing**: Progress saved after each successful extraction. Re-running skips already-extracted videos (idempotent by `video_id`).

## .md File Format

Each transcript file follows this structure:

```markdown
---
title: "ICT General Market Commentary — November 24, 2025"
video_id: "yQM1Ut9V7mk"
url: "https://www.youtube.com/watch?v=yQM1Ut9V7mk"
playlist_id: "PLVgHx4Z63paYf6xk2a8KKuf2CYJ8SX0Wy"
playlist_title: "ICT General Market Commentary"
upload_date: "2025-11-24"
duration: "2:14:33"
sequence: 1
extracted: "2026-04-19"
language: "en"
caption_type: "auto-generated"
---

# ICT General Market Commentary — November 24, 2025

(0:00) welcome everyone to today's session...

(0:15) we're going to look at the dollar index...

(1:23) now if you look at this fair value gap...
```

### Frontmatter Fields

| Field | Source | Notes |
|-------|--------|-------|
| `title` | yt-dlp metadata | Exact YouTube title |
| `video_id` | URL parse | 11-char YouTube ID |
| `url` | Constructed | Full watch URL |
| `playlist_id` | URL parse or `null` | Only if from playlist |
| `playlist_title` | yt-dlp metadata or `null` | Only if from playlist |
| `upload_date` | yt-dlp metadata | ISO format YYYY-MM-DD |
| `duration` | yt-dlp metadata | H:MM:SS format |
| `sequence` | Playlist position | 1-indexed, `null` if individual |
| `extracted` | Script runtime | Date of extraction |
| `language` | transcript-api | Caption language code |
| `caption_type` | transcript-api | "auto-generated" or "manual" |

### Transcript Body

- Timestamps in `(H:MM:SS)` or `(M:SS)` format at the start of each segment
- Raw transcript text — no cleanup, no punctuation correction, no inference
- Preserve exactly what YouTube captions return
- Line breaks between timestamp segments

## API Endpoints (Flask)

The HTML frontend communicates with these endpoints:

### `GET /`
Serves `index.html`

### `GET /api/status`
Returns current database state:
```json
{
  "total": 47,
  "extracted": 43,
  "errors": 2,
  "playlists": 3,
  "videos": [
    {
      "seq": 1,
      "title": "...",
      "playlist": "...",
      "date": "2025-11-24",
      "status": "done",
      "video_id": "yQM1Ut9V7mk"
    }
  ]
}
```

### `POST /api/extract`
Starts extraction job:
```json
{
  "mode": "playlist",
  "urls": ["https://www.youtube.com/watch?v=...&list=..."]
}
```
or:
```json
{
  "mode": "videos",
  "urls": [
    "https://www.youtube.com/watch?v=abc",
    "https://www.youtube.com/watch?v=def"
  ]
}
```
Returns immediately with job ID. Extraction runs in background thread.

### `GET /api/progress`
Returns current extraction progress:
```json
{
  "running": true,
  "current": "ICT Mentorship — Ep. 12",
  "completed": 12,
  "total": 28,
  "errors": 1
}
```

### `GET /api/errors`
Returns list of failed extractions with error details.

## index.json Schema

Master catalog for all extracted transcripts:

```json
{
  "version": 1,
  "last_updated": "2026-04-19T14:30:00Z",
  "playlists": {
    "PLVgHx4Z63paYf6xk2a8KKuf2CYJ8SX0Wy": {
      "title": "ICT General Market Commentary",
      "video_count": 45,
      "last_synced": "2026-04-19T14:30:00Z"
    }
  },
  "videos": {
    "yQM1Ut9V7mk": {
      "title": "ICT General Market Commentary — November 24, 2025",
      "playlist_id": "PLVgHx4Z63paYf6xk2a8KKuf2CYJ8SX0Wy",
      "upload_date": "2025-11-24",
      "duration": "2:14:33",
      "file_path": "transcripts/PLVgHx4Z63pa.../001_ict-general-market-commentary-november-24-2025.md",
      "status": "done",
      "extracted": "2026-04-19"
    }
  }
}
```

## Filename Sanitisation Rules

Video titles → filenames:
- Lowercase
- Replace spaces with hyphens
- Strip characters not in `[a-z0-9\-]`
- Collapse multiple hyphens
- Truncate to 80 chars
- Prefix with zero-padded sequence number for playlist videos (e.g. `001_`)
- Use `video_id` as filename for individual videos

## Error Handling

Log to `errors.log` with format:
```
[2026-04-19 14:30:00] ERROR video_id=yQM1Ut9V7mk reason="No captions available" url=https://...
```

Common failure reasons:
- No captions available (live stream without auto-captions)
- Video is private or deleted
- Age-restricted content
- Region-locked
- Rate limited (after all retries exhausted)

## Incremental / Idempotent Behaviour

- Before extracting, check `index.json` for existing `video_id`
- Skip already-extracted videos (status "done")
- Re-attempt videos with status "error" only if `--retry-errors` flag is passed
- For playlists: detect new videos added since last sync

## Key Constraints

- **ZERO INFERENCE**: Transcript content is raw — no cleanup, no punctuation, no interpretation
- **No YouTube login required**: All public data
- **Adaptive rate limiting**: Self-adjusting delay, not fixed
- **Checkpoint after every video**: Never lose progress
- **Idempotent**: Safe to re-run at any time

## UI ↔ Backend Integration Notes

The provided `index.html` is a demo with simulated data. To make it functional:

1. Replace hardcoded `demoData` array with a `fetch('/api/status')` call on page load
2. Wire Extract buttons to `POST /api/extract` with the appropriate mode and URLs
3. Poll `GET /api/progress` every 500ms while extraction is running to update progress bar
4. Refresh table data from `/api/status` when extraction completes
5. Keep all existing UI features: tabs, search, stats bar, URL validation, URL counter

The UI design, CSS, and layout are final — only the JavaScript data layer needs updating.
