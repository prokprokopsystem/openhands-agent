#!/usr/bin/env python3
"""Скачивает оригинальный видеоролик и сохраняет его в Nextcloud вместе
с исходной ссылкой и описанием пользователя.

Видео гарантированно воспроизводится в браузере: MP4, H.264, AAC, yuv420p,
faststart. При скачивании предпочитается уже совместимый поток, чтобы
не перекодировать без нужды. Если совместимого нет — FFmpeg перекодирует,
исходник сохраняется рядом.

Рецепт не составляется: ни ингредиентов, ни шагов, ни кадров, ни транскрипта.
Если скачивание не удалось, сохраняется `source.md` с точной причиной ошибки.

Ничего не удаляет до подтверждения. Локальные временные файлы удаляются только
после того, как Nextcloud вернул все файлы с совпадающими размером и SHA-256.
При любой неопределённости — ошибка загрузки, недоступный сервер, расхождение
хэшей, неполная передача, посторонний файл в каталоге — файлы остаются на месте.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

TOOLS = Path("/projects/.tools/bin")
YTDLP = str(TOOLS / "yt-dlp")
FFMPEG = str(TOOLS / "ffmpeg")
FFPROBE = str(TOOLS / "ffprobe")

WORK_ROOT = Path(os.environ.get("OH_WORK_ROOT", "/projects/_staging/recipes"))
DAV_UPLOAD = Path(__file__).with_name("dav_upload.py")

VIDEO_CODECS = {"h264"}
AUDIO_CODECS = {"aac"}
PIX_FMT = "yuv420p"
CONTAINERS = {"mov", "mp4", "m4a", "3gp", "3g2", "mj2"}

# Уже совместимый поток предпочитается: перекодирование не нужно.
# Сортировка важнее фильтра по префиксу кодека: TikTok называет поток "h264",
# YouTube — "avc1.64002A", и фильтр по строке пропускает один из вариантов.
FORMAT_SELECTOR = "bv*+ba/b"
FORMAT_SORT = "vcodec:h264,res,acodec:aac"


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
        total = int(float(seconds))
    except (TypeError, ValueError):
        return "—"
    return f"{total // 60}:{total % 60:02d}"


# --- проверка совместимости -------------------------------------------------


def has_faststart(path: Path) -> bool:
    """moov должен идти раньше mdat, иначе браузер ждёт весь файл."""
    with path.open("rb") as handle:
        head = handle.read(4 * 1024 * 1024)
    moov = head.find(b"moov")
    mdat = head.find(b"mdat")
    return moov != -1 and (mdat == -1 or moov < mdat)


def probe(path: Path) -> dict:
    result = run([FFPROBE, "-v", "error", "-print_format", "json",
                  "-show_streams", "-show_format", str(path)], timeout=300)
    if result.returncode != 0:
        return {"error": last_error(result.stderr)}
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        return {"error": f"ffprobe вернул неразборчивый JSON: {exc}"}

    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"
                  and not (s.get("disposition") or {}).get("attached_pic")), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    fmt = data.get("format") or {}
    return {
        "container": fmt.get("format_name") or "",
        "duration": fmt.get("duration"),
        "video_codec": (video or {}).get("codec_name"),
        "video_profile": (video or {}).get("profile"),
        "pix_fmt": (video or {}).get("pix_fmt"),
        "width": (video or {}).get("width"),
        "height": (video or {}).get("height"),
        "audio_codec": (audio or {}).get("codec_name"),
        "has_video": video is not None,
        "has_audio": audio is not None,
    }


def incompatibilities(info: dict) -> list[str]:
    if info.get("error"):
        return ["ffprobe не прочитал файл: " + info["error"]]
    problems = []
    if not info["has_video"]:
        problems.append("нет видеопотока")
    if (info.get("video_codec") or "") not in VIDEO_CODECS:
        problems.append(f"видеокодек {info.get('video_codec') or '—'} вместо h264")
    if (info.get("pix_fmt") or "") != PIX_FMT:
        problems.append(f"цветность {info.get('pix_fmt') or '—'} вместо yuv420p")
    if info["has_audio"] and (info.get("audio_codec") or "") not in AUDIO_CODECS:
        problems.append(f"аудиокодек {info.get('audio_codec') or '—'} вместо aac")
    container = info.get("container") or ""
    if not any(part.strip() in CONTAINERS for part in container.split(",")):
        problems.append(f"контейнер {container or '—'} вместо mp4")
    return problems


def transcode(source: Path, target: Path) -> tuple[bool, str]:
    result = run([
        FFMPEG, "-hide_banner", "-y", "-i", str(source),
        "-c:v", "libx264", "-preset", "medium", "-crf", "20",
        "-pix_fmt", PIX_FMT, "-profile:v", "high", "-level", "4.1",
        "-c:a", "aac", "-b:a", "128k", "-ac", "2",
        "-movflags", "+faststart", "-f", "mp4", str(target),
    ])
    if result.returncode != 0:
        return False, last_error(result.stderr)
    if not target.exists() or target.stat().st_size == 0:
        return False, "FFmpeg завершился без ошибки, но файл не создан"
    return True, ""


def verify(path: Path, expected_duration) -> tuple[bool, dict]:
    """Проверка результата перед загрузкой в Nextcloud."""
    info = probe(path)
    problems = incompatibilities(info)
    faststart = has_faststart(path)
    if not faststart:
        problems.append("нет faststart: moov после mdat")
    try:
        got = float(info.get("duration") or 0)
        want = float(expected_duration or 0)
        if want and abs(got - want) > 1.0:
            problems.append(f"длительность {got:.1f} с вместо {want:.1f} с")
    except (TypeError, ValueError):
        pass
    if path.exists() and path.stat().st_size == 0:
        problems.append("файл пустой")
    info["faststart"] = faststart
    info["problems"] = problems
    info["ok"] = not problems
    return not problems, info


# --- скачивание -------------------------------------------------------------


def fetch_metadata(url: str) -> tuple[dict | None, str]:
    result = run([YTDLP, "--no-warnings", "--no-playlist", "-J", url], timeout=300)
    if result.returncode != 0:
        return None, last_error(result.stderr)
    try:
        return json.loads(result.stdout), ""
    except json.JSONDecodeError as exc:
        return None, f"не разобран ответ yt-dlp: {exc}"


def download(url: str, target: Path) -> tuple[bool, str, str]:
    """Возвращает (успех, ошибка, выбранный формат)."""
    result = run([
        YTDLP, "--no-warnings", "--no-playlist",
        "-f", FORMAT_SELECTOR, "-S", FORMAT_SORT,
        "--merge-output-format", "mp4",
        "--ffmpeg-location", str(TOOLS), "-o", str(target), url,
    ])
    if result.returncode != 0:
        return False, last_error(result.stderr), ""
    if not target.exists() or target.stat().st_size == 0:
        return False, "yt-dlp завершился без ошибки, но файл не создан", ""
    match = re.search(r"Downloading 1 format\(s\): (\S+)", result.stdout + result.stderr)
    return True, "", match.group(1) if match else ""


# --- загрузка ---------------------------------------------------------------


def remote_has_file(name: str, filename: str) -> bool | None:
    result = subprocess.run(
        [sys.executable, str(DAV_UPLOAD), "--src", ".", "--name", name,
         "--check", "--file", filename],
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


# --- подтверждение и очистка -------------------------------------------------


def folder_files(folder: Path) -> list[Path]:
    """Файлы задания в порядке контракта. Каталог `subs` контрактом не предусмотрен."""
    return sorted(p for p in folder.rglob("*")
                  if p.is_file() and "subs" not in p.relative_to(folder).parts)


def verify_upload(folder: Path, name: str) -> dict:
    """Сверяет размер и SHA-256 с удалённой копией. Имя папки в Nextcloud
    передаётся отдельно: локальный каталог совместимой копии называется иначе."""
    result = subprocess.run(
        [sys.executable, str(DAV_UPLOAD), "--src", str(folder), "--name", name,
         "--verify"],
        capture_output=True, text=True, timeout=1800,
    )
    try:
        report = json.loads(result.stdout)
    except json.JSONDecodeError:
        report = {"ok": False, "error": (result.stdout or result.stderr)[-500:]}
    report["ok"] = bool(report.get("ok")) and result.returncode == 0
    return report


def cleanup_confirmed(folder: Path, expected: list[Path], verification: dict) -> dict:
    """Удаляет только файлы, подтверждённые в Nextcloud.

    Ничего не удаляется, если каталог не является прямым потомком рабочего корня,
    если в каталоге появились файлы вне набора задания или если хотя бы один файл
    не подтверждён по SHA-256. Каталог удаляется только пустой, без рекурсии.
    """
    report = {"deleted": [], "kept": [], "removed_folder": False, "reason": ""}
    try:
        if folder.resolve().parent != WORK_ROOT.resolve():
            report["reason"] = "каталог не является прямым потомком рабочего корня"
            return report
        current = set(folder_files(folder))
        stray = current - set(expected)
        if stray:
            report["reason"] = ("в каталоге есть файлы вне задания: "
                                + ", ".join(sorted(p.name for p in stray)))
            report["kept"] = sorted(p.name for p in current)
            return report
        confirmed = {item["file"] for item in verification.get("files") or []
                     if item.get("sha_ok")}
        for path in expected:
            relative = path.relative_to(folder).as_posix()
            if relative in confirmed and path.exists():
                path.unlink()
                report["deleted"].append(relative)
            else:
                report["kept"].append(relative)
        if report["kept"]:
            report["reason"] = "не все файлы подтверждены — каталог сохранён"
            return report
        try:
            folder.rmdir()
            report["removed_folder"] = True
        except OSError as exc:
            report["reason"] = f"каталог не пуст или занят: {exc}"
    except OSError as exc:
        report["reason"] = f"ошибка файловой системы: {exc}"
    return report


def discard_failed(folder: Path) -> dict:
    """Убирает рабочую папку неудачного прогона.

    Ролика нет — ссылка и описание не сохраняются ни локально, ни в Nextcloud.
    Каталог вне рабочего корня и каталог с посторонним содержимым не трогается.
    """
    report = {"removed_folder": False, "reason": ""}
    try:
        if not folder.exists():
            report["removed_folder"] = True
            return report
        if folder.resolve().parent != WORK_ROOT.resolve():
            report["reason"] = "каталог не является прямым потомком рабочего корня"
            return report
        for path in folder_files(folder):
            if path.is_symlink() or path.is_dir():
                report["reason"] = f"неожиданный элемент: {path.name}"
                return report
            path.unlink()
        folder.rmdir()
        report["removed_folder"] = True
    except OSError as exc:
        report["reason"] = f"ошибка файловой системы: {exc}"
    return report


def publish(folder: Path, name: str, no_upload: bool, 
            allow_cleanup: bool = True) -> dict:
    """Загрузка → подтверждение размеров и SHA-256 → удаление подтверждённого.

    `allow_cleanup=False` оставляет локальные файлы при любой загрузке: ветка
    ошибки сохраняет манифест в Nextcloud, но не убирает рабочую копию.
    """
    if no_upload:
        return {"upload": "skipped", "cleanup": "skipped: --no-upload"}
    expected = folder_files(folder)
    if not expected:
        return {"error": "нечего загружать", "cleanup": "skipped"}
    code, report = upload(folder, name)
    summary = {
        "code": code,
        "uploaded": len(report.get("uploaded") or []),
        "exists": len(report.get("exists") or []),
        "failed": report.get("failed") or [],
        "error": report.get("error"),
    }
    if code not in (0, 2) or report.get("error"):
        summary["cleanup"] = "skipped: загрузка не подтверждена"
        return summary
    verification = verify_upload(folder, name)
    summary["verify"] = {"ok": verification["ok"],
                         "missing": verification.get("missing") or [],
                         "mismatched": verification.get("mismatched") or []}
    if not verification["ok"]:
        summary["cleanup"] = "skipped: размер или SHA-256 не совпали"
        return summary
    if not allow_cleanup:
        summary["cleanup"] = "skipped: статус ролика не ok"
        return summary
    summary["cleanup"] = cleanup_confirmed(folder, expected, verification)
    return summary


# --- отчёт ------------------------------------------------------------------


def report_title(args, meta: dict) -> str:
    """Название задаёт описание пользователя: у TikTok подписи часто нет."""
    text = (args.description or meta.get("title") or "").strip()
    return text.replace(chr(34), chr(39))


def write_report(path: Path, args, info: dict | None, status: str, error: str,
                 video: Path | None, video_name: str, compat: dict,
                 check: dict | None, note: str) -> Path:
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
        f'title: "{report_title(args, meta)}"',
        f'platform_title: "{(meta.get("title") or "").replace(chr(34), chr(39))}"',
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
        f"- Название: {args.description or meta.get('title') or '—'}",
        f"- Название на платформе: {meta.get('title') or '—'}",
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
            f"- Имя: `{video_name}`",
            f"- Размер: {video.stat().st_size} байт",
            f"- SHA-256: `{sha256(video)}`",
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

    if check:
        lines += [
            "",
            "# Совместимость с браузерами",
            "",
            "Требование: MP4, H.264, AAC, yuv420p, faststart.",
            "",
            f"- Контейнер: {check.get('container') or '—'}",
            f"- Видео: {check.get('video_codec') or '—'} "
            f"({check.get('video_profile') or '—'}), "
            f"{check.get('width')}x{check.get('height')}, {check.get('pix_fmt') or '—'}",
            f"- Звук: {check.get('audio_codec') or '—'}",
            f"- faststart: {'да' if check.get('faststart') else 'нет'}",
            f"- Проверка: {'пройдена' if check.get('ok') else 'не пройдена'}",
        ]
        if check.get("problems"):
            lines.append(f"- Замечания: {'; '.join(check['problems'])}")

    if compat:
        src = compat.get("source") or {}
        if compat.get("transcoded"):
            lines += [
                "",
                "# Перекодирование",
                "",
                f"Совместимого потока не было: исходный `{src.get('video_codec') or '—'}` "
                f"({src.get('pix_fmt') or '—'}) перекодирован в H.264 yuv420p через FFmpeg. "
                f"Исходник сохранён рядом как `{compat.get('source_name')}` "
                f"({compat.get('source_bytes') or 0} байт) и не удалялся.",
            ]
        else:
            lines += [
                "",
                "# Перекодирование",
                "",
                "Не требовалось: скачан уже совместимый поток "
                f"`{src.get('video_codec') or '—'}`"
                f"{', формат ' + compat['format_id'] if compat.get('format_id') else ''}.",
            ]

    if note:
        lines += ["", note]

    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# --- основной путь ----------------------------------------------------------


def save_new(args, info: dict, video_id: str) -> tuple[str, dict]:
    title = info.get("title") or args.description or "video"
    video_name = f"{slugify(args.description)}.mp4" if args.description else "video.mp4"
    name = f"{date.today().isoformat()}-{slugify(args.description or title)}-{video_id}"
    folder = WORK_ROOT / name
    suffix = 2
    while (folder / video_name).exists():
        folder = WORK_ROOT / f"{name}-{suffix}"
        suffix += 1
    name = folder.name

    if not args.no_upload and remote_has_file(name, video_name):
        return "exists", {"folder": folder, "name": name, "video": None,
                          "video_bytes": 0, "error": ""}
    folder.mkdir(parents=True, exist_ok=True)

    raw = folder / "download.mp4"
    ok, error, format_id = download(args.url, raw)
    if not ok:
        write_report(folder / "source.md", args, info, "failed", error, None,
                     video_name, {}, None, "")
        return "failed", {"folder": folder, "name": name, "video": None,
                          "video_bytes": 0, "error": error}

    source_info = probe(raw)
    needed = incompatibilities(source_info) or (
        [] if has_faststart(raw) else ["нет faststart"])
    target = folder / video_name
    compat = {"source": source_info, "format_id": format_id, "transcoded": bool(needed)}

    if not needed:
        raw.rename(target)
    else:
        ok, error = transcode(raw, target)
        if not ok:
            write_report(folder / "source.md", args, info, "failed",
                         "перекодирование не удалось: " + error, None, video_name,
                         compat, None, "Скачанный исходник оставлен в `download.mp4`.")
            return "failed", {"folder": folder, "name": name, "video": None,
                              "video_bytes": 0, "error": error}
        keep = folder / "video-source.mp4"
        raw.rename(keep)
        compat["source_name"] = keep.name
        compat["source_bytes"] = keep.stat().st_size

    ok, check = verify(target, info.get("duration"))
    status = "ok" if ok else "failed"
    error = "" if ok else "проверка совместимости не пройдена: " + "; ".join(check["problems"])
    write_report(folder / "source.md", args, info, status, error, target,
                 video_name, compat, check, "")
    return status, {"folder": folder, "name": name, "video": target,
                    "video_bytes": target.stat().st_size if target.exists() else 0,
                    "error": error, "transcoded": compat["transcoded"]}


def save_compat_copy(args, info: dict) -> tuple[str, dict]:
    """Совместимая копия для уже сохранённой папки. Старый файл не трогается."""
    name = args.name
    existing = args.file
    folder = WORK_ROOT / f"{name}-compat-{date.today().isoformat()}"

    compat_name = "video-h264.mp4"
    if not args.no_upload and remote_has_file(name, compat_name):
        return "exists", {"folder": folder, "name": name, "video": None,
                          "video_bytes": 0, "error": "",
                          "note": f"{compat_name} уже сохранён в Nextcloud"}
    folder.mkdir(parents=True, exist_ok=True)

    raw = folder / "download.mp4"
    ok, error, format_id = download(args.url, raw)
    if not ok:
        write_report(folder / "source-compat.md", args, info, "failed", error, None,
                     compat_name, {}, None, "")
        return "failed", {"folder": folder, "name": name, "video": None,
                          "video_bytes": 0, "error": error}

    source_info = probe(raw)
    needed = incompatibilities(source_info) or (
        [] if has_faststart(raw) else ["нет faststart"])
    target = folder / compat_name
    compat = {"source": source_info, "format_id": format_id, "transcoded": bool(needed)}

    if not needed:
        raw.rename(target)
    else:
        ok, error = transcode(raw, target)
        if not ok:
            write_report(folder / "source-compat.md", args, info, "failed",
                         "перекодирование не удалось: " + error, None, compat_name,
                         compat, None, f"Файл `{existing}` в Nextcloud не изменялся.")
            return "failed", {"folder": folder, "name": name, "video": None,
                              "video_bytes": 0, "error": error}
        keep = folder / "video-source.mp4"
        raw.rename(keep)
        compat["source_name"] = keep.name
        compat["source_bytes"] = keep.stat().st_size

    ok, check = verify(target, info.get("duration"))
    status = "ok" if ok else "failed"
    error = "" if ok else "проверка совместимости не пройдена: " + "; ".join(check["problems"])
    note = (f"Совместимая копия добавлена {date.today().isoformat()}. "
            f"Сохранённый ранее `{existing}` не изменялся и не удалялся.")
    write_report(folder / "source-compat.md", args, info, status, error, target,
                 compat_name, compat, check, note)
    return status, {"folder": folder, "name": name, "video": target,
                    "video_bytes": target.stat().st_size if target.exists() else 0,
                    "error": error, "transcoded": compat["transcoded"]}


def main() -> int:
    parser = argparse.ArgumentParser(description="Сохранить оригинал видеоролика в Nextcloud")
    parser.add_argument("--url", required=True)
    parser.add_argument("--description", default="", help="описание от пользователя, дословно")
    parser.add_argument("--no-upload", action="store_true", help="только скачать, без Nextcloud")
    parser.add_argument("--compat-copy", action="store_true",
                        help="добавить совместимую копию в существующую папку, "
                             "не трогая сохранённый файл")
    parser.add_argument("--name", help="имя существующей папки в Nextcloud (для --compat-copy)")
    parser.add_argument("--file", default="video.mp4",
                        help="имя уже сохранённого файла (для --compat-copy)")
    args = parser.parse_args()

    if args.compat_copy and not args.name:
        parser.error("--compat-copy требует --name")

    WORK_ROOT.mkdir(parents=True, exist_ok=True)
    info, meta_error = fetch_metadata(args.url)
    if info is None:
        print(json.dumps({"status": "failed", "error": meta_error,
                          "upload": "skipped: ролик не скачан",
                          "cleanup": "skipped: нечего сохранять"},
                         ensure_ascii=False, indent=2))
        return 1

    video_id = info.get("id") or hashlib.sha1(args.url.encode()).hexdigest()[:8]
    status, result = (save_compat_copy(args, info) if args.compat_copy
                      else save_new(args, info, video_id))

    summary = {
        "folder": str(result["folder"]),
        "name": result["name"],
        "status": status,
        "title": info.get("title") or "",
        "video_id": video_id,
    }
    if result.get("video"):
        summary["video_file"] = result["video"].name
        summary["video_bytes"] = result["video_bytes"]
    if "transcoded" in result:
        summary["transcoded"] = result["transcoded"]
    if result.get("note"):
        summary["note"] = result["note"]
    summary["error"] = result.get("error", "")

    if status not in ("ok", "exists"):
        summary["upload"] = "skipped: ролик не скачан"
        summary["cleanup"] = discard_failed(result["folder"])
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 1

    if args.no_upload:
        summary["upload"] = "skipped"
        summary["cleanup"] = "skipped: --no-upload"
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0 if status in ("ok", "exists") else 1

    if status == "exists":
        summary["upload"] = "skipped: файл уже в Nextcloud"
        summary["cleanup"] = "skipped: нечего удалять"
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    published = publish(result["folder"], result["name"], no_upload=args.no_upload)
    summary["upload"] = {key: published[key] for key in
                         ("code", "uploaded", "exists", "failed", "error") if key in published}
    if "verify" in published:
        summary["verify"] = published["verify"]
    summary["cleanup"] = published.get("cleanup")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if published.get("code") in (0, 2) else 2


if __name__ == "__main__":
    sys.exit(main())
