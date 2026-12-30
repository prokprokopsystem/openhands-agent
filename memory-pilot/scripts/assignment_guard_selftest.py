"""Isolated checks for the workspace assignment context guard (no live store)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

from assignment_context import assignment_fragment  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f" — {detail}" if detail else ""), flush=True)


def project_with(text: str | None) -> Path:
    root = Path(tempfile.mkdtemp(prefix="assignment-guard-"))
    (root / "Работа").mkdir()
    if text is not None:
        (root / "Работа" / "Сейчас.md").write_text(text, encoding="utf-8")
    return root


def main() -> int:
    root = project_with("# Текущее поручение\n\nСтатус — выполняется.\n\nСделать монтаж.\n")
    try:
        got = assignment_fragment(str(root))
        check(
            "G1 current assignment is injected",
            "статус: выполняется" in got and "Сделать монтаж" in got,
            got[:120].replace("\n", " | "),
        )
        check("G2 assignment overrides old memory", "старые задания из долговременной памяти" in got)
        check("G3 switch requires owner command", "только по новой явной команде владельца" in got)
    finally:
        shutil.rmtree(root, ignore_errors=True)

    root = project_with("Статус — завершено.\nГотовый результат.\n")
    try:
        got = assignment_fragment(str(root))
        check(
            "G4 completed assignment is not resumed",
            "статус: завершено" in got and "не возобновлять" in got,
        )
    finally:
        shutil.rmtree(root, ignore_errors=True)

    root = project_with(None)
    try:
        check("G5 missing assignment file is harmless", assignment_fragment(str(root)) == "")
    finally:
        shutil.rmtree(root, ignore_errors=True)

    root = project_with("")
    outside = Path(tempfile.mkstemp(prefix="assignment-outside-")[1])
    outside.write_text("Статус — выполняется.\nчужой файл\n", encoding="utf-8")
    try:
        target = root / "Работа" / "Сейчас.md"
        target.unlink()
        target.symlink_to(outside)
        check("G6 symlink outside project is rejected", assignment_fragment(str(root)) == "")
    finally:
        shutil.rmtree(root, ignore_errors=True)
        outside.unlink(missing_ok=True)

    root = project_with("Статус — выполняется.\n" + "А" * 5000)
    try:
        got = assignment_fragment(str(root))
        check("G7 assignment context is bounded", len(got) < 1900 and "…" in got, str(len(got)))
    finally:
        shutil.rmtree(root, ignore_errors=True)

    temp = Path(tempfile.mkdtemp(prefix="assignment-recall-"))
    try:
        project = temp / "project"
        (project / "Работа").mkdir(parents=True)
        (project / "Работа" / "Сейчас.md").write_text(
            "# Текущее поручение\n\nСтатус — выполняется.\n\nТекущий фильм.\n",
            encoding="utf-8",
        )
        (temp / "stage1").mkdir()
        (temp / "stage1" / "config.json").write_text(
            json.dumps(
                {
                    "enabled": False,
                    "projects": {
                        str(project): {
                            "project_id": "guard-project",
                            "canonical_doc": str(project / "Решения.md"),
                            "recall": True,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        env = os.environ.copy()
        env["MEMORY_STAGE1_ROOT"] = str(temp)
        env["MEMORY_STAGE1_CONFIG"] = str(temp / "stage1" / "config.json")
        env["MEMORY_M2_ROOT"] = str(temp / "m2")
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS / "hook_recall.py")],
            input=json.dumps(
                {
                    "event_type": "UserPromptSubmit",
                    "session_id": "assignment-guard",
                    "working_dir": str(project),
                    "message": "продолжить текущее поручение",
                },
                ensure_ascii=False,
            ),
            text=True,
            capture_output=True,
            env=env,
            timeout=120,
        )
        out = json.loads(proc.stdout) if proc.stdout.strip() else {}
        ctx = out.get("additionalContext", "")
        check(
            "G8 hook emits assignment without memory hits",
            proc.returncode == 0 and "статус: выполняется" in ctx and "Текущий фильм" in ctx,
            f"rc={proc.returncode} bytes={len(ctx)}",
        )
    finally:
        shutil.rmtree(temp, ignore_errors=True)

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"{passed}/{len(RESULTS)} checks passed")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
