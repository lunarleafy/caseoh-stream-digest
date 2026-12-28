"""Batch download verified CaseOh Krillion VOD segments with 45s buffers."""

import argparse
import json
import subprocess
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Batch-download non-muted Krillion stream segments via yt-dlp."
    )
    parser.add_argument(
        "--segments",
        type=Path,
        default=Path(__file__).with_name("segments.json"),
        help="Path to segments JSON metadata.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path(__file__).with_name("downloads"),
        help="Directory for downloaded MP4 clips.",
    )
    parser.add_argument(
        "--format",
        default="bv*+ba/b",
        help="yt-dlp format selector (default: bv*+ba/b).",
    )
    parser.add_argument(
        "--max-muted-sec",
        type=float,
        default=15.0,
        help="Skip segments whose muted audio exceeds this many seconds.",
    )
    parser.add_argument(
        "--exclude-nov30",
        action="store_true",
        help="Exclude VOD 2945860555 (started Nov 30 21:03 CST / Dec 1 UTC).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print yt-dlp commands without downloading.",
    )
    args = parser.parse_args()

    segments = json.loads(args.segments.read_text(encoding="utf-8"))
    args.output_dir.mkdir(parents=True, exist_ok=True)

    failures = 0
    for seg in segments:
        vid = seg["id"]
        if args.exclude_nov30 and vid == "2945860555":
            print(f"[SKIP] {vid}: started Nov 30 21:03 CST (Dec 1 UTC)")
            continue
        if seg.get("muted_seconds_in_window", 0.0) > args.max_muted_sec:
            print(
                f"[SKIP] {vid}: {seg['muted_seconds_in_window']}s muted exceeds {args.max_muted_sec}s"
            )
            continue

        date_tag = seg["stream_start_cst"].split(" ")[0]
        section = f"*{seg['buffered_start']}-{seg['buffered_end']}"
        out_tmpl = str(args.output_dir / f"{date_tag}_{vid}_krillion.%(ext)s")
        cmd = [
            "yt-dlp",
            "--download-sections",
            section,
            "-f",
            args.format,
            "--merge-output-format",
            "mp4",
            "-o",
            out_tmpl,
            seg["url"],
        ]

        print(f"[{date_tag}] {vid} -> {section}")
        if args.dry_run:
            print("  " + " ".join(cmd))
            continue

        rc = subprocess.run(cmd).returncode
        if rc != 0:
            print(f"[ERROR] yt-dlp exited with code {rc} for {vid}")
            failures += 1

    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
