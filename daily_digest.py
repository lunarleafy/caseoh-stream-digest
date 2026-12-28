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
import json
import mimetypes
import os
import subprocess
import urllib.error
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


def fmt_hms(seconds: float) -> str:
    s = max(0, int(round(seconds)))
    return f"{s // 3600:02d}:{(s % 3600) // 60:02d}:{s % 60:02d}"


def load_history() -> list[dict]:
    if not HISTORY_PATH.exists():
        return []
    return json.loads(HISTORY_PATH.read_text(encoding="utf-8"))


def save_history(history: list[dict]) -> None:
    HISTORY_PATH.write_text(json.dumps(history, indent=2) + "\n", encoding="utf-8")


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
    )
    return json.loads(raw)


def download_storyboards(vid: str, meta: dict) -> list[Path]:
    sb0_formats = [f for f in meta.get("formats", []) if f.get("format_id") == "sb0"]
    fragments = sb0_formats[0].get("fragments", []) if sb0_formats else []
    vod_cache = CACHE_DIR / vid
    vod_cache.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for i, frag in enumerate(fragments):
        dest = vod_cache / f"sb0_{i}.jpg"
        if not dest.exists():
            urllib.request.urlretrieve(frag["url"], dest)
        paths.append(dest)
    return paths


def get_muted_ranges(vid: str) -> list[list[float]]:
    m3u8_url = subprocess.check_output(
        [
            "yt-dlp",
            "-g",
            "-f",
            "Audio_Only",
            "--no-warnings",
            f"https://www.twitch.tv/videos/{vid}",
        ],
        text=True,
    ).strip()
    m3u8_text = urllib.request.urlopen(m3u8_url, timeout=30).read().decode(
        "utf-8", errors="replace"
    )
    t = 0.0
    cur_dur = 0.0
    muted_ranges: list[list[float]] = []
    m_start: float | None = None
    for line in m3u8_text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF:"):
            cur_dur = float(line.split(":")[1].split(",")[0])
        elif line and not line.startswith("#"):
            if "muted" in line.lower():
                if m_start is None:
                    m_start = t
            elif m_start is not None:
                muted_ranges.append([round(m_start, 1), round(t, 1)])
                m_start = None
            t += cur_dur
    if m_start is not None:
        muted_ranges.append([round(m_start, 1), round(t, 1)])
    return muted_ranges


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
    tile_dur = (duration / len(sb_paths)) / 50.0
    prompt = (
        f"You are analyzing Twitch VOD {vid} (started {start_local} America/Chicago, "
        f"duration {fmt_hms(duration)} / {int(duration)}s). "
        f"Attached are {len(sb_paths)} storyboard sprite sheets (sb0_0..sb0_{len(sb_paths)-1}), "
        f"each a 5-column x 10-row grid (50 tiles read left-to-right, top-to-bottom), "
        f"at roughly {tile_dur:.1f} seconds per tile.\n"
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
    for p in sb_paths:
        parts.append(
            {
                "inline_data": {
                    "mime_type": "image/jpeg",
                    "data": base64.b64encode(p.read_bytes()).decode("ascii"),
                }
            }
        )
    body = json.dumps({"contents": [{"parts": parts}]}).encode("utf-8")
    models_to_try = list(dict.fromkeys([model, "gemini-flash-latest", "gemini-3.8-flash"]))
    payload = None
    last_err: Exception | None = None
    for candidate_model in models_to_try:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/{candidate_model}:generateContent"
            f"?key={api_key}"
        )
        req = urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/json"}, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as exc:
            last_err = exc
            if exc.code == 404:
                continue
            raise
    if payload is None:
        raise last_err or RuntimeError("No Gemini model succeeded")
    candidates = payload.get("candidates", [])
    if not candidates:
        return None
    text_parts = candidates[0].get("content", {}).get("parts", [])
    return "\n".join(tp.get("text", "") for tp in text_parts if tp.get("text")).strip()


def post_discord_webhook(
    webhook_url: str, content: str, attachment: Path | None = None
) -> None:
    chunks = [content[i : i + 1900] for i in range(0, len(content), 1900)] or [""]
    for idx, chunk in enumerate(chunks):
        if idx == 0 and attachment and attachment.exists():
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
                    "User-Agent": "CaseOhDigestBot/1.0",
                },
                method="POST",
            )
        else:
            req = urllib.request.Request(
                webhook_url,
                data=json.dumps({"content": chunk}).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": "CaseOhDigestBot/1.0",
                },
                method="POST",
            )
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()


def format_basic_summary(
    vid: str,
    start_local: str,
    duration: float,
    chapters: list[dict],
    muted_ranges: list[list[float]],
) -> str:
    ch_lines = [
        f"- `{fmt_hms(c['start_time'])}–{fmt_hms(c['end_time'])}` {c['title']}"
        for c in (chapters or [])
    ]
    if muted_ranges:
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

    history = load_history()
    seen_ids = {str(entry.get("id")) for entry in history}
    recent_ids = list_recent_vods(limit=10)
    new_ids = [vid for vid in recent_ids if vid not in seen_ids][: args.max_new]

    if not new_ids:
        print("No new CaseOh VODs since last check.")
        return 0

    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    gemini_model = os.environ.get("GEMINI_MODEL", "gemini-flash-latest").strip()

    for vid in reversed(new_ids):
        print(f"Processing VOD {vid}...")
        meta = fetch_vod_metadata(vid)
        ts = meta.get("timestamp")
        start_local = (
            datetime.datetime.fromtimestamp(ts, LOCAL_TZ).strftime("%Y-%m-%d %H:%M")
            if ts
            else str(meta.get("upload_date"))
        )
        duration = float(meta.get("duration") or 0)
        chapters = meta.get("chapters") or []
        muted_ranges = get_muted_ranges(vid)
        sb_paths = download_storyboards(vid, meta)

        summary = format_basic_summary(vid, start_local, duration, chapters, muted_ranges)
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
            except (urllib.error.URLError, TimeoutError, KeyError, ValueError) as exc:
                ai_notes = f"_(Gemini visual analysis failed: {exc})_"

        message = summary + (f"\n\n**Visual segment breakdown:**\n{ai_notes}" if ai_notes else "")
        print(message)

        if not args.dry_run and webhook_url:
            attachment = sb_paths[0] if sb_paths else None
            post_discord_webhook(webhook_url, message, attachment=attachment)
            print(f"Posted VOD {vid} to Discord webhook.")

        history.insert(
            0,
            {
                "id": vid,
                "url": f"https://www.twitch.tv/videos/{vid}",
                "stream_start_cst": start_local,
                "upload_date_utc": meta.get("upload_date"),
                "duration_sec": int(duration),
                "muted_ranges_sec": muted_ranges,
                "chapters": chapters,
            },
        )

    if not args.dry_run:
        save_history(history)
        print(f"Updated {HISTORY_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
