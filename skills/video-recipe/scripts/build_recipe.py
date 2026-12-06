#!/usr/bin/env python3
"""Собирает черновик видеорецепта: метаданные, субтитры, видео, кадры, recipe.md.

Ничего не загружает и ничего не удаляет. Работает только в /projects/_staging/recipes.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path

YTDLP = "/projects/.tools/bin/yt-dlp"
FFMPEG = "/projects/.tools/bin/ffmpeg"
FFPROBE = "/projects/.tools/bin/ffprobe"
TOOLS = "/projects/.tools/bin"
WORK_ROOT = Path("/projects/_staging/recipes")

SUBTITLE_RETRIES = 4
SUBTITLE_PAUSE_S = 20
# Точные коды, без шаблонов: "ru.*" тянет десятки переводов и YouTube отвечает 429.
SUB_LANGS = "ru,en"


def run(cmd: list[str], *, timeout: int = 600, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if check and result.returncode != 0:
        raise RuntimeError(f"{cmd[0]} failed ({result.returncode}): {result.stderr.strip()[:800]}")
    return result


def slugify(text: str, limit: int = 48) -> str:
    text = text.lower()
    text = re.sub(r"[^\w\s-]", "", text, flags=re.UNICODE)
    text = re.sub(r"[\s_]+", "-", text, flags=re.UNICODE)
    text = re.sub(r"-{2,}", "-", text).strip("-")
    return (text[:limit].rstrip("-") or "video")


def metadata(url: str) -> dict:
    out = run([YTDLP, "--no-warnings", "--no-playlist", "-J", url], timeout=300).stdout
    info = json.loads(out)
    return {
        "id": info.get("id") or "unknown",
        "title": info.get("title") or "",
        "uploader": info.get("uploader") or info.get("channel") or "",
        "duration": info.get("duration") or 0,
        "upload_date": info.get("upload_date") or "",
        "webpage_url": info.get("webpage_url") or url,
        "description": (info.get("description") or "").strip(),
    }


def fetch_subtitles(url: str, workdir: Path, video_id: str) -> Path | None:
    """Субтитры — лучший возможный источник. YouTube отвечает 429, поэтому повторы."""
    subs_dir = workdir / "subs"
    subs_dir.mkdir(exist_ok=True)
    pattern = str(subs_dir / f"{video_id}.%(ext)s")
    cmd = [
        YTDLP, "--no-warnings", "--no-playlist", "--skip-download",
        "--write-auto-subs", "--write-subs",
        "--sub-langs", SUB_LANGS, "--sub-format", "vtt",
        "-o", pattern, url,
    ]
    for attempt in range(1, SUBTITLE_RETRIES + 1):
        run(cmd, timeout=300, check=False)
        found = sorted(subs_dir.glob(f"{video_id}.*"), key=lambda p: (not p.name.startswith(f"{video_id}.ru"), len(p.name)))
        if found:
            return found[0]
        if attempt < SUBTITLE_RETRIES:
            time.sleep(SUBTITLE_PAUSE_S)
    return None


def vtt_to_lines(path: Path) -> list[tuple[str, str]]:
    """Возвращает [(MM:SS, текст)] без повторов, характерных для автосубтитров."""
    stamp = re.compile(r"^(\d{2}):(\d{2}):(\d{2})[.,](\d{3})\s*-->")
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    current = ""
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        match = stamp.match(line)
        if match:
            h, m, s = int(match.group(1)), int(match.group(2)), int(match.group(3))
            current = f"{h * 60 + m:02d}:{s:02d}"
            continue
        if not line or line.startswith(("WEBVTT", "Kind:", "Language:", "NOTE", "STYLE")):
            continue
        if line.isdigit():
            continue
        text = re.sub(r"<[^>]+>", "", line).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        mark = current or "00:00"
        if out and out[-1][0] == mark:
            out[-1] = (mark, f"{out[-1][1]} {text}")
        else:
            out.append((mark, text))
    return out


def download_video(url: str, workdir: Path, max_height: int) -> Path:
    target = workdir / "video.mp4"
    fmt = f"bv*[height<={max_height}]+ba/b[height<={max_height}]/b"
    run([
        YTDLP, "--no-warnings", "--no-playlist",
        "-f", fmt, "--merge-output-format", "mp4",
        "--ffmpeg-location", TOOLS,
        "-o", str(target), url,
    ], timeout=3600)
    if not target.exists():
        raise RuntimeError("video file was not produced")
    return target


def probe_duration(path: Path) -> float:
    out = run([FFPROBE, "-v", "error", "-show_entries", "format=duration",
               "-of", "default=nw=1:nk=1", str(path)]).stdout.strip()
    return float(out or 0)


def extract_frames(video: Path, workdir: Path, count: int) -> list[Path]:
    duration = probe_duration(video) or 1.0
    frames_dir = workdir / "frames"
    frames_dir.mkdir(exist_ok=True)
    frames: list[Path] = []
    for index in range(count):
        offset = duration * (index + 1) / (count + 1)
        frame = frames_dir / f"frame-{index + 1:02d}.jpg"
        result = run([
            FFMPEG, "-v", "error", "-ss", f"{offset:.2f}", "-i", str(video),
            "-frames:v", "1", "-vf", "scale=960:-2", "-q:v", "4", "-y", str(frame),
        ], timeout=300, check=False)
        if result.returncode == 0 and frame.exists():
            frames.append(frame)
    return frames


def human_duration(seconds: float) -> str:
    total = int(seconds or 0)
    return f"{total // 60}:{total % 60:02d}"


def write_recipe(workdir: Path, meta: dict, description: str, frames: list[Path], transcript: list[tuple[str, str]]) -> Path:
    recipe = workdir / "recipe.md"
    uploaded_date = ""
    if meta["upload_date"]:
        try:
            uploaded_date = datetime.strptime(meta["upload_date"], "%Y%m%d").date().isoformat()
        except ValueError:
            uploaded_date = meta["upload_date"]

    lines = [
        "---",
        f'title: "{meta["title"].replace(chr(34), chr(39))}"',
        f'source: {meta["webpage_url"]}',
        f'video_id: {meta["id"]}',
        f'channel: "{meta["uploader"].replace(chr(34), chr(39))}"',
        f"duration: {human_duration(meta['duration'])}",
        f"uploaded: {uploaded_date}",
        f"collected: {date.today().isoformat()}",
        f'note: "{description.replace(chr(34), chr(39))}"',
        "---",
        "",
        f"# {meta['title']}",
        "",
        f"Источник: {meta['webpage_url']}",
        "",
        "## Ингредиенты",
        "",
        "<!-- заполняется по транскрипту; если данных нет — написать «в видео не названо» -->",
        "",
        "## Шаги",
        "",
        "<!-- заполняется по транскрипту, с отметками времени -->",
        "",
        "## Заметки",
        "",
        description or "—",
        "",
        "## Транскрипт",
        "",
    ]
    if transcript:
        lines.extend(f"- `{stamp}` {text}" for stamp, text in transcript)
    else:
        lines.append("Субтитры недоступны. Рецепт собран по кадрам и описанию.")
    lines.extend(["", "## Кадры", ""])
    if frames:
        lines.extend(f"![](frames/{frame.name})" for frame in frames)
    else:
        lines.append("—")
    if meta["description"]:
        lines.extend(["", "## Описание под видео", "", meta["description"][:4000]])
    recipe.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return recipe


def main() -> int:
    parser = argparse.ArgumentParser(description="Собрать черновик видеорецепта")
    parser.add_argument("--url", required=True)
    parser.add_argument("--description", default="", help="краткое описание от пользователя")
    parser.add_argument("--max-height", type=int, default=720)
    parser.add_argument("--frames", type=int, default=6)
    parser.add_argument("--out", help="каталог результата (по умолчанию WORK_ROOT/<date>-<slug>-<id>)")
    args = parser.parse_args()

    WORK_ROOT.mkdir(parents=True, exist_ok=True)
    meta = metadata(args.url)
    folder = Path(args.out) if args.out else WORK_ROOT / f"{date.today().isoformat()}-{slugify(meta['title'])}-{meta['id']}"
    if folder.exists():
        suffix = 2
        while Path(f"{folder}-{suffix}").exists():
            suffix += 1
        folder = Path(f"{folder}-{suffix}")
    folder.mkdir(parents=True)

    subtitle = fetch_subtitles(args.url, folder, meta["id"])
    transcript = vtt_to_lines(subtitle) if subtitle else []
    if transcript:
        (folder / "transcript.txt").write_text(
            "\n".join(f"[{stamp}] {text}" for stamp, text in transcript) + "\n", encoding="utf-8")

    video = download_video(args.url, folder, args.max_height)
    frames = extract_frames(video, folder, max(1, args.frames))
    recipe = write_recipe(folder, meta, args.description, frames, transcript)

    summary = {
        "folder": str(folder),
        "video_id": meta["id"],
        "title": meta["title"],
        "duration": human_duration(meta["duration"]),
        "subtitle": str(subtitle) if subtitle else None,
        "transcript_lines": len(transcript),
        "video_bytes": video.stat().st_size,
        "frames": len(frames),
        "recipe": str(recipe),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if not transcript:
        print("ПРЕДУПРЕЖДЕНИЕ: субтитров нет — рецепт можно собрать только по кадрам и описанию.",
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
