"""Daily CaseOh Twitch VOD segment digest for GitHub Actions & local runs.

Checks CaseOh's latest Twitch VODs against digest_history.json, downloads sb0
storyboard sheets, parses the Audio_Only HLS playlist for copyright-muted
(-muted.ts) intervals, optionally analyzes storyboards with the Gemini API,
and posts the digest (+ sb0_0.jpg preview) to a Discord webhook.
"""

from __future__ import annotations

import argparse
import base64
import datetime
import http.client
import json
import mimetypes
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

CHANNEL_VODS_URL = "https://www.twitch.tv/caseoh_/videos?filter=archives&sort=time"
try:
    LOCAL_TZ: datetime.tzinfo = ZoneInfo("America/Chicago")
except ZoneInfoNotFoundError:
    LOCAL_TZ = datetime.timezone(datetime.timedelta(hours=-6))

ROOT = Path(__file__).resolve().parent
HISTORY_PATH = ROOT / "digest_history.json"
CACHE_DIR = ROOT / "cache"
DISCORD_MAX_CHARS = 1900
DISCORD_MAX_UPLOAD_BYTES = 8 * 1024 * 1024
GEMINI_MAX_RAW_IMAGE_BYTES = 12 * 1024 * 1024
DISCORD_USER_AGENT = "CaseOhDigestBot/1.0"
DEFAULT_GEMINI_MODELS = [
    "gemini-flash-latest",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
]


def fmt_hms(seconds: float) -> str:
    s = max(0, int(round(seconds)))
    return f"{s // 3600:02d}:{(s % 3600) // 60:02d}:{s % 60:02d}"


def redact(text: str, *secrets: str) -> str:
    out = text
    for secret in secrets:
        if secret:
            out = out.replace(secret, "[REDACTED]")
    return out


def load_history() -> list[dict]:
    if not HISTORY_PATH.exists():
        return []
    raw = HISTORY_PATH.read_text(encoding="utf-8").strip()
    if not raw:
        return []
    data = json.loads(raw)
    if not isinstance(data, list):
        raise ValueError("digest_history.json must contain a JSON array")
    return data


def save_history(history: list[dict]) -> None:
    tmp_path = HISTORY_PATH.with_name(f".{HISTORY_PATH.name}.{uuid.uuid4().hex}.tmp")
    tmp_path.write_text(json.dumps(history, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, HISTORY_PATH)


def list_recent_vods(limit: int = 10) -> list[str]:
    out = subprocess.check_output(
        [
            "yt-dlp",
            "--flat-playlist",
            "--playlist-end",
            str(limit),
            "--print",
            "%(id)s",
            "--no-warnings",
            CHANNEL_VODS_URL,
        ],
        text=True,
        timeout=60,
    )
    ids = []
    for line in out.splitlines():
        vid = line.strip().lstrip("v")
        if vid.isdigit():
            ids.append(vid)
    return ids


def fetch_vod_metadata(vid: str) -> dict:
    raw = subprocess.check_output(
        ["yt-dlp", "-J", "--no-warnings", f"https://www.twitch.tv/videos/{vid}"],
        text=True,
        timeout=120,
    )
    return json.loads(raw)


def _download_atomic(url: str, dest: Path, timeout: int = 30) -> None:
    tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex}.tmp")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": DISCORD_USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
        tmp.write_bytes(data)
        os.replace(tmp, dest)
    except Exception:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise


def download_storyboards(vid: str, meta: dict) -> list[Path]:
    sb0_formats = [f for f in meta.get("formats", []) if f.get("format_id") == "sb0"]
    fragments = sb0_formats[0].get("fragments", []) if sb0_formats else []
    vod_cache = CACHE_DIR / vid
    vod_cache.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for i, frag in enumerate(fragments):
        frag_url = frag.get("url")
        if not frag_url:
            continue
        dest = vod_cache / f"sb0_{i}.jpg"
        if not dest.exists() or dest.stat().st_size == 0:
            _download_atomic(frag_url, dest)
        paths.append(dest)
    return paths


def get_muted_ranges(vid: str) -> tuple[list[list[float]], bool]:
    """Return (muted_ranges_sec, ok). ok=False if playlist could not be parsed reliably."""
    out = subprocess.check_output(
        [
            "yt-dlp",
            "-g",
            "-f",
            "Audio_Only",
            "--no-warnings",
            f"https://www.twitch.tv/videos/{vid}",
        ],
        text=True,
        timeout=60,
    )
    m3u8_url = next((ln.strip() for ln in out.splitlines() if ln.strip()), "")
    if not m3u8_url:
        return [], False

    req = urllib.request.Request(m3u8_url, headers={"User-Agent": DISCORD_USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as resp:
        m3u8_text = resp.read().decode("utf-8", errors="replace")

    if "#EXT-X-STREAM-INF" in m3u8_text:
        print(f"Warning: VOD {vid} returned a master playlist; skipping mute parsing.")
        return [], False

    t = 0.0
    cur_dur = 0.0
    muted_ranges: list[list[float]] = []
    m_start: float | None = None
    for line in m3u8_text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF:"):
            raw_dur = line.split(":", 1)[1].split(",", 1)[0].strip()
            try:
                cur_dur = float(raw_dur)
            except ValueError:
                cur_dur = 0.0
        elif line and not line.startswith("#"):
            filename = urllib.parse.urlparse(line).path.rsplit("/", 1)[-1].lower()
            if "muted" in filename:
                if m_start is None:
                    m_start = t
            elif m_start is not None:
                muted_ranges.append([round(m_start, 1), round(t, 1)])
                m_start = None
            t += cur_dur
            cur_dur = 0.0
    if m_start is not None:
        muted_ranges.append([round(m_start, 1), round(t, 1)])
    return muted_ranges, True


def _select_sb_paths(sb_paths: list[Path], max_bytes: int) -> list[Path]:
    selected: list[Path] = []
    total = 0
    for p in sb_paths:
        sz = p.stat().st_size
        if selected and total + sz > max_bytes:
            continue
        selected.append(p)
        total += sz
    return selected


def _parse_retry_after(headers, fallback: float) -> float:
    if headers is None:
        return fallback
    val = headers.get("Retry-After")
    if not val:
        return fallback
    try:
        return min(15.0, max(1.0, float(val.strip())))
    except ValueError:
        return fallback


def analyze_with_gemini(
    vid: str,
    start_local: str,
    duration: float,
    chapters: list[dict],
    muted_ranges: list[list[float]],
    sb_paths: list[Path],
    api_key: str,
    model: str,
) -> str | None:
    if not sb_paths:
        return None
    selected_paths = _select_sb_paths(sb_paths, GEMINI_MAX_RAW_IMAGE_BYTES)
    tile_info = (
        f"at roughly {(duration / len(sb_paths)) / 50.0:.1f} seconds per tile."
        if duration > 0
        else "covering the full stream duration."
    )
    prompt = (
        f"You are analyzing Twitch VOD {vid} (started {start_local} America/Chicago, "
        f"duration {fmt_hms(duration)} / {int(duration)}s). "
        f"Attached are {len(selected_paths)} of {len(sb_paths)} storyboard sprite sheets "
        f"(each a 5-column x 10-row grid, 50 tiles read left-to-right, top-to-bottom), "
        f"{tile_info}\n"
        f"Twitch chapters: {json.dumps(chapters)}\n"
        f"Copyright-muted audio ranges (seconds): {json.dumps(muted_ranges)}\n\n"
        "Identify every notable stream segment—especially web/browser games hidden under "
        "Just Chatting or Games + Demos (such as Krillion, Wordle, Connections, "
        "GuessTheGame, etc.) plus main games. For each segment:\n"
        "- Give the game/activity name\n"
        "- Approximate start–end timestamp (HH:MM:SS)\n"
        "- Buffered download window (±45s, clamped to 00:00:00..duration)\n"
        "- Whether it overlaps a copyright-muted range\n"
        "- A ready-to-run `yt-dlp --download-sections \"*START-END\" -f \"bv*+ba/b\" "
        f"--merge-output-format mp4 \"https://www.twitch.tv/videos/{vid}\"` command "
        "for clean (non-muted) web-game segments.\n"
        "Keep it concise and formatted cleanly for Discord."
    )
    parts: list[dict] = [{"text": prompt}]
    for p in selected_paths:
        parts.append(
            {
                "inline_data": {
                    "mime_type": "image/jpeg",
                    "data": base64.b64encode(p.read_bytes()).decode("ascii"),
                }
            }
        )
    body = json.dumps({"contents": [{"parts": parts}]}).encode("utf-8")

    models_to_try = [
        m for m in dict.fromkeys([model.strip(), *DEFAULT_GEMINI_MODELS]) if m
    ]
    payload = None
    last_err: str | None = None
    for candidate_model in models_to_try:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{urllib.parse.quote(candidate_model, safe='')}:generateContent"
        )
        for attempt in range(2):
            req = urllib.request.Request(
                url,
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "x-goog-api-key": api_key,
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=90) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                print(f"Gemini analysis succeeded with model: {candidate_model}")
                break
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    detail = exc.read().decode("utf-8", errors="replace").strip()[:200]
                except Exception:
                    pass
                last_err = redact(
                    f"{candidate_model}: HTTP {exc.code} {exc.reason}"
                    + (f" ({detail})" if detail else ""),
                    api_key,
                )
                print(f"Gemini attempt failed -> {last_err}")
                if exc.code in (400, 404, 413):
                    break
                if exc.code in (429, 500, 502, 503, 504):
                    if attempt < 1:
                        wait_s = _parse_retry_after(exc.headers, 2.0 * (attempt + 1))
                        time.sleep(wait_s)
                        continue
                    break
                raise
            except (
                urllib.error.URLError,
                TimeoutError,
                OSError,
                json.JSONDecodeError,
                http.client.HTTPException,
            ) as exc:
                last_err = redact(
                    f"{candidate_model}: {type(exc).__name__}: {exc}", api_key
                )
                print(f"Gemini attempt failed -> {last_err}")
                if attempt < 1:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                break
        if payload is not None:
            break

    if payload is None:
        raise RuntimeError(last_err or "No Gemini model succeeded")

    candidates = payload.get("candidates", [])
    if not candidates:
        feedback = payload.get("promptFeedback")
        print(f"Gemini returned no candidates; promptFeedback={feedback}")
        return None
    cand = candidates[0]
    text_parts = cand.get("content", {}).get("parts", [])
    text = "\n".join(tp.get("text", "") for tp in text_parts if tp.get("text")).strip()
    if not text:
        print(f"Gemini returned empty text; finishReason={cand.get('finishReason')}")
        return None
    return text


def _chunk_message(content: str, limit: int = DISCORD_MAX_CHARS) -> list[str]:
    if len(content) <= limit:
        return [content] if content else [""]
    chunks: list[str] = []
    cur = ""
    for line in content.splitlines(keepends=True):
        if len(cur) + len(line) <= limit:
            cur += line
            continue
        if cur:
            chunks.append(cur.rstrip("\n"))
            cur = ""
        while len(line) > limit:
            chunks.append(line[:limit])
            line = line[limit:]
        cur = line
    if cur:
        chunks.append(cur.rstrip("\n"))
    return chunks or [""]


def _send_discord_request(req: urllib.request.Request, webhook_url: str) -> None:
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                resp.read()
            return
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < 2:
                wait_s = 2.0
                try:
                    data = json.loads(exc.read().decode("utf-8", errors="replace"))
                    wait_s = min(15.0, max(1.0, float(data.get("retry_after", 2.0))))
                except Exception:
                    wait_s = _parse_retry_after(exc.headers, 2.0)
                time.sleep(wait_s)
                continue
            if exc.code in (500, 502, 503, 504) and attempt < 2:
                time.sleep(2.0 * (attempt + 1))
                continue
            raise RuntimeError(
                redact(f"Discord HTTP {exc.code} {exc.reason}", webhook_url)
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
            if attempt < 2:
                time.sleep(2.0 * (attempt + 1))
                continue
            raise RuntimeError(
                redact(f"Discord error: {type(exc).__name__}: {exc}", webhook_url)
            ) from None


def post_discord_webhook(
    webhook_url: str, content: str, attachment: Path | None = None
) -> None:
    use_attachment = (
        attachment is not None
        and attachment.exists()
        and 0 < attachment.stat().st_size <= DISCORD_MAX_UPLOAD_BYTES
    )
    chunks = _chunk_message(content, DISCORD_MAX_CHARS)
    for idx, chunk in enumerate(chunks):
        if idx == 0 and use_attachment and attachment is not None:
            boundary = f"----AntigravityBoundary{uuid.uuid4().hex}"
            mime = mimetypes.guess_type(attachment.name)[0] or "image/jpeg"
            body = bytearray()
            body.extend(f"--{boundary}\r\n".encode("utf-8"))
            body.extend(
                b'Content-Disposition: form-data; name="payload_json"\r\n'
                b"Content-Type: application/json\r\n\r\n"
            )
            body.extend(json.dumps({"content": chunk}).encode("utf-8"))
            body.extend(f"\r\n--{boundary}\r\n".encode("utf-8"))
            body.extend(
                f'Content-Disposition: form-data; name="files[0]"; filename="{attachment.name}"\r\n'
                f"Content-Type: {mime}\r\n\r\n".encode("utf-8")
            )
            body.extend(attachment.read_bytes())
            body.extend(f"\r\n--{boundary}--\r\n".encode("utf-8"))
            req = urllib.request.Request(
                webhook_url,
                data=bytes(body),
                headers={
                    "Content-Type": f"multipart/form-data; boundary={boundary}",
                    "User-Agent": DISCORD_USER_AGENT,
                },
                method="POST",
            )
        else:
            req = urllib.request.Request(
                webhook_url,
                data=json.dumps({"content": chunk}).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": DISCORD_USER_AGENT,
                },
                method="POST",
            )
        _send_discord_request(req, webhook_url)


def format_basic_summary(
    vid: str,
    start_local: str,
    duration: float,
    chapters: list[dict],
    muted_ranges: list[list[float]],
    mute_ok: bool,
) -> str:
    ch_lines = []
    for c in chapters or []:
        if not isinstance(c, dict):
            continue
        s = c.get("start_time")
        e = c.get("end_time")
        title = c.get("title") or "Unknown"
        if isinstance(s, (int, float)) and isinstance(e, (int, float)):
            ch_lines.append(f"- `{fmt_hms(s)}–{fmt_hms(e)}` {title}")
        else:
            ch_lines.append(f"- {title}")
    if not mute_ok:
        mute_str = "Unavailable (playlist check failed)"
    elif muted_ranges:
        mute_str = ", ".join(f"`{fmt_hms(a)}–{fmt_hms(b)}`" for a, b in muted_ranges)
    else:
        mute_str = "None (0s muted)"
    return (
        f"**CaseOh VOD `{vid}`** — {start_local} CT (`{fmt_hms(duration)}`)\n"
        f"https://www.twitch.tv/videos/{vid}\n"
        f"**Muted audio:** {mute_str}\n"
        f"**Twitch chapters:**\n" + ("\n".join(ch_lines) if ch_lines else "- None")
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Analyze new CaseOh Twitch VODs.")
    parser.add_argument(
        "--max-new",
        type=int,
        default=2,
        help="Maximum number of new VODs to analyze per run (default: 2).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print summary without updating digest_history.json or posting to Discord.",
    )
    args = parser.parse_args()

    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not args.dry_run and not webhook_url:
        print("Error: DISCORD_WEBHOOK_URL is not set.")
        return 1

    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    gemini_model = os.environ.get("GEMINI_MODEL", "gemini-flash-latest").strip()

    history = load_history()
    seen_ids = {str(entry.get("id")) for entry in history}
    recent_ids = list_recent_vods(limit=10)
    # Reverse unseen VODs first so backlogs drain oldest-first.
    unseen_oldest_first = [vid for vid in reversed(recent_ids) if vid not in seen_ids]
    new_ids = unseen_oldest_first[: args.max_new]

    if not new_ids:
        print("No new CaseOh VODs since last check.")
        return 0

    failures = 0
    for vid in new_ids:
        print(f"Processing VOD {vid}...")
        try:
            meta = fetch_vod_metadata(vid)
            if meta.get("is_live") or meta.get("live_status") in ("is_live", "is_upcoming"):
                print(f"Skipping VOD {vid}: stream is still live/upcoming.")
                continue

            ts = meta.get("timestamp")
            start_local = (
                datetime.datetime.fromtimestamp(ts, LOCAL_TZ).strftime("%Y-%m-%d %H:%M")
                if isinstance(ts, (int, float))
                else str(meta.get("upload_date") or "unknown")
            )
            duration = float(meta.get("duration") or 0)
            chapters = meta.get("chapters") or []
            muted_ranges, mute_ok = get_muted_ranges(vid)
            sb_paths = download_storyboards(vid, meta)

            summary = format_basic_summary(
                vid, start_local, duration, chapters, muted_ranges, mute_ok
            )
            ai_notes: str | None = None
            if gemini_key:
                try:
                    ai_notes = analyze_with_gemini(
                        vid,
                        start_local,
                        duration,
                        chapters,
                        muted_ranges,
                        sb_paths,
                        gemini_key,
                        gemini_model,
                    )
                except (
                    urllib.error.URLError,
                    TimeoutError,
                    OSError,
                    KeyError,
                    ValueError,
                    RuntimeError,
                    json.JSONDecodeError,
                    http.client.HTTPException,
                ) as exc:
                    ai_notes = f"_(Gemini visual analysis failed: {redact(str(exc), gemini_key)})_"

            message = summary + (
                f"\n\n**Visual segment breakdown:**\n{ai_notes}" if ai_notes else ""
            )
            print(message)

            if not args.dry_run:
                attachment = sb_paths[0] if sb_paths else None
                post_discord_webhook(webhook_url, message, attachment=attachment)
                print(f"Posted VOD {vid} to Discord webhook.")

                history.insert(
                    0,
                    {
                        "id": vid,
                        "url": f"https://www.twitch.tv/videos/{vid}",
                        "stream_start_local": start_local,
                        "upload_date_utc": meta.get("upload_date"),
                        "duration_sec": int(duration),
                        "muted_ranges_sec": muted_ranges,
                        "chapters": chapters,
                    },
                )
                save_history(history)
                print(f"Updated {HISTORY_PATH} for VOD {vid}.")
        except Exception as exc:
            failures += 1
            print(
                f"Error processing VOD {vid}: "
                f"{redact(f'{type(exc).__name__}: {exc}', gemini_key, webhook_url)}"
            )

    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
