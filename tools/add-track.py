#!/usr/bin/env python3
"""Zero-build release helper for griefpoint.

Takes an audio file and cover image, encodes web-optimized audio (.ogg Opus,
.m4a AAC, .mp3 fallback) and responsive WebP artwork (270w, 800w, 1200w),
computes the 60-char base-36 `data-peaks` waveform string, and prints a
ready-to-paste `<section class="song">` snippet for index.html.

Requires: ffmpeg, ffprobe, and Pillow (`pip install pillow`).
"""

from __future__ import annotations

import argparse
import html
import math
import pathlib
import re
import struct
import subprocess
import sys

try:
    from PIL import Image
except ImportError:
    Image = None

PEAK_COUNT = 60
BASE36 = "0123456789abcdefghijklmnopqrstuvwxyz"


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug or "track"


def run(cmd: list[str], capture: bool = False) -> bytes:
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"Command failed ({' '.join(cmd)}): {err}")
    return proc.stdout if capture else b""


def probe_duration(audio_path: pathlib.Path) -> float:
    out = run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(audio_path),
        ],
        capture=True,
    )
    return float(out.decode().strip())


def format_time(seconds: float) -> str:
    total = int(seconds)
    return f"{total // 60}:{total % 60:02d}"


def compute_peaks(audio_path: pathlib.Path, bars: int = PEAK_COUNT) -> str:
    # Decode to 8 kHz mono 16-bit signed PCM for fast, accurate envelope extraction.
    pcm = run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(audio_path),
            "-ac",
            "1",
            "-ar",
            "8000",
            "-f",
            "s16le",
            "-",
        ],
        capture=True,
    )
    n_samples = len(pcm) // 2
    if n_samples == 0:
        return "0" * bars
    samples = struct.unpack(f"<{n_samples}h", pcm[: n_samples * 2])
    bucket = max(1, n_samples // bars)
    rms_values: list[float] = []
    for i in range(bars):
        start = i * bucket
        end = n_samples if i == bars - 1 else min(n_samples, start + bucket)
        chunk = samples[start:end]
        if not chunk:
            rms_values.append(0.0)
            continue
        mean_sq = sum(s * s for s in chunk) / len(chunk)
        rms_values.append(math.sqrt(mean_sq))

    peak = max(rms_values) or 1.0
    chars: list[str] = []
    for val in rms_values:
        # Gentle perceptual curve so quiet passages still register cleanly.
        norm = min(1.0, max(0.0, (val / peak) ** 0.85))
        idx = int(round(norm * 35))
        chars.append(BASE36[idx])
    return "".join(chars)


def encode_audio(src: pathlib.Path, out_dir: pathlib.Path, slug: str) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    targets = [
        (
            out_dir / f"{slug}.ogg",
            ["-c:a", "libopus", "-b:a", "128k", "-vbr", "on"],
        ),
        (
            out_dir / f"{slug}.m4a",
            ["-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart"],
        ),
        (
            out_dir / f"{slug}.mp3",
            ["-c:a", "libmp3lame", "-q:a", "2"],
        ),
    ]
    for dest, flags in targets:
        if dest.resolve() == src.resolve():
            continue
        run(["ffmpeg", "-y", "-v", "error", "-i", str(src), *flags, str(dest)])


def encode_images(
    src: pathlib.Path, out_dir: pathlib.Path, slug: str
) -> list[tuple[str, int, int]]:
    if Image is None:
        raise RuntimeError("Pillow is required for WebP generation (`pip install pillow`).")
    out_dir.mkdir(parents=True, exist_ok=True)
    im = Image.open(src)
    if im.mode not in ("RGB", "RGBA"):
        im = im.convert("RGBA" if "transparency" in im.info else "RGB")

    variants = [
        (f"{slug}-small.webp", 270, 82),
        (f"{slug}-800.webp", 800, 80),
        (f"{slug}.webp", 1200, 84),
    ]
    created: list[tuple[str, int, int]] = []
    for name, max_w, quality in variants:
        if im.width > max_w:
            ratio = max_w / im.width
            size = (max_w, max(1, round(im.height * ratio)))
            resized = im.resize(size, Image.Resampling.LANCZOS)
        else:
            resized = im.copy()
        dest = out_dir / name
        resized.save(dest, "WEBP", quality=quality, method=6)
        created.append((name, resized.width, resized.height))
    return created


def main() -> int:
    parser = argparse.ArgumentParser(description="Encode assets and generate track markup.")
    parser.add_argument("--audio", required=True, type=pathlib.Path, help="Source audio file")
    parser.add_argument("--image", required=True, type=pathlib.Path, help="Source cover artwork")
    parser.add_argument("--title", required=True, help="Display title of the song")
    parser.add_argument("--slug", help="Filename slug (defaults to slugified title)")
    parser.add_argument("--alt", help="Accessible image description")
    parser.add_argument("--apple-music", dest="apple_music", help="Optional Apple Music URL")
    parser.add_argument("--liner", help="Optional viewer liner note")
    parser.add_argument("--ink", action="store_true", help="Apply .ink multiply blend on cover")
    parser.add_argument(
        "--peaks-only",
        action="store_true",
        help="Only compute and print the 60-char data-peaks string",
    )
    args = parser.parse_args()

    if not args.audio.is_file():
        sys.exit(f"Audio file not found: {args.audio}")

    peaks = compute_peaks(args.audio)
    if args.peaks_only:
        print(peaks)
        return 0

    if not args.image.is_file():
        sys.exit(f"Image file not found: {args.image}")

    repo_root = pathlib.Path(__file__).resolve().parent.parent
    slug = args.slug or slugify(args.title)
    duration = format_time(probe_duration(args.audio))

    encode_audio(args.audio, repo_root / "audio", slug)
    variants = encode_images(args.image, repo_root / "img", slug)

    small_name, small_w, small_h = variants[0]
    srcset_parts = [f"img/{name} {w}w" for name, w, _ in variants]
    title_esc = html.escape(args.title, quote=True)
    alt_esc = html.escape(args.alt or f"Cover art for {args.title}", quote=True)
    classes = "song ink" if args.ink else "song"
    liner_attr = f' data-note="{html.escape(args.liner, quote=True)}"' if args.liner else ""
    apple_link = (
        f'<a href="{html.escape(args.apple_music, quote=True)}" target="_blank" '
        f'rel="noopener" aria-label="{title_esc} on Apple Music">apple music</a>'
        if args.apple_music
        else ""
    )

    snippet = f"""<section class="{classes}" aria-label="{title_esc}">
<button class="art"{liner_attr}><img src="img/{small_name}" srcset="{', '.join(srcset_parts)}" sizes="72px" width="{small_w}" height="{small_h}" decoding="async" alt="{alt_esc}"><span class="caption">{title_esc}</span></button>
<div><button class="title">{title_esc}</button>{apple_link}</div>
<div class="transport">
<button class="play" aria-label="Play {title_esc}">play</button>
<div class="seek"><canvas width="300" height="80" data-peaks="{peaks}" aria-hidden="true"></canvas><input type="range" min="0" max="1000" value="0" aria-label="Seek {title_esc}"></div>
<span class="time">{duration}</span>
</div>
<div role="status" class="error"></div>
<audio preload="none">
<source src="audio/{slug}.ogg" type="audio/ogg; codecs=opus">
<source src="audio/{slug}.m4a" type="audio/mp4">
<source src="audio/{slug}.mp3" type="audio/mpeg">
</audio>
</section>"""

    print(snippet)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
