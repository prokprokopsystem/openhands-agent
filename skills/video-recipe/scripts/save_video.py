#!/usr/bin/env python3
"""Скачивает оригинальный видеоролик и сохраняет его в Nextcloud вместе
с исходной ссылкой и описанием пользователя.

Рецепт не составляется: ни ингредиентов, ни шагов, ни кадров, ни транскрипта.
Если скачивание не удалось, сохраняется `source.md` с точной причиной ошибки.

Ничего не удаляет и не перезаписывает.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path

YTDLP = "/projects/.tools/bin/yt-dlp"
TOOLS = "/projects/.tools/bin"
WORK_ROOT = Path("/projects/_staging/recipes")
DAV_UPLOAD = Path(__file__).with_name("dav_upload.py")


def run(cmd: list[str], timeout: int = 1800) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def last_error(text: str) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    errors = [line for line in lines if "ERROR" in line or "error" in line]
    return (errors[-1] if errors else (lines[-1] if lines else "нет вывода"))[:500]


def slugify(text: str, limit: int = 30) -> str:
    text = " ".join(word for word in text.split() if not word.startswith("#"))
    text = re.sub(r"[^\w\s-]", "", text.lower(), flags=re.UNICODE)
    text = re.sub(r"[\s_]+", "-", text, flags=re.UNICODE)
    text = re.sub(r"-{2,}", "-", text).strip("-")
    return text[:limit].rstrip("-") or "video"


def fetch_metadata(url: str) -> tuple[dict | None, str]:
    result = run([YTDLP, "--no-warnings", "--no-playlist", "-J", url], timeout=300)
    if result.returncode != 0:
        return None, last_error(result.stderr)
    try:
        info = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        return None, f"не разобран ответ yt-dlp: {exc}"
    return info, ""


def download(url: str, target: Path) -> tuple[bool, str]:
    result = run([
        YTDLP, "--no-warnings", "--no-playlist",
        "-f", "bv*+ba/b", "--merge-output-format", "mp4",
        "--ffmpeg-location", TOOLS, "-o", str(target), url,
    ])
    if result.returncode != 0:
        return False, last_error(result.stderr)
    if not target.exists() or target.stat().st_size == 0:
        return False, "yt-dlp завершился без ошибки, но файл не создан"
    return True, ""


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def human_duration(seconds) -> str:
    if seconds in (None, ""):
        return "—"
    try:
        total = int(float(seconds or 0))
    except (TypeError, ValueError):
        return "—"
    return f"{total // 60}:{total % 60:02d}"


def write_source(folder: Path, args, info: dict | None, status: str, error: str,
                 video: Path | None) -> Path:
    meta = info or {}
    uploaded_date = meta.get("upload_date") or ""
    if uploaded_date:
        try:
            uploaded_date = datetime.strptime(uploaded_date, "%Y%m%d").date().isoformat()
        except ValueError:
            pass

    lines = [
        "---",
        f"status: {status}",
        f'url: "{args.url}"',
        f'url_resolved: "{meta.get("webpage_url") or ""}"',
        f'video_id: {meta.get("id") or ""}',
        f'title: "{(meta.get("title") or "").replace(chr(34), chr(39))}"',
        f'channel: "{(meta.get("uploader") or meta.get("channel") or "").replace(chr(34), chr(39))}"',
        f"duration: {human_duration(meta.get('duration'))}",
        f"uploaded: {uploaded_date}",
        f"platform: {meta.get('extractor_key') or meta.get('extractor') or ''}",
        f"collected: {date.today().isoformat()}",
        "---",
        "",
        "# Исходная ссылка",
        "",
        args.url,
        "",
        "# Описание пользователя",
        "",
        args.description or "—",
        "",
        "# Метаданные ролика",
        "",
        f"- Название: {meta.get('title') or '—'}",
        f"- Автор: {meta.get('uploader') or meta.get('channel') or '—'}",
        f"- Длительность: {human_duration(meta.get('duration'))}",
        f"- Опубликовано: {uploaded_date or '—'}",
        f"- Платформа: {meta.get('extractor_key') or '—'}",
        f"- Ссылка после перехода: {meta.get('webpage_url') or '—'}",
        "",
        "# Файл",
        "",
    ]
    if video and video.exists():
        lines += [
            f"- Имя: `{video.name}`",
            f"- Размер: {video.stat().st_size} байт",
            f"- SHA-256: `{sha256(video)}`",
            "",
            "Оригинал скачан без изменений: без перекодирования, обрезки и наложения.",
        ]
    else:
        lines += [
            "- Файл не скачан.",
            "",
            "## Причина",
            "",
            "```",
            error or "причина не определена",
            "```",
        ]
    path = folder / "source.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def remote_has_video(name: str) -> bool | None:
    result = subprocess.run(
        [sys.executable, str(DAV_UPLOAD), "--src", ".", "--name", name, "--check"],
        capture_output=True, text=True, timeout=300,
    )
    if result.returncode == 0:
        return True
    if result.returncode == 3:
        return False
    return None


def upload(folder: Path, name: str) -> tuple[int, dict]:
    result = subprocess.run(
        [sys.executable, str(DAV_UPLOAD), "--src", str(folder), "--name", name],
        capture_output=True, text=True, timeout=1800,
    )
    try:
        report = json.loads(result.stdout)
    except json.JSONDecodeError:
        report = {"error": (result.stdout or result.stderr)[-500:]}
    return result.returncode, report


def main() -> int:
    parser = argparse.ArgumentParser(description="Сохранить оригинал видеоролика в Nextcloud")
    parser.add_argument("--url", required=True)
    parser.add_argument("--description", default="", help="описание от пользователя, дословно")
    parser.add_argument("--no-upload", action="store_true", help="только скачать, без Nextcloud")
    args = parser.parse_args()

    WORK_ROOT.mkdir(parents=True, exist_ok=True)
    info, meta_error = fetch_metadata(args.url)

    video_id = (info or {}).get("id") or hashlib.sha1(args.url.encode()).hexdigest()[:8]
    title = (info or {}).get("title") or args.description or "video"
    name = f"{date.today().isoformat()}-{slugify(args.description or title)}-{video_id}"
    folder = WORK_ROOT / name
    folder.mkdir(parents=True, exist_ok=True)

    if not args.no_upload and remote_has_video(name):
        print(json.dumps({
            "folder": str(folder), "name": name, "status": "exists",
            "title": (info or {}).get("title") or "", "video_id": video_id,
            "video_bytes": 0, "error": "",
            "upload": "skipped: видео уже сохранено в Nextcloud",
        }, ensure_ascii=False, indent=2))
        return 0

    status, error = "ok", ""
    video: Path | None = None
    if info is None:
        status, error = "failed", meta_error
    else:
        target = folder / "video.mp4"
        ok, error = download(args.url, target)
        if ok:
            video = target
        else:
            status = "failed"

    write_source(folder, args, info, status, error, video)
    summary = {
        "folder": str(folder),
        "name": name,
        "status": status,
        "title": (info or {}).get("title") or "",
        "video_id": video_id,
        "video_bytes": video.stat().st_size if video else 0,
        "error": error,
    }

    if args.no_upload:
        summary["upload"] = "skipped"
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0 if status == "ok" else 1

    code, report = upload(folder, name)
    summary["upload"] = {
        "code": code,
        "uploaded": len(report.get("uploaded") or []),
        "exists": len(report.get("exists") or []),
        "failed": report.get("failed") or [],
        "error": report.get("error"),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if status != "ok":
        return 1
    return 0 if code == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
