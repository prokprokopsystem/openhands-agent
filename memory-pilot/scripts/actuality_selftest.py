"""Offline self-tests for the memory-actuality mechanism (read-time only).

Every check uses a temporary root, store, queue and canonical document, so the
live memory is never read for writing and never modified. The recall hook runs
as a subprocess with the same stdin JSON the SDK sends.

Usage: /projects/memory-pilot/venv/bin/python scripts/actuality_selftest.py
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

VENV = Path(os.environ.get("MEMORY_PILOT_VENV", "/projects/memory-pilot/venv/bin/python"))
SCRIPTS = Path(__file__).resolve().parent
MEMORY_PILOT = SCRIPTS.parent
ROOT = Path(os.environ.get("MEMORY_ACTUALITY_ROOT", str(MEMORY_PILOT / "stage1" / "selftest-actuality")))
STAGE1 = ROOT / "stage1"
CFG_PATH = STAGE1 / "config.json"
STORE = STAGE1 / "store"
DOC_PATH = ROOT / "Решения.md"
CONV_ROOT = ROOT / "conversations"
PROJECT_DIR = ROOT / "projects" / "act-test"
LIVE_MODELS = Path(os.environ.get("FASTEMBED_CACHE_PATH", "/projects/memory-pilot/store/models"))
AGENT_ID = "actuality-selftest"
COLLECTION = "actuality_memories"
CONV_ID = "11111111-2222-3333-4444-555555555555"

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ""), flush=True)


def env() -> dict:
    return {
        **os.environ,
        "MEMORY_STAGE1_ROOT": str(ROOT),
        "MEMORY_STAGE1_CONFIG": str(CFG_PATH),
        "FASTEMBED_CACHE_PATH": str(LIVE_MODELS),
        "MEMORY_M2_ROOT": str(ROOT / "m2"),
    }


def setup() -> None:
    if ROOT.exists():
        shutil.rmtree(ROOT)
    for path in (STAGE1, STORE, CONV_ROOT, PROJECT_DIR, STAGE1 / "queue", STAGE1 / "state"):
        path.mkdir(parents=True, exist_ok=True)

    live = json.loads((MEMORY_PILOT / "stage1" / "config.json").read_text(encoding="utf-8"))
    live.update(
        {
            "store": str(STORE),
            "collection": COLLECTION,
            "agent_id": AGENT_ID,
            "conversations_root": str(CONV_ROOT),
            "project_roots": [str(ROOT / "projects")],
            "ephemeral_roots": [str(ROOT / "scratch")],
            "recall_fetch_per_project": 10,
            "audit_log": str(STAGE1 / "writes.jsonl"),
        }
    )
    live["projects"] = {
        str(PROJECT_DIR): {
            "project_id": "ACT-TEST",
            "canonical_doc": str(DOC_PATH),
            "recall": True,
        }
    }
    CFG_PATH.write_text(json.dumps(live, ensure_ascii=False, indent=1), encoding="utf-8")

    DOC_PATH.write_text(
        "\n".join(
            [
                "# Решения проекта ACT-TEST",
                "",
                "Дата пересмотра: 2026-12-06",
                "",
                "## K1 — питание насоса P1",
                "Статус: действует",
                "",
                "## K2 — прежняя схема питания",
                "Статус: отменено (заменено на K1)",
                "",
            ]
        ),
        encoding="utf-8",
    )

    # One pending conversation with two events: exercises the queue metric.
    queue = STAGE1 / "queue" / "abcdef012345.jsonl"
    queue.write_text(
        "".join(
            json.dumps(
                {
                    "conversation_id": CONV_ID,
                    "event_index": index,
                    "event_id": str(uuid.uuid4()),
                    "role": "user",
                    "ts": "2026-12-06T10:00:00",
                    "text": f"необработанная реплика {index}",
                    "project_id": "ACT-TEST",
                    "project_path": str(PROJECT_DIR),
                },
                ensure_ascii=False,
            )
            + "\n"
            for index in (1, 2)
        ),
        encoding="utf-8",
    )
    (STAGE1 / "queue" / "abcdef012345.lock").write_text("", encoding="utf-8")
    (STAGE1 / "writes.jsonl").write_text(
        json.dumps(
            {
                "conversation": "fedcba987654",
                "status": "written",
                "facts": 2,
                "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )


sys.path.insert(0, str(SCRIPTS))
os.environ.update(env())

import stage1_common as s1  # noqa: E402

LEGACY_FACT = "Принятое решение K1: катушка пускателя питается от выхода Q0.1, старая запись без project_path."

FACTS = [
    ("Принятое решение K1: насос P1 питается от выхода Q0.1 через реле K7.", {}),
    ("Принятое решение K2: насос P1 питается от реле K9 без пускателя.", {}),
    ("Старый вариант: насос P1 подключался к выходу Q0.2 напрямую.", {"expiration_date": "2020-01-01"}),
    ("Насос P1 управлялся вручную оператором.", {"superseded_by": "deadbeef0123"}),
    ("Датчик уровня LS1 подключён к входу X0.5, калибровка выполнена.", {}),
    ("Датчик уровня LS1 подключён к входу X0.5, калибровка проведена.", {}),
    ("Автоматическая запись фактов в память работает стабильно.", {}),
    ("Автоматическая запись фактов в память не работает стабильно.", {}),
    ("Шкаф автоматики расположен в цехе номер три.", {}),
]


def write_facts() -> None:
    mem = s1.build_memory(s1.load_config(), with_llm=False)
    for index, (text, extra) in enumerate(FACTS):
        meta = {
            "project_id": "ACT-TEST",
            "scope": "project",
            "project_path": str(PROJECT_DIR),
            "observation_date": "2026-12-06",
            "source": f"conversation:{CONV_ID}",
            "source_conversation": CONV_ID,
            "batch_id": f"actuality-{index}",
            "stage": "stage1-auto",
        }
        meta.update(extra)
        mem.add([{"role": "user", "content": text}], agent_id=AGENT_ID, metadata=meta, infer=False)
    # A fact written before 6 December has project_id but no project_path; it
    # still belongs to the project and must be judged by the project document.
    mem.add(
        [{"role": "user", "content": LEGACY_FACT}],
        agent_id=AGENT_ID,
        metadata={
            "project_id": "ACT-TEST",
            "scope": "project",
            "project_path": "",
            "observation_date": "2026-12-05",
            "source": f"conversation:{CONV_ID}",
            "source_conversation": CONV_ID,
            "batch_id": "actuality-legacy",
            "stage": "stage1-auto",
        },
        infer=False,
    )
    s1.close_memory(mem)
    mem = None
    s1.release_store()


def run_hook(script: str, payload: dict, extra: list[str] | None = None) -> tuple[int, str, str]:
    proc = subprocess.run(
        [str(VENV), str(SCRIPTS / script)] + (extra or []),
        input=json.dumps(payload, ensure_ascii=False),
        text=True,
        capture_output=True,
        cwd=str(PROJECT_DIR),
        env=env(),
        timeout=300,
    )
    return proc.returncode, proc.stdout, proc.stderr


def recall(message: str) -> str:
    rc, out, err = run_hook(
        "hook_recall.py",
        {
            "event_type": "UserPromptSubmit",
            "session_id": "actuality-selftest",
            "working_dir": str(PROJECT_DIR),
            "message": message,
        },
    )
    if rc != 0:
        return f"__RC_{rc}__ {err[-400:]}"
    try:
        return json.loads(out).get("additionalContext", "")
    except Exception:
        return f"__BAD_JSON__ {out[:400]}"


def test_classification() -> None:
    info = s1.doc_facts(str(DOC_PATH))
    active = s1.classify_fact(
        {"memory": "Принятое решение K1: насос P1 от Q0.1.", "metadata": {}}, info
    )
    cancelled = s1.classify_fact(
        {"memory": "Принятое решение K2: насос P1 от реле K9.", "metadata": {}}, info
    )
    expired = s1.classify_fact(
        {
            "memory": "Старый вариант K1: насос P1 от Q0.2.",
            "metadata": {"expiration_date": "2020-01-01"},
        },
        info,
    )
    missing_doc = s1.classify_fact(
        {"memory": "Принятое решение K1.", "metadata": {}}, {"ok": False, "reason": "no_project_document"}
    )
    check(
        "T1a classify: decision in force is active",
        active["state"] == "active" and "K1 — действует" in active["reason"],
        json.dumps(active, ensure_ascii=False)[:160],
    )
    check(
        "T1b classify: cancelled decision is history",
        cancelled["state"] == "history" and "отменено" in cancelled["reason"],
        json.dumps(cancelled, ensure_ascii=False)[:160],
    )
    check("T1c classify: expired fact is history", expired["state"] == "history", expired["reason"])
    check(
        "T1d classify: missing document never confirms",
        missing_doc["state"] == "unconfirmed",
        missing_doc["reason"],
    )


def entry(text: str, score: float = 0.5, state: str = "unconfirmed") -> dict:
    return {
        "project_id": "ACT-TEST",
        "body": text,
        "score": score,
        "cls": {"state": state, "reason": "", "doc_statuses": {}, "ids": []},
        "dupes": [],
    }


def test_grouping_unit() -> None:
    yes = s1.contradicts(
        "Автоматическая запись фактов в память работает стабильно.",
        "Автоматическая запись фактов в память не работает стабильно.",
    )
    no = s1.contradicts("Насос P1 питается от Q0.1.", "Датчик LS1 подключён к X0.5.")
    check("T2a contradiction: negation pair detected", yes, f"contradicts={yes}")
    check("T2b contradiction: unrelated facts not flagged", not no, f"contradicts={no}")

    first = entry("Датчик уровня LS1 подключён к входу X0.5, калибровка выполнена.", 0.9)
    second = entry("Датчик уровня LS1 подключён к входу X0.5, калибровка проведена.", 0.8)
    kept, groups, _ = s1.group_for_context([first, second], 0.75, 0.75)
    check(
        "T2c dedup: near-identical facts collapse to one fragment",
        len(kept) == 1 and len(kept[0]["dupes"]) == 1 and not groups,
        f"kept={len(kept)} dupes={len(kept[0]['dupes']) if kept else 0}",
    )
    check(
        "T2d dedup: the collapsed duplicate still exists as a separate record",
        first in kept[0]["dupes"] or second in kept[0]["dupes"],
        "duplicate kept in its own entry",
    )

    left = entry("Автоматическая запись фактов в память работает стабильно.", 0.9)
    right = entry("Автоматическая запись фактов в память не работает стабильно.", 0.8)
    kept, groups, _ = s1.group_for_context([left, right], 0.75, 0.75)
    check(
        "T2e contradiction: unresolved pair is neither active nor merged",
        not kept and len(groups) == 1 and len(groups[0]) == 2,
        f"kept={len(kept)} groups={len(groups)}",
    )

    confirmed = entry("Принятое решение K1: насос P1 питается от Q0.1.", 0.9, state="active")
    denied = entry("Принятое решение K1: насос P1 не питается от Q0.1.", 0.8)
    kept, groups, history = s1.group_for_context([confirmed, denied], 0.75, 0.75)
    check(
        "T2f contradiction: a doc-confirmed fact wins, the other becomes history",
        len(kept) == 1 and kept[0] is confirmed and not groups and history == [denied],
        f"kept={len(kept)} groups={len(groups)} history={len(history)}",
    )


def test_recall(context: str) -> None:
    lines = context.splitlines()
    active_lines = [line for line in lines if line.startswith("- ") and "история" not in line]
    check(
        "T3a recall: canonical document named with priority",
        "Канонический документ" in context and "2026-12-06" in context and "действует документ" in context,
        context.splitlines()[0][:160] if context else "",
    )
    check(
        "T3b recall: active decision shown with live document status",
        "K1 — действует" in context and "питается от выхода Q0.1" in context,
        str([line[:90] for line in active_lines[:2]]),
    )
    check(
        "T3c recall: fact cancelled by the document is not active",
        "от реле K9" not in context and any("история" in line and "K2 — отменено" in line for line in lines),
        str([line[:110] for line in lines if "история" in line]),
    )
    check(
        "T3d recall: expired fact is not active",
        "Q0.2" not in context,
        "expired text absent" if "Q0.2" not in context else "expired text leaked",
    )
    check(
        "T3e recall: superseded fact is not active",
        "вручную оператором" not in context,
        "superseded text absent" if "вручную оператором" not in context else "superseded text leaked",
    )


def test_conflict_and_dedup(context: str) -> None:
    check(
        "T4a recall: unresolved contradiction is labelled explicitly",
        "ПРОТИВОРЕЧИЕ" in context
        and "работает стабильно" in context
        and "не работает стабильно" in context,
        str([line[:120] for line in context.splitlines() if "ПРОТИВОРЕЧИЕ" in line]),
    )
    check(
        "T4c recall: legacy fact without project_path is judged by the project document",
        "катушка пускателя питается" in context and "общий факт, вне проекта" not in context.split("катушка пускателя")[1][:200],
        str([line[:110] for line in context.splitlines() if "противоречат" not in line][:3]),
    )
    check(
        "T4b recall: duplicate wording is never shown twice",
        context.count("калибровка выполнена") <= 1 and context.count("калибровка проведена") <= 1,
        f"выполнена={context.count('калибровка выполнена')} проведена={context.count('калибровка проведена')}",
    )


def test_no_deletion(before: int) -> None:
    mem = s1.build_memory(s1.load_config(), with_llm=False)
    after = mem.vector_store.client.count(COLLECTION, exact=True).count
    s1.close_memory(mem)
    mem = None
    s1.release_store()
    check("T5 no deletion: recall did not change the store", after == before, f"{before} -> {after}")


def test_health() -> None:
    rc, out, err = run_hook("memory_health.py", {}, extra=["--json"])
    try:
        data = json.loads(out.strip().splitlines()[-1])
    except Exception:
        check("T6a health: JSON output", False, f"rc={rc} out={out[:200]!r} err={err[-200:]!r}")
        return
    facts = data.get("facts") or {}
    queue = data.get("queue") or {}
    store = data.get("store") or {}
    check(
        "T6a health: fact count reported",
        facts.get("ok") and facts.get("facts_total") == len(FACTS) + 1,
        f"facts_total={facts.get('facts_total')} by_project={facts.get('by_project')}",
    )
    check(
        "T6b health: unprocessed events reported",
        queue.get("ok") and queue.get("events") == 2 and queue.get("conversations") == 1,
        json.dumps(queue, ensure_ascii=False)[:160],
    )
    check(
        "T6c health: store size reported",
        store.get("ok") and store.get("data_mb", 0) > 0,
        json.dumps(store, ensure_ascii=False)[:160],
    )
    check("T6d health: no alert with current thresholds", rc == 0 and data.get("ok") is True, f"rc={rc} alerts={data.get('alerts')}")

    cfg = json.loads(CFG_PATH.read_text(encoding="utf-8"))
    cfg["health_max_pending_events"] = 1
    CFG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), encoding="utf-8")
    rc2, out2, _ = run_hook("memory_health.py", {}, extra=["--json"])
    try:
        data2 = json.loads(out2.strip().splitlines()[-1])
    except Exception:
        data2 = {}
    check(
        "T6e health: queue threshold raises an alert",
        rc2 == 1 and any("очереди" in a for a in data2.get("alerts", [])),
        f"rc={rc2} alerts={data2.get('alerts')}",
    )
    cfg["health_max_pending_events"] = 40
    CFG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), encoding="utf-8")


def main() -> int:
    print(f"root: {ROOT}")
    setup()
    test_classification()
    test_grouping_unit()
    write_facts()

    mem = s1.build_memory(s1.load_config(), with_llm=False)
    before = mem.vector_store.client.count(COLLECTION, exact=True).count
    s1.close_memory(mem)
    mem = None
    s1.release_store()
    check("T0 setup: all test facts written", before == len(FACTS) + 1, f"count={before}")

    context = recall("насос P1, датчик LS1 и автоматическая запись фактов в память")
    if context.startswith("__"):
        check("T3 recall: hook produced context", False, context[:300])
    else:
        test_recall(context)
        test_conflict_and_dedup(context)
    test_no_deletion(before)
    test_health()

    failed = [name for name, ok, _ in RESULTS if not ok]
    print()
    print(f"{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        print("FAILED: " + "; ".join(failed))
    (ROOT / "result.json").write_text(
        json.dumps(
            [{"check": n, "ok": ok, "detail": d} for n, ok, d in RESULTS],
            ensure_ascii=False,
            indent=1,
        ),
        encoding="utf-8",
    )
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
