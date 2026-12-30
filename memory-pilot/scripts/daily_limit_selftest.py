"""Isolated regression tests for the UTC-day paid attempt limit (no LLM calls)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types
from pathlib import Path

TEMP = Path(tempfile.mkdtemp(prefix="daily-limit-selftest-"))
STAGE1 = TEMP / "stage1"
CONFIG = STAGE1 / "config.json"
os.environ["MEMORY_STAGE1_ROOT"] = str(TEMP)
os.environ["MEMORY_STAGE1_CONFIG"] = str(CONFIG)
os.environ["MEM0_TELEMETRY"] = "False"

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import hook_write  # noqa: E402
import stage1_common as s1  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f" — {detail}" if detail else ""), flush=True)


class FakeMemory:
    def __init__(self, fail: BaseException | None = None, already: list[dict] | None = None):
        self.fail = fail
        self.already = already or []
        self.add_calls = 0
        self.llm = types.SimpleNamespace(generate_response=lambda *a, **k: '{"memory": []}')

    def get_all(self, *args, **kwargs):
        return {"results": list(self.already)}

    def add(self, *args, **kwargs):
        self.add_calls += 1
        if self.fail is not None:
            raise self.fail
        return {"results": [{"id": "fact-1", "event": "ADD", "memory": "принятое решение"}]}

    def update(self, *args, **kwargs):
        return {"message": "ok"}


CURRENT = {"memory": FakeMemory()}


def setup() -> None:
    STAGE1.mkdir(parents=True, exist_ok=True)
    (STAGE1 / "queue").mkdir(exist_ok=True)
    (STAGE1 / "state").mkdir(exist_ok=True)
    cfg = {
        "enabled": True,
        "scope": "global",
        "store": str(TEMP / "store"),
        "collection": "daily_limit_selftest",
        "agent_id": "daily-limit-selftest",
        "max_messages_per_batch": 8,
        "max_batches_per_run": 1,
        "max_paid_attempts_per_utc_day": 1,
        "general_project_id": "general",
        "projects": {},
        "custom_instructions": "Правила.",
    }
    CONFIG.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    (TEMP / "store").mkdir(exist_ok=True)
    hook_write.memory_for = lambda cfg_obj, cache: CURRENT["memory"]


def reset_daily() -> None:
    path = hook_write.daily_limit_path()
    if path.exists():
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()


def queue(conv: str, count: int = 1) -> Path:
    path = STAGE1 / "queue" / f"{conv}.jsonl"
    rows = [
        {
            "conversation_id": conv,
            "event_index": index,
            "event_id": f"{conv}-{index}",
            "role": "user",
            "ts": "2026-12-30T12:00:00Z",
            "text": "Принято решение X: проверить память.",
            "project_id": "general",
        }
        for index in range(1, count + 1)
    ]
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    return path


def run_main(conv: str) -> int:
    old = sys.argv
    sys.argv = ["hook_write.py", "--conv", conv]
    try:
        return hook_write.main()
    finally:
        sys.argv = old


def daily() -> dict:
    return json.loads(hook_write.daily_limit_path().read_text(encoding="utf-8"))


def main() -> int:
    try:
        setup()
        today = time.strftime("%Y-%m-%d", time.gmtime())
        yesterday = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 86400))

        # first package and immediate repeat
        reset_daily()
        CURRENT["memory"] = FakeMemory()
        queue("conv-first")
        run_main("conv-first")
        first = daily()
        queue("conv-second")
        second_path = STAGE1 / "queue" / "conv-second.jsonl"
        before = second_path.read_bytes()
        run_main("conv-second")
        check(
            "first package reserves exactly one attempt and drains its batch",
            first.get("day") == today and first.get("attempts") == 1
            and not (STAGE1 / "queue" / "conv-first.jsonl").exists()
            and CURRENT["memory"].add_calls == 1,
            f"daily={first} calls={CURRENT['memory'].add_calls}",
        )
        check(
            "second run same UTC day is refused and queue is byte-identical",
            CURRENT["memory"].add_calls == 1 and second_path.read_bytes() == before
            and daily().get("attempts") == 1,
            f"calls={CURRENT['memory'].add_calls} left={len(second_path.read_text(encoding='utf-8').splitlines())}",
        )

        # already_written must not consume the paid reservation
        reset_daily()
        CURRENT["memory"] = FakeMemory(already=[{"id": "already", "event": "ADD", "memory": "old"}])
        queue("conv-already")
        run_main("conv-already")
        check(
            "already_written does not consume a paid attempt",
            not hook_write.daily_limit_path().exists()
            and CURRENT["memory"].add_calls == 0
            and not (STAGE1 / "queue" / "conv-already.jsonl").exists(),
            f"file_exists={hook_write.daily_limit_path().exists()} calls={CURRENT['memory'].add_calls}",
        )

        # timeout/failed keeps queue and consumes the attempt
        reset_daily()
        CURRENT["memory"] = FakeMemory(fail=TimeoutError("timeout"))
        failed_path = queue("conv-timeout")
        failed_before = failed_path.read_bytes()
        run_main("conv-timeout")
        check(
            "failed/timeout keeps queue, records failure and consumes the attempt",
            failed_path.read_bytes() == failed_before
            and daily().get("attempts") == 1
            and CURRENT["memory"].add_calls == 1
            and json.loads((STAGE1 / "state" / "conv-timeout.json").read_text(encoding="utf-8")).get("failures") == 1,
            f"daily={daily()} calls={CURRENT['memory'].add_calls}",
        )
        CURRENT["memory"] = FakeMemory()
        queue("conv-after-timeout")
        after_path = STAGE1 / "queue" / "conv-after-timeout.jsonl"
        after_before = after_path.read_bytes()
        run_main("conv-after-timeout")
        check(
            "next event after failure is refused by the same daily limit",
            CURRENT["memory"].add_calls == 0 and after_path.read_bytes() == after_before
            and daily().get("attempts") == 1,
            f"calls={CURRENT['memory'].add_calls} daily={daily()}",
        )

        # extraction_incomplete also consumes the attempt
        reset_daily()
        CURRENT["memory"] = FakeMemory(fail=s1.ExtractionIncomplete("truncated"))
        incomplete_path = queue("conv-incomplete")
        incomplete_before = incomplete_path.read_bytes()
        run_main("conv-incomplete")
        check(
            "extraction_incomplete keeps queue and consumes the attempt",
            incomplete_path.read_bytes() == incomplete_before
            and daily().get("attempts") == 1
            and json.loads((STAGE1 / "state" / "conv-incomplete.json").read_text(encoding="utf-8")).get("failures") == 1,
            f"daily={daily()}",
        )

        # busy queue is not a paid attempt
        reset_daily()
        CURRENT["memory"] = FakeMemory()
        busy_path = queue("conv-busy")
        busy_before = busy_path.read_bytes()
        with s1.queue_lock("conv-busy") as locked:
            check("test holds conv-busy lock", locked)
            run_main("conv-busy")
        check(
            "busy queue is not a paid attempt and queue is unchanged",
            not hook_write.daily_limit_path().exists()
            and CURRENT["memory"].add_calls == 0
            and busy_path.read_bytes() == busy_before,
            f"file_exists={hook_write.daily_limit_path().exists()} calls={CURRENT['memory'].add_calls}",
        )

        # UTC day rollover resets the counter
        reset_daily()
        hook_write.daily_limit_path().write_text(
            json.dumps({"schema": 1, "day": yesterday, "attempts": 1, "limit": 1}) + "\n",
            encoding="utf-8",
        )
        CURRENT["memory"] = FakeMemory()
        queue("conv-next-day")
        run_main("conv-next-day")
        check(
            "UTC day rollover allows one new paid attempt",
            daily().get("day") == today and daily().get("attempts") == 1
            and CURRENT["memory"].add_calls == 1,
            f"daily={daily()} calls={CURRENT['memory'].add_calls}",
        )

        # corrupt daily state fails closed and is not overwritten/reset
        reset_daily()
        corrupt_path = hook_write.daily_limit_path()
        corrupt_path.write_bytes(b"{corrupt")
        corrupt_hash = hashlib.sha256(corrupt_path.read_bytes()).hexdigest()
        CURRENT["memory"] = FakeMemory()
        corrupt_queue = queue("conv-corrupt")
        corrupt_before = corrupt_queue.read_bytes()
        reserved = hook_write.reserve_daily_attempt(
            json.loads(CONFIG.read_text(encoding="utf-8")), "conv-corrupt", "batch"
        )
        run_main("conv-corrupt")
        check(
            "corrupt daily state fails closed without reset",
            reserved is False
            and corrupt_queue.read_bytes() == corrupt_before
            and hashlib.sha256(corrupt_path.read_bytes()).hexdigest() == corrupt_hash
            and CURRENT["memory"].add_calls == 0,
            f"reserved={reserved} calls={CURRENT['memory'].add_calls}",
        )

        # unavailable daily state (a directory) fails closed
        reset_daily()
        directory_path = hook_write.daily_limit_path()
        directory_path.mkdir()
        CURRENT["memory"] = FakeMemory()
        unavailable_queue = queue("conv-unavailable")
        unavailable_before = unavailable_queue.read_bytes()
        reserved = hook_write.reserve_daily_attempt(
            json.loads(CONFIG.read_text(encoding="utf-8")), "conv-unavailable", "batch"
        )
        run_main("conv-unavailable")
        check(
            "unavailable daily state fails closed and queue stays unchanged",
            reserved is False
            and unavailable_queue.read_bytes() == unavailable_before
            and CURRENT["memory"].add_calls == 0,
            f"reserved={reserved} calls={CURRENT['memory'].add_calls}",
        )
        directory_path.rmdir()

        # simultaneous processes under the existing store_lock
        reset_daily()
        code = (
            "import json, sys\n"
            f"sys.path.insert(0, {str(SCRIPTS)!r})\n"
            "import stage1_common as s1, hook_write\n"
            f"cfg=json.loads(open({str(CONFIG)!r}, encoding='utf-8').read())\n"
            "res=False\n"
            "ctx=s1.store_lock(cfg['store'], wait=10)\n"
            "got=ctx.__enter__()\n"
            "try:\n"
            "    res=bool(got and hook_write.reserve_daily_attempt(cfg, 'race', 'batch'))\n"
            "finally:\n"
            "    ctx.__exit__(None, None, None)\n"
            "print(json.dumps({'reserved': res}))\n"
        )
        env = {**os.environ}
        procs = [
            subprocess.Popen(
                [str(Path(sys.executable)), "-c", code],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            for _ in range(8)
        ]
        outcomes = []
        errors = []
        for proc in procs:
            out, err = proc.communicate(timeout=30)
            if proc.returncode != 0:
                errors.append(err[-300:])
            else:
                try:
                    outcomes.append(json.loads(out.strip().splitlines()[-1])["reserved"])
                except Exception as exc:
                    errors.append(f"{type(exc).__name__}: {out[-200:]}")
        check(
            "eight simultaneous processes reserve exactly one attempt",
            not errors and outcomes.count(True) == 1 and outcomes.count(False) == 7
            and daily().get("attempts") == 1,
            f"outcomes={outcomes} errors={errors} daily={daily() if hook_write.daily_limit_path().exists() else None}",
        )
    finally:
        shutil.rmtree(TEMP, ignore_errors=True)

    failed = [name for name, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} PASS")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
