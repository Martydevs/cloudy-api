# Plan: RapidAPI `youtube86` as a fallback download engine (`/convert` + `/status`)

Status: **ready to implement** (the live check in Step 0 was done on 2026-12-04; results below).
This replaces the first plan, which assumed `/links` returned direct video and audio streams. It doesn't.

## Goal
Add a second download engine that uses the RapidAPI **youtube86** API. It runs only when pytubefix
fails for a reason on our side (`bot_check` or `download_failed`). It returns the same formats
as today: MP4 at 720p or 1080p, and MP3 at 192k. Routes, the jobs API and the Nuxt contract don't
change. When `RAPIDAPI_KEY` is unset, behavior is exactly the same as today.

## Live findings (Step 0, verified with curl on 2026-12-04)

### Endpoints (the docs show the wrong path for `/links`)
| Call | Method + path | Notes |
|---|---|---|
| links | `POST /api/youtube/links` body `{"url": "<watch url>"}` | `/links` returns 404 `Endpoint '/links' does not exist` |
| convert | `GET /convert?i=<opaque>` | The path comes exactly as given in a `urls[].url` entry of `/links` (relative, ~1.9k chars, already URL-encoded) |
| status | `GET /status/{taskId}` | Poll until `status == "finished"` |

Host `youtube86.p.rapidapi.com`. Headers: `x-rapidapi-key`, `x-rapidapi-host`, plus
`content-type: application/json` on POST. Response headers include `X-RateLimit-Requests-Limit`
and `X-RateLimit-Requests-Remaining`.

### `/links` response (200), cleaned up
It's a **list** with one object:
```json
[{
  "resourceId": "dQw4w9WgXcQ",
  "urls": [
    {"url": "/convert?i=WlplTnp...", "name": "MP4", "subName": "1080", "type": "mp4", "extension": "mp4", "quality": "1080"},
    {"url": "/convert?i=WlplTnp...", "name": "MP4", "subName": "720",  "type": "mp4", "extension": "mp4", "quality": "720"},
    {"url": "/convert?i=WlplTnp...", "name": "MP4", "subName": "480",  "type": "mp4", "extension": "mp4", "quality": "480"},
    {"url": "https://rr1---sn-....googlevideo.com/videoplayback?expire=...&ip=79.103.206.51&...",
     "name": "MP4", "subName": "360", "type": "mp4", "extension": "mp4", "quality": "360",
     "qualityNumber": 360, "audio": false, "itag": "18", "videoCodec": "avc1", "audioCodec": "mp4a", "isBundle": true}
  ],
  "meta": {"title": "Rick Astley - Never Gonna Give You Up (Official Video) (4K Remaster)",
           "sourceUrl": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "duration": "3:33", "tags": "..."},
  "pictureUrl": "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg",
  "videoQuality": [360],
  "service": "youtube.com"
}]
```
- `quality` is a **string**, and `itag` can be a string too. Parse defensively.
- **There are no separate video-only or audio-only links, and no audio option at all.** 480p and above
  come only as `/convert` tasks. The only direct link is the 360p combined stream (itag 18).
- The direct link is **pinned to the provider's IP** (`ip=79.103.206.51`), so it will probably return
  403 from Railway. This is untested: the dev network blocks all YouTube and googlevideo traffic.
- `meta.duration` is text: `"m:ss"` or `"h:mm:ss"`, and a Short returns `"0:01"`.
- A Short (`/shorts/tPEE9ZwTmy0`) returned only 480p (convert) and 360p (direct).

### `/convert` and `/status`
- `GET /convert?i=...` → `200 {"taskId": "f0d1d5e9304be13890ab8a72f06d4b37"}`
- `GET /status/{taskId}` while running:
  `{"status":"processing","downloadProgress":0..100,"convertProgress":0..100, ...}`
- When finished:
  ```json
  {"id":"dQw4w9WgXcQ","title":"...","status":"finished","progress":0,"step":1,"stepLabel":"Fetching",
   "downloadProgress":100,"convertProgress":100,
   "downloadUrl":"https://api.fileproxy.pro/download-file/<opaque>"}
  ```
  (`progress` stays 0; use `downloadProgress` and `convertProgress` instead.)
- Timing for a 3:33 video: 720p finished in under 15 s. 1080p took about 90 s (download 0→50→100, then convert 0→99→100).
- Failure values of `status` weren't seen. Treat anything except `processing`/`finished` as a failure.

### The converted file (`api.fileproxy.pro`)
- 720p: H.264 1280×720 + AAC 128k/44.1k, 30 MB, downloaded **from our IP** in 5 s.
- 1080p: H.264 1920×1080 + AAC, 84 MB. The **first attempt stopped at 22 MB of 84 MB** (curl: response
  ended with bytes missing). A full retry worked in 14 s.
- Headers: `Content-Type: application/octet-stream`, `Content-Length`, a `Content-Disposition` filename,
  and `Accept-Ranges: bytes`. **Resuming with Range does not work** (the server returns 200 from the
  start), so every retry must start the download over.
- The output is ready-to-serve MP4 (H.264 + AAC), so **no ffmpeg merge is needed** for MP4.

### Errors
| Case | Response |
|---|---|
| bad or unsubscribed key | `403 {"message":"You are not subscribed to this API."}` |
| deleted or nonexistent video | `404 {"response":5,"response_type":"file not found","error_type":"not_found","content_type":"video","success":false,"message":"File not found. ..."}` |
| private video | probably the same 404 (an untested ID gave `not_found`); can't be told apart from deleted |
| wrong path | `404 {"message":"Endpoint '/x' does not exist"}` |
| 429 / 5xx | not seen; handle them in the generic way |

### Quota and cost
Free Basic plan: 1,000 requests a month (hard limit), 1,000 an hour, 10 GB of RapidAPI bandwidth.
**Every call counts, including each `/status` poll.** One download costs 1 links + 1 convert +
N polls, so about 5–15 requests, or roughly **100–200 fallback downloads a month**. The file comes
from `api.fileproxy.pro`, not through RapidAPI, so it shouldn't count toward the RapidAPI bandwidth.
`api.fileproxy.pro` is a new third party that serves the media.

## Security (already done)
`.mcp.json` now uses `"x-api-key: ${RAPIDAPI_KEY}"`. The literal key was never committed.
Don't add any key to tracked files.

## Changes

### 1. Shared ffmpeg helpers → `services/downloader.py`
- Move `FfmpegRunner`, `run_ffmpeg` and `MP3_BITRATE` from `pytubefix_downloader.py` into `downloader.py`.
  Add a `mp3_ffmpeg_args(src: Path, out: Path) -> list[str]` helper that returns
  `["ffmpeg","-y","-loglevel","error","-i",src,"-vn","-c:a","libmp3lame","-b:a",MP3_BITRATE,out]`.
- `pytubefix_downloader.py` imports them back, keeping the names re-exported so existing tests and
  patches still work (check `tests/unit/test_pytubefix_downloader.py` for `run_ffmpeg` and `subprocess` patch targets).

### 2. `FallbackDownloader(primary, fallback)` in `services/downloader.py`
Implements `VideoDownloader`.
- **download:**
  1. Run the primary engine.
  2. On a `DownloaderError` with `client_error=False` and `code in {"bot_check","download_failed"}`,
     log `download.fallback video_id=%s code=%s` at warning level, delete the partial output
     (`dest/{id}.{ext}`) and run the fallback engine.
  3. Re-raise these without fallback: `Cancelled`, `ffmpeg_missing`, and every client error.
  4. If the fallback also fails:
     - fallback error is a client error, or `Cancelled` → raise it
     - otherwise → log it and raise the **primary's** original error
- **Progress:** wrap `on_progress` with a "max so far" clamp shared by both engines, so the
  job's progress never goes backwards.
- **probe:** the same rule as download.
- `ffmpeg_missing` from the primary is a real environment problem; don't fall back.

### 3. Config (`config.py`, `.env.example`)
| Setting | Type, default | Notes |
|---|---|---|
| `RAPIDAPI_KEY` | `SecretStr \| None = None` | add to the `_empty_to_none` validator; unset = no fallback |
| `RAPIDAPI_YOUTUBE_HOST` | `str = "youtube86.p.rapidapi.com"` | |
| `RAPIDAPI_TIMEOUT_SECONDS` | `float = 30`, `gt=0` | for each API call (links, convert, status) |
| `RAPIDAPI_POLL_SECONDS` | `float = 8`, `gt=0` | each poll costs quota |
| `RAPIDAPI_CONVERT_TIMEOUT_SECONDS` | `float = 300`, `gt=0` | how long to wait for a conversion task |
| `RAPIDAPI_MEDIA_HOSTS` | `Annotated[list[str], NoDecode]`, default `["fileproxy.pro","googlevideo.com"]` | comma-separated host suffixes; parse like `allowed_origins` (strip, lowercase, drop empty values) |

### 4. `services/rapidapi_downloader.py`: `RapidApiDownloader`
Constructor: `(settings, *, transport: httpx.BaseTransport | None = None, ffmpeg_runner=run_ffmpeg,
which=shutil.which, sleep=time.sleep, now=time.monotonic)`. It uses one sync
`httpx.Client(base_url=f"https://{host}", trust_env=False, timeout=settings.rapidapi_timeout_seconds,
transport=transport, follow_redirects=False)`. Media downloads use a separate client (or per-request settings)
with `follow_redirects=False` and a longer read timeout (e.g. 60 s for each read). If a redirect
is needed in practice, follow it by hand and re-check each hop against the allowlist.

**Parsing:** an internal `@dataclass Source(url: str, quality: int, is_convert: bool)` plus
`Links(title: str, duration: int | None, thumbnail: str | None, sources: list[Source])`.
- Accept the response as a list (use the first item) or as a dict.
- `quality` comes from `quality`, then `qualityNumber`, then `subName`, converted with `int()`. Skip entries that don't parse,
  that aren't MP4 (`extension`/`type`), or whose `url` is neither `https://...` nor starts with `/convert?`.
- duration: `"h:mm:ss" | "m:ss" | "ss"` → seconds, otherwise `None`.
- An unexpected response shape or invalid JSON → `DownloaderError("download_failed", ..., client_error=False)`.

**Error mapping for the API calls (links, convert, status):**
- 404 with JSON `error_type == "not_found"` → `DownloaderError("unavailable", message)` (client error)
- 401/403 → log `rapidapi.auth status=%s`; `download_failed`, `client_error=False`
- 429 → `download_failed` "fallback quota exceeded", `client_error=False`
- other 4xx/5xx, `httpx.TimeoutException`, `httpx.TransportError` → `download_failed`, `client_error=False`
- Never log the key or the full convert or download URLs (they're long, opaque, and may hold tokens).

**probe(video_id):** check `ProbeCache` first, then call `/links` and return `VideoInfo`:
- `title` = meta.title or the id; `duration` from the parse step; `thumbnail` = `pictureUrl`; `channel` = None
- `available_heights` = the sorted unique qualities; `live=False`
- `downloadable` and `reason` from `not_downloadable_reason(...)`

**download(video_id, fmt, dest, on_progress, is_cancelled):**
1. If `which("ffmpeg")` is None and `fmt is Format.MP3` → raise `ffmpeg_missing`. MP4 doesn't need
   ffmpeg here, but keep the check for every format if that's simpler and consistent; pick one and test it.
2. Call `/links`.
3. Choose the source:
   - **MP4:** the highest `quality <= fmt.max_height`. If none fits → `DownloaderError("format_unavailable", f"No stream up to {h}p is available")`.
   - **MP3:** the lowest-quality `/convert` source. If there isn't one, use the lowest source of any kind (the direct link).
4. Get the media URL:
   - **convert source:** `GET source.url` (relative, appended to the base URL exactly as given; don't re-encode)
     → `taskId` (it must match `^[0-9a-zA-Z_-]{1,128}$`). Then loop:
     - check `is_cancelled()`, then `sleep(poll)`, then `GET /status/{taskId}`
     - report progress as `(downloadProgress + convertProgress) / 200 * 0.5`
     - `finished` with a `downloadUrl` → done
     - `processing` → continue
     - anything else, or past the deadline (`now()`) → `download_failed`
   - **direct source:** use `source.url`.
5. Download the media URL:
   - It must be `https`, and its host must equal or end with `"." + suffix` for some suffix in the allowlist.
     Otherwise → `download_failed` "untrusted media host" (and log the host only).
   - Stream into `dest/{id}.part.mp4` with 64 KiB chunks. On every chunk check `is_cancelled()`
     (raise `Cancelled`) and report `0.5 + fraction * 0.45` when there's a `Content-Length`.
   - Treat these as a failed attempt: a non-200 status, a byte count different from `Content-Length`, a
     `httpx.TransportError` or `TimeoutException`. Make 3 attempts, each restarting from byte 0 (truncate the file).
     After the last one → `download_failed`.
6. Finish:
   - **MP4:** `part.replace(dest/{id}.mp4)`; `actual_height = source.quality`.
   - **MP3:** `run_ffmpeg(mp3_ffmpeg_args(part, dest/{id}.mp3))`; `actual_height=None`.
   - `title` comes from `meta.title` (or the status `title`).
7. Clean up as `PytubefixDownloader.download` does: always delete the part file in `finally`, delete the
   output on any failure, and call `on_progress(1.0)` on success.

**Progress phases:** 0–0.5 waiting for the conversion (0 for direct sources), 0.5–0.95 file download,
then ffmpeg, then 1.0. Report a value only when it's higher than the last one.

### 5. Wiring in `main.py`
- In `create_app`, when no `downloader` is injected:
  `primary = PytubefixDownloader(settings)`. If `settings.rapidapi_key` is set,
  `FallbackDownloader(primary, RapidApiDownloader(settings))`; otherwise use `primary`.
- The job manager and the metadata fallback (`fallback=downloader` in routers) pick it up automatically.
- `/healthz` gains `rapidapi_fallback: bool`. It's informational only and doesn't change `status` or the 503
  (check the `Health` model / `check_dependencies`). Log the flag at startup.

### 6. Docs
README, `AGENTS.md` notes, `.env.example`, and the FastAPI/Scalar description should say:
- the fallback is optional and only runs for our-side failures
- it uses RapidAPI quota (about 5–15 requests per download on the 1,000-a-month free plan)
- media is served from `api.fileproxy.pro`
- MP3 from the fallback is made from the AAC 128k source

## Tests (`bun run test`; coverage stays at 90% or higher; `--strict-markers` is on)
- `tests/unit/test_rapidapi_downloader.py` uses `httpx.MockTransport`, fixtures copied from the responses
  above (keep string `quality`), a fake `sleep`/`now`, and a fake ffmpeg runner:
  - parsing: list or dict response, string or int quality, entries skipped, duration formats, malformed JSON or shape
  - MP4 picks: 1080 → 1080; 720 → 720; a Short with only 480/360 → 480 for both; nothing fits → `format_unavailable`
  - MP3: picks the lowest convert source; ffmpeg arguments include `libmp3lame` and `192k`; direct-only fallback
  - polling: processing → finished; progress mapping; deadline → `download_failed`; unknown status;
    finished without a `downloadUrl`; a bad `taskId`
  - media download: host allowlist rejection (http, a foreign host, a look-alike suffix `evilfileproxy.pro`);
    a truncated body followed by a successful retry; 3 failures → `download_failed`; non-200 status
  - errors: 403, 401, 429, 500, timeout, 404 `not_found` → `unavailable` (client error)
  - cancellation while polling and while downloading → `Cancelled`, part and output deleted
  - progress always increases and ends at 1.0
  - probe mapping, `unknown_duration`, cache hit (the transport is called once)
  - `ffmpeg_missing`
- `tests/unit/test_downloader.py`, for `FallbackDownloader`:
  - falls back on `bot_check` and `download_failed`
  - no fallback on client errors, `Cancelled` or `ffmpeg_missing`
  - error precedence when both engines fail
  - progress clamp
  - probe fallback
- `test_config.py`: empty `RAPIDAPI_KEY` → None; parsing `RAPIDAPI_MEDIA_HOSTS`; defaults.
- `test_app.py`: the engine is wrapped only when the key is set; `/healthz` `rapidapi_fallback` field.
- `test_pytubefix_downloader.py`: still passes after the ffmpeg helpers move.
- One `@pytest.mark.integration` test (already excluded by default), skipped without the `RAPIDAPI_KEY` env var:
  a real links call plus a 720p download and an MP3 download.

## Manual acceptance on Railway
1. Set `RAPIDAPI_KEY`. Force pytubefix to fail, for example with a temporary bad `PYTUBEFIX_PROXY`.
2. Run one job each for `mp4_720`, `mp4_1080` and `mp3`.
3. Confirm:
   - the job reaches `done`
   - ffprobe shows the right height and an audio stream
   - the logs contain a `download.fallback` line
   - the `X-RateLimit-Requests-Remaining` header went down by the expected amount
4. Also check whether the direct 360p googlevideo link works from Railway. It decides whether a
   direct-first MP3 path is worth adding later.

## Open questions / possible changes
- MP3 source: a 480p convert (this plan) or direct 360p first (fewer requests, but it will probably return 403 from Railway).
- Polling interval and its quota cost, compared with how quickly downloads finish.
- Whether `api.fileproxy.pro` is acceptable as a host for media.
- Whether a private video should map to `private` (it can't be told apart from a deleted one; currently `unavailable`).
