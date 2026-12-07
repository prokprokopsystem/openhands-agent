#!/usr/bin/env python3
"""Загрузка файлов в Nextcloud через существующий SSH-канал и WebDAV.

Правила:
  * пароль не читается и не выводится — авторизацию выполняет curl --config;
  * файл передаётся потоком со stdin, временной копии на хосте не остаётся;
  * существующий файл не перезаписывается: If-None-Match: * даёт 412, а без
    права Update сервер отвечает 403;
  * ничего не удаляется.

Коды возврата: 0 — всё загружено, 2 — часть файлов уже была, 1 — ошибка.
Режим --verify сверяет размер и SHA-256 каждого файла с удалённой копией:
0 — всё совпало, 1 — есть отсутствующие или отличающиеся файлы.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import urllib.parse
import sys
from pathlib import Path

SSH_HOST = os.environ.get("OH_DAV_SSH_HOST", "mini-server")
CURL_CONFIG = os.environ.get("OH_DAV_CFG", "~/.config/recipes-nextcloud/dav.cfg")
DAV_BASE = (os.environ.get("OH_DAV_BASE", "http://10.77.0.2:11000")
            + "/remote.php/dav/files/Prokop%20Asystentnewbot")
RECIPES_ROOT = "Shared/00%20%e2%80%94%20%d0%9d%d0%b0%20%d1%80%d0%b0%d0%b7%d0%b1%d0%be%d1%80"
# Только для локальных испытаний: команды выполняются здесь, а не через SSH.
LOCAL_MODE = os.environ.get("OH_DAV_LOCAL") == "1"


def remote(cmd: str, *, stdin_path: Path | None = None, timeout: int = 900) -> subprocess.CompletedProcess:
    handle = open(stdin_path, "rb") if stdin_path else subprocess.DEVNULL
    argv = ["bash", "-c", cmd] if LOCAL_MODE else ["ssh", SSH_HOST, cmd]
    try:
        return subprocess.run(
            argv, stdin=handle, capture_output=True, text=True, timeout=timeout,
        )
    finally:
        if stdin_path:
            handle.close()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def http_code(url: str, args: str, *, stdin_path: Path | None = None, body: bool = False) -> tuple[str, str]:
    """Выполняет запрос на хосте. Возвращает (код, тело при body=True)."""
    out = "-" if body else "/dev/null"
    cmd = (f"curl -sS -m 900 -K {CURL_CONFIG} {args} --fail-with-body "
           f"-o {out} -w '\\n%{{http_code}}' {shlex.quote(url)}")
    result = remote(cmd, stdin_path=stdin_path)
    payload = result.stdout.rsplit("\n", 1)
    code = payload[-1].strip()[-3:] if payload[-1].strip() else "000"
    return code, (payload[0] if body and len(payload) > 1 else "")


def propfind_permissions(url: str) -> str:
    query = ('<?xml version="1.0"?><d:propfind xmlns:d="DAV:" '
             'xmlns:oc="http://owncloud.org/ns"><d:prop><oc:permissions/>'
             '</d:prop></d:propfind>')
    cmd = (f"printf '%s' {shlex.quote(query)} | curl -sS -m 120 -K {CURL_CONFIG} "
           f"-X PROPFIND -H 'Depth: 0' -H 'Content-Type: application/xml' "
           f"--data-binary @- {shlex.quote(url)}")
    return remote(cmd).stdout


def mkcol(url: str) -> str:
    return http_code(url, "-X MKCOL")[0]


def head_size(url: str) -> tuple[str, int | None]:
    result = remote(f"curl -sS -m 120 -K {CURL_CONFIG} -I {shlex.quote(url)}")
    code, size = "000", None
    for line in result.stdout.splitlines():
        if line.startswith("HTTP/"):
            code = line.split()[1]
        elif line.lower().startswith("content-length:"):
            size = int(line.split(":", 1)[1].strip())
    return code, size


def put_file(url: str, path: Path) -> str:
    return http_code(url, "-H 'X-Requested-With: XMLHttpRequest' -H 'If-None-Match: *' -T -",
                     stdin_path=path)[0]


def remote_sha256(url: str) -> str:
    """SHA-256 удалённой копии: поток читается на хосте, файл не сохраняется."""
    result = remote(f"curl -sS -m 900 -K {CURL_CONFIG} {shlex.quote(url)} | sha256sum")
    out = (result.stdout or "").strip().split()
    return out[0] if out else ""


def verify_files(files: list[Path], base: Path, name: str) -> dict:
    """Сверяет размер и SHA-256 локальных файлов с удалённой копией.

    Папка назначения передаётся отдельно: локальный каталог совместимой копии
    называется иначе, чем папка в Nextcloud.
    """
    folder_url = (f"{DAV_BASE}/{RECIPES_ROOT}/{urllib.parse.quote(name, safe='')}")
    report = {"folder": name, "ok": False, "files": [], "missing": [], "mismatched": []}
    for path in files:
        relative = path.relative_to(base).as_posix()
        url = f"{folder_url}/{urllib.parse.quote(relative, safe='/')}"
        local_bytes = path.stat().st_size
        local_sha = sha256_file(path)
        code, remote_bytes = head_size(url)
        item = {"file": relative, "exists": code == "200", "code": code,
                "local_bytes": local_bytes, "remote_bytes": remote_bytes,
                "local_sha": local_sha, "remote_sha": "", "size_ok": False, "sha_ok": False}
        if item["exists"]:
            item["remote_sha"] = remote_sha256(url)
            item["size_ok"] = remote_bytes == local_bytes
            item["sha_ok"] = bool(item["remote_sha"]) and item["remote_sha"] == local_sha
            if not item["sha_ok"]:
                report["mismatched"].append(relative)
        else:
            report["missing"].append(relative)
        report["files"].append(item)
    report["ok"] = all(item["sha_ok"] for item in report["files"]) and bool(report["files"])
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Загрузить рецепт в Nextcloud")
    parser.add_argument("--src", required=True, help="каталог рецепта или отдельный файл")
    parser.add_argument("--name", required=True, help="имя папки внутри «00 — На разбор»")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--check", action="store_true",
                        help="только проверить, есть ли файл; 0 — есть, 3 — нет")
    parser.add_argument("--file", default="video.mp4",
                        help="имя файла для --check")
    parser.add_argument("--verify", action="store_true",
                        help="сверить размер и SHA-256 с удалённой копией; 0 — совпало")
    args = parser.parse_args()

    if args.check:
        url = (f"{DAV_BASE}/{RECIPES_ROOT}/{urllib.parse.quote(args.name, safe='')}"
               f"/{urllib.parse.quote(args.file, safe='')}")
        code, size = head_size(url)
        exists = code == "200"
        print(json.dumps({"exists": exists, "code": code, "size": size},
                         ensure_ascii=False))
        return 0 if exists else (3 if code in {"404", "403"} else 1)

    src = Path(args.src)
    if not src.exists():
        print(json.dumps({"error": f"нет такого пути: {src}"}, ensure_ascii=False))
        return 1

    files = [src] if src.is_file() else sorted(
        p for p in src.rglob("*") if p.is_file() and "subs" not in p.relative_to(src).parts)
    if not files:
        print(json.dumps({"error": "нечего загружать"}, ensure_ascii=False))
        return 1

    if args.verify:
        report = verify_files(files, src if src.is_dir() else src.parent, args.name)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ok"] else 1

    encoded_name = urllib.parse.quote(args.name, safe="")
    folder_url = f"{DAV_BASE}/{RECIPES_ROOT}/{encoded_name}"
    report: dict = {"folder": args.name, "folder_url": folder_url,
                    "uploaded": [], "exists": [], "failed": []}

    raw = propfind_permissions(f"{DAV_BASE}/{RECIPES_ROOT}/")
    match = re.search(r"<oc:permissions>([^<]*)</oc:permissions>", raw)
    permissions = match.group(1) if match else ""
    report["recipes_root_permissions"] = permissions
    if "S" not in permissions:
        report["error"] = "папка не является общим доступом — путь неверен или доступ отозван"
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 1
    if "W" in permissions:
        print("ВНИМАНИЕ: сервер сообщает право Update; загрузка идёт с If-None-Match.",
              file=sys.stderr)

    code = mkcol(folder_url + "/")
    report["mkcol"] = code
    if code not in {"201", "405", "301"}:
        report["error"] = f"не удалось создать папку: {code}"
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 1

    base = src if src.is_dir() else src.parent
    dirs = sorted({Path(path.relative_to(base)).parent.as_posix()
                   for path in files} - {"."})
    report["dirs"] = {}
    for node in sorted(dirs, key=lambda item: item.count("/")):
        report["dirs"][node] = mkcol(f"{folder_url}/{urllib.parse.quote(node, safe='/')}/")

    overall = 0
    for path in files:
        relative = path.relative_to(base).as_posix() if src.is_dir() else path.name
        target = f"{folder_url}/{urllib.parse.quote(relative, safe='/')}"
        expected = path.stat().st_size
        if args.dry_run:
            report["uploaded"].append({"file": relative, "code": "dry-run", "bytes": expected})
            continue
        code = put_file(target, path)
        if code in {"201", "204"}:
            verify_code, stored = head_size(target)
            size_ok = stored == expected
            report["uploaded"].append({"file": relative, "code": code, "bytes": expected,
                                       "verify": verify_code, "stored_bytes": stored,
                                       "size_ok": size_ok})
            if not size_ok:
                overall = 1
        elif code == "412":
            report["exists"].append({"file": relative, "code": code})
            overall = max(overall, 2)
        elif code == "403":
            report["failed"].append({"file": relative, "code": code,
                                     "reason": "нет права записи или файл уже существует"})
            overall = 1
        else:
            report["failed"].append({"file": relative, "code": code})
            overall = 1

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return overall


if __name__ == "__main__":
    sys.exit(main())
