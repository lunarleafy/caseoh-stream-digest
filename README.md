# CaseOh Stream Segment Digest & Krillion Downloader

This folder works both locally (Windows/Linux) and in the cloud via **GitHub Actions** so you can receive daily CaseOh stream digests on your phone, Windows, and Linux without keeping a PC turned on.

## Files
- `daily_digest.py` — Cloud-ready script that finds new CaseOh Twitch VODs, downloads `sb0` storyboards, checks the `Audio_Only` HLS playlist for `-muted.ts` copyright mutes, optionally runs Gemini visual analysis on the storyboards, and posts to Discord.
- `.github/workflows/daily-digest.yml` — Runs `daily_digest.py` every day at **9:00 AM CST (15:00 UTC)** and updates `digest_history.json`.
- `digest_history.json` — Tracks VOD IDs already analyzed so streams aren't reported twice.
- `download_krillion.py` / `download_krillion_dec2026.bat` / `segments.json` — Batch downloader for the verified Dec 1–10, 2026 Krillion segments (±45s buffers).

## Setup (Phone + Windows + Linux)
1. **Create a private GitHub repo** (e.g., `caseoh-stream-digest`) and push the files in this folder to `main`.
2. **Create a Discord Webhook** (in a private Discord server you already have on your phone/PC):
   - Channel Settings → **Integrations** → **Webhooks** → **New Webhook** → **Copy Webhook URL**.
3. **Add GitHub Repository Secrets** (`Settings` → `Secrets and variables` → `Actions` → `New repository secret`):
   - `DISCORD_WEBHOOK_URL` — paste the Discord webhook URL.
   - *(Optional, recommended)* `GEMINI_API_KEY` — paste a Gemini API key from Google AI Studio so the workflow automatically identifies web games (Krillion, Wordle, etc.) from the storyboards instead of just posting the raw `sb0_0.jpg` image + chapters.
4. **Enable & test the workflow:**
   - Open the **Actions** tab in GitHub → **CaseOh Daily Stream Digest** → **Run workflow**.
   - Check your Discord channel—you'll get the digest on your phone, Windows, and Linux automatically every morning.

## Local Dry Run
```bash
python daily_digest.py --dry-run
```
