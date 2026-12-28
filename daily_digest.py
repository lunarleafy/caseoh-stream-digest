"""Daily CaseOh Twitch VOD segment digest for GitHub Actions & local runs.

Checks CaseOh's latest Twitch VODs against digest_history.json, downloads sb0
storyboard sheets for visual analysis (never uploaded to Discord), parses the
Audio_Only HLS playlist for copyright-muted (-muted.ts) intervals, asks Gemini
for structured segment timestamps (falling back to Twitch chapters), and posts
one clean Discord embed per segment with its own buffered yt-dlp command.
"""

from __future__ import annotations

import argparse
import base64
import datetime
import http.client
import json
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
BUFFER_SEC = 45
MUTED_WARN_SEC = 15.0
DISCORD_MAX_EMBEDS_PER_MSG = 10
DISCORD_USER_AGENT = "CaseOhDigestBot/1.0"
GEMINI_MAX_RAW_IMAGE_BYTES = 12 * 1024 * 1024
DEFAULT_GEMINI_MODELS = [
    "gemini-flash-latest",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
]

# Embed accent colors
COLOR_HEADER = 0x9146FF   # Twitch purple
COLOR_WEBGAME = 0x00B8D9  # Cyan (Krillion, Wordle, etc.)
COLOR_GAME = 0x57F287     # Green (main games / clean)
COLOR_CHAT = 0x5865F2     # Blurple (Just Chatting / reactions)
COLOR_MUTED = 0xED4245    # Red (significant muted audio overlap)


def fmt_hms(seconds: float) -> str:
    s = max(0, int(round(seconds)))
    return f"{s // 3600:02d}:{(s % 3600) // 60:02d}:{s % 60:02d}"


def parse_hms(value: object) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        return None
    parts = value.strip().split(":")
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        return None
    if len(nums) == 3:
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    if len(nums) == 1:
        return nums[0]
    return None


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


def muted_overlap_sec(
    start_s: float, end_s: float, muted_ranges: list[list[float]]
) -> float:
    total = 0.0
    for m_start, m_end in muted_ranges:
        overlap = min(end_s, m_end) - max(start_s, m_start)
        if overlap > 0:
            total += overlap
    return round(total, 1)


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


def analyze_segments_with_gemini(
    vid: str,
    start_local: str,
    duration: float,
    chapters: list[dict],
    sb_paths: list[Path],
    api_key: str,
    model: str,
) -> list[dict] | None:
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
        f"Twitch chapters (for reference): {json.dumps(chapters)}\n\n"
        "Identify every notable stream segment in chronological order—especially "
        "web/browser games hidden under Just Chatting or Games + Demos (such as "
        "Krillion, Wordle, Connections, GuessTheGame, etc.), reaction blocks, and "
        "main games.\n"
        "Return ONLY a JSON array of objects, where each object has:\n"
        '- "name": string (game or activity name)\n'
        '- "category": one of "Web Game", "Main Game", "Just Chatting", "Reaction", "Other"\n'
        '- "start": string timestamp "HH:MM:SS"\n'
        '- "end": string timestamp "HH:MM:SS"\n'
        '- "notes": string (short 1-sentence description or visual clue)\n'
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
    body = json.dumps(
        {
            "contents": [{"parts": parts}],
            "generationConfig": {"responseMimeType": "application/json"},
        }
    ).encode("utf-8")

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
                        time.sleep(_parse_retry_after(exc.headers, 2.0 * (attempt + 1)))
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
        print(f"Gemini returned no candidates; promptFeedback={payload.get('promptFeedback')}")
        return None
    cand = candidates[0]
    text_parts = cand.get("content", {}).get("parts", [])
    text = "\n".join(tp.get("text", "") for tp in text_parts if tp.get("text")).strip()
    if not text:
        print(f"Gemini returned empty text; finishReason={cand.get('finishReason')}")
        return None

    # Strip accidental markdown code fences if a model wraps JSON anyway.
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()

    parsed = json.loads(text)
    if not isinstance(parsed, list):
        raise ValueError("Gemini JSON response was not a list of segments")
    return [seg for seg in parsed if isinstance(seg, dict)]


def chapters_to_segments(chapters: list[dict]) -> list[dict]:
    segs: list[dict] = []
    for c in chapters or []:
        if not isinstance(c, dict):
            continue
        s = c.get("start_time")
        e = c.get("end_time")
        if not (isinstance(s, (int, float)) and isinstance(e, (int, float))):
            continue
        title = str(c.get("title") or "Unknown")
        cat = "Just Chatting" if title.lower() == "just chatting" else "Main Game"
        segs.append(
            {
                "name": title,
                "category": cat,
                "start": fmt_hms(s),
                "end": fmt_hms(e),
                "notes": "From Twitch chapter metadata.",
            }
        )
    return segs


def enrich_segments(
    raw_segments: list[dict],
    vid: str,
    duration: float,
    muted_ranges: list[list[float]],
    mute_ok: bool,
) -> list[dict]:
    vod_url = f"https://www.twitch.tv/videos/{vid}"
    enriched: list[dict] = []
    for seg in raw_segments:
        s = parse_hms(seg.get("start"))
        e = parse_hms(seg.get("end"))
        if s is None or e is None or e <= s:
            continue
        if duration > 0:
            s = max(0.0, min(s, duration))
            e = max(s, min(e, duration))
            buf_s = max(0.0, s - BUFFER_SEC)
            buf_e = min(duration, e + BUFFER_SEC)
        else:
            buf_s = max(0.0, s - BUFFER_SEC)
            buf_e = e + BUFFER_SEC

        start_str = fmt_hms(s)
        end_str = fmt_hms(e)
        buf_start_str = fmt_hms(buf_s)
        buf_end_str = fmt_hms(buf_e)
        m_sec = muted_overlap_sec(buf_s, buf_e, muted_ranges) if mute_ok else 0.0

        yt_cmd = (
            f'yt-dlp --download-sections "*{buf_start_str}-{buf_end_str}" '
            f'-f "bv*+ba/b" --merge-output-format mp4 "{vod_url}"'
        )
        enriched.append(
            {
                "name": str(seg.get("name") or "Untitled Segment")[:200],
                "category": str(seg.get("category") or "Other")[:60],
                "start": start_str,
                "end": end_str,
                "buffered_start": buf_start_str,
                "buffered_end": buf_end_str,
                "duration": fmt_hms(e - s),
                "muted_sec": m_sec,
                "mute_ok": mute_ok,
                "notes": str(seg.get("notes") or "").strip()[:300],
                "yt_dlp": yt_cmd,
            }
        )
    return enriched


def build_embeds(
    vid: str,
    start_local: str,
    duration: float,
    muted_ranges: list[list[float]],
    mute_ok: bool,
    segments: list[dict],
    source_label: str,
    ai_error: str | None = None,
) -> list[dict]:
    vod_url = f"https://www.twitch.tv/videos/{vid}"
    if not mute_ok:
        mute_summary = "Unavailable (playlist check failed)"
    elif muted_ranges:
        mute_summary = ", ".join(f"`{fmt_hms(a)}–{fmt_hms(b)}`" for a, b in muted_ranges)
    else:
        mute_summary = "None (0s muted)"

    header_desc = f"**Started:** {start_local} CT  •  **Length:** `{fmt_hms(duration)}`\n**Muted audio:** {mute_summary}\n**Segments found:** {len(segments)} ({source_label})"
    if ai_error:
        header_desc += f"\n⚠️ _Visual AI unavailable: {ai_error[:200]}_"

    embeds: list[dict] = [
        {
            "title": f"CaseOh VOD {vid}",
            "url": vod_url,
            "color": COLOR_HEADER,
            "description": header_desc,
        }
    ]

    for seg in segments:
        is_muted_heavy = seg["mute_ok"] and seg["muted_sec"] > MUTED_WARN_SEC
        cat_lower = seg["category"].lower()
        if is_muted_heavy:
            color = COLOR_MUTED
        elif "web" in cat_lower:
            color = COLOR_WEBGAME
        elif "chat" in cat_lower or "reaction" in cat_lower:
            color = COLOR_CHAT
        else:
            color = COLOR_GAME

        if not seg["mute_ok"]:
            mute_field = "Unknown"
        elif seg["muted_sec"] > MUTED_WARN_SEC:
            mute_field = f"⚠️ `{seg['muted_sec']:.0f}s` muted"
        elif seg["muted_sec"] > 0:
            mute_field = f"`{seg['muted_sec']:.0f}s` muted"
        else:
            mute_field = "Clean (0s)"

        fields = [
            {"name": "Category", "value": seg["category"], "inline": True},
            {"name": "Window", "value": f"`{seg['start']}–{seg['end']}` ({seg['duration']})", "inline": True},
            {"name": "Audio", "value": mute_field, "inline": True},
            {"name": f"Download (±{BUFFER_SEC}s buffer)", "value": f"```bash\n{seg['yt_dlp']}\n```", "inline": False},
        ]
        embed: dict = {
            "title": seg["name"],
            "color": color,
            "fields": fields,
        }
        if seg["notes"]:
            embed["description"] = seg["notes"]
        embeds.append(embed)

    return embeds


def _send_discord_json(webhook_url: str, payload: dict) -> None:
    data = json.dumps(payload).encode("utf-8")
    for attempt in range(3):
        req = urllib.request.Request(
            webhook_url,
            data=data,
            headers={
                "Content-Type": "application/json",
                "User-Agent": DISCORD_USER_AGENT,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                resp.read()
            return
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < 2:
                wait_s = 2.0
                try:
                    err_data = json.loads(exc.read().decode("utf-8", errors="replace"))
                    wait_s = min(15.0, max(1.0, float(err_data.get("retry_after", 2.0))))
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


def post_discord_embeds(webhook_url: str, embeds: list[dict]) -> None:
    for i in range(0, len(embeds), DISCORD_MAX_EMBEDS_PER_MSG):
        batch = embeds[i : i + DISCORD_MAX_EMBEDS_PER_MSG]
        _send_discord_json(webhook_url, {"embeds": batch})
        if i + DISCORD_MAX_EMBEDS_PER_MSG < len(embeds):
            time.sleep(1.0)


def main() -> int:
    parser = argparse.ArgumentParser(description="Analyze new CaseOh Twitch VODs.")
    parser.add_argument(
        "--max-new",
        type=int,
        default=1,
        help="Maximum number of new VODs to post per run (default: 1, latest first).",
    )
    parser.add_argument(
        "--max-age-hours",
        type=float,
        default=48.0,
        help="Ignore VODs older than this many hours (default: 48; set 0 to disable).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print embeds JSON without updating digest_history.json or posting to Discord.",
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
    # Newest-first so daily runs always pick up the latest stream first.
    candidate_ids = [vid for vid in recent_ids if vid not in seen_ids]

    if not candidate_ids:
        print("No new CaseOh VODs since last check.")
        return 0

    now_ts = time.time()
    processed = 0
    failures = 0

    for vid in candidate_ids:
        if processed >= args.max_new:
            break
        print(f"Checking VOD {vid}...")
        try:
            meta = fetch_vod_metadata(vid)
            if meta.get("is_live") or meta.get("live_status") in ("is_live", "is_upcoming"):
                print(f"Skipping VOD {vid}: stream is still live/upcoming.")
                continue

            ts = meta.get("timestamp")
            if args.max_age_hours > 0 and isinstance(ts, (int, float)):
                age_hours = (now_ts - ts) / 3600.0
                if age_hours > args.max_age_hours:
                    print(f"Skipping VOD {vid}: {age_hours:.1f}h old (> {args.max_age_hours:.0f}h).")
                    # list_recent_vods is newest-first, so remaining VODs are even older.
                    break

            start_local = (
                datetime.datetime.fromtimestamp(ts, LOCAL_TZ).strftime("%Y-%m-%d %H:%M")
                if isinstance(ts, (int, float))
                else str(meta.get("upload_date") or "unknown")
            )
            duration = float(meta.get("duration") or 0)
            chapters = meta.get("chapters") or []
            muted_ranges, mute_ok = get_muted_ranges(vid)
            sb_paths = download_storyboards(vid, meta)

            raw_segments: list[dict] | None = None
            source_label = "Twitch chapters"
            ai_error: str | None = None

            if gemini_key:
                try:
                    raw_segments = analyze_segments_with_gemini(
                        vid, start_local, duration, chapters, sb_paths, gemini_key, gemini_model
                    )
                    if raw_segments:
                        source_label = "Gemini visual analysis"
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
                    ai_error = redact(str(exc), gemini_key)
                    print(f"Gemini failed for VOD {vid}: {ai_error}")

            if not raw_segments:
                raw_segments = chapters_to_segments(chapters)

            segments = enrich_segments(raw_segments, vid, duration, muted_ranges, mute_ok)
            embeds = build_embeds(
                vid, start_local, duration, muted_ranges, mute_ok, segments, source_label, ai_error
            )
            print(json.dumps({"embeds": embeds}, indent=2))

            if not args.dry_run:
                post_discord_embeds(webhook_url, embeds)
                print(f"Posted {len(embeds)} embeds for VOD {vid} to Discord webhook.")

                history.insert(
                    0,
                    {
                        "id": vid,
                        "url": f"https://www.twitch.tv/videos/{vid}",
                        "stream_start_local": start_local,
                        "upload_date_utc": meta.get("upload_date"),
                        "duration_sec": int(duration),
                        "muted_ranges_sec": muted_ranges,
                        "segments": segments,
                    },
                )
                save_history(history)
                print(f"Updated {HISTORY_PATH} for VOD {vid}.")
            processed += 1
        except Exception as exc:
            failures += 1
            print(
                f"Error processing VOD {vid}: "
                f"{redact(f'{type(exc).__name__}: {exc}', gemini_key, webhook_url)}"
            )

    if processed == 0 and failures == 0:
        print("No recent unseen CaseOh VODs within the age window.")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
