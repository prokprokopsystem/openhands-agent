#!/usr/bin/env python3
"""Испытания подтверждения и очистки в навыке video-recipe.

Проверяется настоящий код `save_video.py` и `dav_upload.py`: файлы удаляются
только после совпадения размера и SHA-256 с удалённой копией. Вместо Nextcloud
поднимается локальный HTTP-сервер, который отвечает так же, как WebDAV:
PROPFIND, MKCOL, PUT с If-None-Match, HEAD, GET.

Запуск: python3 -m unittest discover -s skills/video-recipe/tests -v
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
FFMPEG = "/projects/.tools/bin/ffmpeg"
DAV_PREFIX = urllib.parse.unquote(
    "/remote.php/dav/files/Prokop%20Asystentnewbot/")
RECIPES_DIR = "Shared/00 — На разбор"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeDav:
    """Минимальный WebDAV: хранит файлы в памяти, умеет отвечать ошибкой."""

    def __init__(self):
        self.store: dict[str, bytes] = {}
        self.dirs: set[str] = set()
        self.put_status = 201
        self.corrupt = False
        self.lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):  # тишина в выводе испытаний
                return

            def _rel(self):
                path = urllib.parse.unquote(self.path.split("?")[0])
                assert path.startswith(DAV_PREFIX), path
                return path[len(DAV_PREFIX):]

            def _body(self):
                # curl -T - передаёт поток; длина заранее неизвестна,
                # поэтому тело приходит в chunked-кодировке.
                if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
                    chunks = []
                    while True:
                        size_line = self.rfile.readline().strip().split(b";")[0]
                        size = int(size_line or b"0", 16)
                        if size == 0:
                            self.rfile.readline()
                            break
                        chunks.append(self.rfile.read(size))
                        self.rfile.readline()
                    return b"".join(chunks)
                length = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(length) if length else b""

            def _send(self, code, body=b"", headers=None):
                self.send_response(code)
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def do_PROPFIND(self):
                self._body()
                xml = (b'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" '
                       b'xmlns:oc="http://owncloud.org/ns"><d:response><d:href>/'
                       b'</d:href><d:propstat><d:prop><oc:permissions>SGDNCK'
                       b'</oc:permissions></d:prop></d:propstat></d:response>'
                       b'</d:multistatus>')
                self._send(207, xml, {"Content-Type": "application/xml"})

            def do_MKCOL(self):
                self._body()
                rel = self._rel().rstrip("/")
                with outer.lock:
                    if rel in outer.dirs:
                        return self._send(405)
                    outer.dirs.add(rel)
                self._send(201)

            def do_PUT(self):
                data = self._body()
                rel = self._rel().rstrip("/")
                if outer.put_status != 201:
                    return self._send(outer.put_status)
                with outer.lock:
                    if self.headers.get("If-None-Match") == "*" and rel in outer.store:
                        return self._send(412)
                    outer.store[rel] = data
                self._send(201)

            def do_HEAD(self):
                rel = self._rel().rstrip("/")
                with outer.lock:
                    data = outer.store.get(rel)
                if data is None:
                    return self._send(404)
                # Как у настоящего сервера: Content-Length = размер ресурса, тела нет.
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()

            def do_GET(self):
                rel = self._rel().rstrip("/")
                with outer.lock:
                    data = outer.store.get(rel)
                if data is None:
                    return self._send(404)
                if outer.corrupt and data:
                    data = bytes([data[0] ^ 0xFF]) + data[1:]
                self._send(200, data, {"Content-Type": "application/octet-stream"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class CleanupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="recipe-test-"))
        self.root = self.tmp / "recipes"
        self.root.mkdir()
        self.dav = FakeDav()
        self.env = {
            "OH_DAV_LOCAL": "1",
            "OH_DAV_BASE": f"http://127.0.0.1:{self.dav.port}",
            "OH_DAV_CFG": "/dev/null",
            "OH_WORK_ROOT": str(self.root),
        }
        self.saved_env = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        self.save_video = load_module("save_video_t", SCRIPTS / "save_video.py")

    def tearDown(self):
        for key, value in self.saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.dav.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # --- помощники ---

    def job(self, name: str, files: dict[str, bytes]) -> Path:
        folder = self.root / name
        folder.mkdir()
        for filename, data in files.items():
            (folder / filename).write_bytes(data)
        return folder

    def seed_remote(self, name: str, files: dict[str, bytes]):
        for filename, data in files.items():
            self.dav.store[f"{RECIPES_DIR}/{name}/{filename}"] = data

    def publish(self, folder: Path, name: str, **kwargs):
        return self.save_video.publish(folder, name, no_upload=False, **kwargs)

    # --- сценарии ---

    def test_success_upload_removes_confirmed_files(self):
        files = {"video.mp4": b"a" * 4096, "source.md": b"# manifest\n"}
        folder = self.job("job-ok", files)
        report = self.publish(folder, "job-ok")
        self.assertEqual(report["code"], 0)
        self.assertTrue(report["verify"]["ok"])
        self.assertEqual(sorted(report["cleanup"]["deleted"]), ["source.md", "video.mp4"])
        self.assertTrue(report["cleanup"]["removed_folder"])
        self.assertFalse(folder.exists())
        self.assertEqual(len(self.dav.store), 2)

    def test_upload_error_keeps_files(self):
        self.dav.put_status = 500
        files = {"video.mp4": b"b" * 2048, "source.md": b"# manifest\n"}
        folder = self.job("job-500", files)
        report = self.publish(folder, "job-500")
        self.assertEqual(report["code"], 1)
        self.assertIn("skipped", report["cleanup"])
        self.assertTrue((folder / "video.mp4").exists())
        self.assertTrue((folder / "source.md").exists())

    def test_nextcloud_unavailable_keeps_files(self):
        os.environ["OH_DAV_BASE"] = "http://127.0.0.1:1"
        files = {"video.mp4": b"c" * 1024, "source.md": b"# manifest\n"}
        folder = self.job("job-down", files)
        report = self.publish(folder, "job-down")
        self.assertNotEqual(report["code"], 0)
        self.assertIn("skipped", report["cleanup"])
        self.assertTrue((folder / "video.mp4").exists())
        self.assertTrue((folder / "source.md").exists())

    def test_sha_mismatch_keeps_files(self):
        self.dav.corrupt = True
        files = {"video.mp4": b"d" * 4096, "source.md": b"# manifest\n"}
        folder = self.job("job-bad-sha", files)
        report = self.publish(folder, "job-bad-sha")
        self.assertFalse(report["verify"]["ok"])
        self.assertIn("skipped", report["cleanup"])
        self.assertEqual(len(report["verify"]["mismatched"]), 2)
        self.assertTrue((folder / "video.mp4").exists())
        self.assertTrue((folder / "source.md").exists())

    def test_repeat_send_identical_content_cleans_up(self):
        files = {"video.mp4": b"e" * 2048, "source.md": b"# manifest\n"}
        self.seed_remote("job-repeat", files)
        folder = self.job("job-repeat", files)
        report = self.publish(folder, "job-repeat")
        self.assertEqual(report["code"], 2)
        self.assertEqual(report["exists"], 2)
        self.assertTrue(report["verify"]["ok"])
        self.assertFalse(folder.exists())

    def test_repeat_send_different_content_keeps_files(self):
        folder = self.job("job-conflict", {"video.mp4": b"f" * 2048})
        self.seed_remote("job-conflict", {"video.mp4": b"z" * 2048})
        report = self.publish(folder, "job-conflict")
        self.assertEqual(report["code"], 2)
        self.assertFalse(report["verify"]["ok"])
        self.assertTrue((folder / "video.mp4").exists())

    def test_transcoded_video_keeps_source_until_confirmed(self):
        source = self.tmp / "raw.mp4"
        subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
                        "-f", "lavfi", "-i", "testsrc=size=160x120:rate=10:duration=2",
                        "-c:v", "mpeg4", "-pix_fmt", "yuv420p", str(source)], check=True)
        folder = self.root / "job-transcode"
        folder.mkdir()
        raw = folder / "download.mp4"
        shutil.copyfile(source, raw)
        target = folder / "video.mp4"

        info = self.save_video.probe(raw)
        self.assertIn("h264", self.save_video.incompatibilities(info)[0])
        ok, error = self.save_video.transcode(raw, target)
        self.assertTrue(ok, error)
        raw.rename(folder / "video-source.mp4")
        (folder / "source.md").write_text("# manifest\n", encoding="utf-8")
        ok, check = self.save_video.verify(target, 2)
        self.assertTrue(ok, check["problems"])
        self.assertEqual(sorted(p.name for p in folder.iterdir()),
                         ["source.md", "video-source.mp4", "video.mp4"])

        report = self.publish(folder, "job-transcode")
        self.assertTrue(report["verify"]["ok"])
        self.assertEqual(len(report["cleanup"]["deleted"]), 3)
        self.assertFalse(folder.exists())

    def test_no_upload_never_deletes(self):
        files = {"video.mp4": b"g" * 512, "source.md": b"# manifest\n"}
        folder = self.job("job-local", files)
        report = self.save_video.publish(folder, "job-local", no_upload=True)
        self.assertIn("--no-upload", report["cleanup"])
        self.assertTrue((folder / "video.mp4").exists())
        self.assertTrue((folder / "source.md").exists())

    def test_failed_download_saves_nothing(self):
        result = subprocess.run(
            [sys.executable, str(SCRIPTS / "save_video.py"),
             "--url", "http://127.0.0.1:1/none.mp4", "--description", "тестовый ролик"],
            capture_output=True, text=True, env=dict(os.environ), timeout=180)
        self.assertEqual(result.returncode, 1, result.stderr)
        answer = json.loads(result.stdout)
        self.assertEqual(answer["status"], "failed")
        self.assertIn("ролик не скачан", answer["upload"])
        self.assertTrue(answer["error"])
        self.assertEqual(self.dav.store, {})
        self.assertEqual(list(self.root.iterdir()), [])

    def test_discard_failed_helper_removes_report_only_folder(self):
        folder = self.job("job-discard", {"source.md": b"# failed\n"})
        report = self.save_video.discard_failed(folder)
        self.assertTrue(report["removed_folder"])
        self.assertFalse(folder.exists())

    def test_discard_failed_refuses_outside_work_root(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "source.md").write_bytes(b"# failed\n")
        report = self.save_video.discard_failed(outside)
        self.assertFalse(report["removed_folder"])
        self.assertIn("прямым потомком", report["reason"])
        self.assertTrue((outside / "source.md").exists())

    def test_stray_file_blocks_cleanup(self):
        files = {"video.mp4": b"h" * 1024, "source.md": b"# manifest\n"}
        folder = self.job("job-stray", files)
        expected = self.save_video.folder_files(folder)
        (folder / "notes.txt").write_text("посторонний файл", encoding="utf-8")
        code, _ = self.save_video.upload(folder, "job-stray")
        self.assertEqual(code, 0)
        verification = self.save_video.verify_upload(folder, "job-stray")
        self.assertTrue(verification["ok"])
        report = self.save_video.cleanup_confirmed(folder, expected, verification)
        self.assertIn("вне задания", report["reason"])
        self.assertEqual(report["deleted"], [])
        self.assertTrue((folder / "video.mp4").exists())
        self.assertTrue((folder / "notes.txt").exists())

    def test_cleanup_refuses_outside_work_root(self):
        outside = self.tmp / "elsewhere"
        outside.mkdir()
        (outside / "video.mp4").write_bytes(b"i" * 64)
        report = self.save_video.cleanup_confirmed(
            outside, [outside / "video.mp4"], {"files": [{"file": "video.mp4", "sha_ok": True}]})
        self.assertIn("прямым потомком", report["reason"])
        self.assertTrue((outside / "video.mp4").exists())

    def test_actual_skill_scripts_compile(self):
        for path in (SCRIPTS / "save_video.py", SCRIPTS / "dav_upload.py"):
            result = subprocess.run([sys.executable, "-m", "py_compile", str(path)],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
