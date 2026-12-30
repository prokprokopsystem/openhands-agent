"""Isolated regression test for the hook_write attempt limit (no LLM calls)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

TEMP = Path(tempfile.mkdtemp(prefix="attempt-limit-selftest-"))
os.environ["MEMORY_STAGE1_ROOT"] = str(TEMP)
os.environ["MEMORY_STAGE1_CONFIG"] = str(TEMP / "stage1" / "config.json")

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import hook_write  # noqa: E402
import stage1_common as s1  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f" — {detail}" if detail else ""), flush=True)


def setup_case(max_batches: int, statuses: list[str]) -> tuple[int, list[str], bool]:
    stage1 = TEMP / "stage1"
    queue = stage1 / "queue"
    if queue.exists():
        shutil.rmtree(queue)
    queue.mkdir(parents=True, exist_ok=True)
    (stage1 / "state").mkdir(exist_ok=True)
    if (stage1 / "writes.jsonl").exists():
        (stage1 / "writes.jsonl").unlink()
    cfg = {
        "enabled": True,
        "scope": "global",
        "store": str(TEMP / "store"),
        "agent_id": "attempt-selftest",
        "max_batches_per_run": max_batches,
        "max_paid_attempts_per_utc_day": 1000,
        "projects": {},
    }
    (stage1 / "config.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

    conversations = [f"conv{index:02d}" for index in range(len(statuses))]
    before = {}
    for conv in conversations:
        path = queue / f"{conv}.jsonl"
        path.write_text(json.dumps({"event_index": 1, "event_id": f"id-{conv}", "text": "x"}) + "\n", encoding="utf-8")
        before[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()

    calls: list[str] = []

    def fake_process(conv_hex: str, cfg_obj: dict, cache: dict) -> dict:
        status = statuses[len(calls)] if len(calls) < len(statuses) else "written"
        calls.append(status)
        return {"conversation": conv_hex, "status": status, "records": 0, "facts": 0}

    hook_write.process_conversation = fake_process
    old_argv = sys.argv
    sys.argv = ["hook_write.py", "--sweep"]
    try:
        hook_write.main()
    finally:
        sys.argv = old_argv

    queue_unchanged = all(
        hashlib.sha256((queue / name).read_bytes()).hexdigest() == digest
        for name, digest in before.items()
    )
    return len(calls), calls, queue_unchanged


def main() -> int:
    try:
        statuses = ["written", "already_written", "failed", "extraction_incomplete", "busy"]
        for status in statuses:
            count, calls, queue_unchanged = setup_case(1, [status, "written"])
            check(
                f"max_batches=1 status={status} stops after one attempt",
                count == 1 and calls == [status] and queue_unchanged,
                f"attempts={count} calls={calls} queue_unchanged={queue_unchanged}",
            )

        count, calls, queue_unchanged = setup_case(2, ["failed", "extraction_incomplete", "written"])
        check(
            "max_batches=2 failed + extraction_incomplete -> exactly two attempts",
            count == 2 and calls == ["failed", "extraction_incomplete"] and queue_unchanged,
            f"attempts={count} calls={calls} queue_unchanged={queue_unchanged}",
        )

        count, calls, queue_unchanged = setup_case(0, ["written"])
        check(
            "max_batches=0 performs zero attempts",
            count == 0 and calls == [] and queue_unchanged,
            f"attempts={count} calls={calls} queue_unchanged={queue_unchanged}",
        )
    finally:
        shutil.rmtree(TEMP, ignore_errors=True)

    failed = [name for name, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} PASS")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
