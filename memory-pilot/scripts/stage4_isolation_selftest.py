"""Isolated self-tests for stage 4 memory isolation and lock handling.

Uses a temporary store, SQLite DB and Qdrant folder. It never opens the live
stage1 or M2 stores and never performs a real LLM call (test D replaces the
extraction response with an in-process stub). Set MEMORY_TEST_MODELS to a local
fastembed cache; the default live model cache is read-only.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import traceback
from pathlib import Path

ROOT = Path(
    os.environ.get(
        "STAGE4_TEST_ROOT",
        tempfile.mkdtemp(prefix="memory-stage4-selftest-"),
    )
).resolve()
MODELS = Path(
    os.environ.get("FASTEMBED_CACHE_PATH") or "/projects/memory-pilot/store/models"
)
os.environ["MEMORY_STAGE1_ROOT"] = str(ROOT)
os.environ["MEMORY_STAGE1_CONFIG"] = str(ROOT / "stage1" / "config.json")
os.environ["MEMORY_M2_ROOT"] = str(ROOT / "m2")
os.environ["MEM0_DIR"] = str(ROOT / "mem0_home")
os.environ["MEM0_TELEMETRY"] = "False"
os.environ.setdefault("FASTEMBED_CACHE_PATH", str(MODELS))

import sys

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import stage1_common as s1  # noqa: E402
import hook_write  # noqa: E402

COLLECTION = "stage4_selftest_memories"
AGENT_ID = "stage4-selftest"
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f" — {detail}" if detail else ""), flush=True)


def setup() -> dict:
    for path in (ROOT / "stage1", ROOT / "m2"):
        path.mkdir(parents=True, exist_ok=True)
    store = ROOT / "stage4_store"
    store.mkdir(parents=True, exist_ok=True)
    cfg = {
        "enabled": True,
        "scope": "global",
        "store": str(store),
        "collection": COLLECTION,
        "agent_id": AGENT_ID,
        "max_paid_attempts_per_utc_day": 1000,
        "general_project_id": "general",
        "projects": {
            "/projects/openhands-agent": {"project_id": "openhands-agent", "recall": True},
            "/projects/video-studio": {"project_id": "video-studio", "recall": True},
        },
        "recall_include_general": False,
        "custom_instructions": "BASE_INSTRUCTION",
    }
    (ROOT / "stage1" / "config.json").write_text(
        json.dumps(cfg, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    return cfg


def build(cfg: dict):
    return s1.build_memory(cfg, with_llm=True)


def fact_ids(result):
    return [r.get("project_id") for r in result]


def add(mem, project_id: str, text: str):
    return mem.add(
        [{"role": "user", "content": text}],
        agent_id=AGENT_ID,
        metadata={"project_id": project_id, "scope": "general" if project_id == "general" else "project"},
        infer=False,
    )


def search(mem, query: str, project_filter):
    return mem.search(
        query,
        top_k=10,
        threshold=0.0,
        filters={"agent_id": AGENT_ID, "project_id": project_filter},
    ).get("results", [])


def test_a(cfg: dict) -> None:
    mem = None
    reopened = None
    try:
        mem = build(cfg)
        add(mem, "A", "Проект A: маркер ALPHA-A-7711.")
        add(mem, "B", "Проект B: маркер BETA-B-8822.")
        add(mem, "general", "Общее знание: формат даты ISO 8601.")
        count = mem.vector_store.client.count(COLLECTION, exact=True).count
        check("A1 single Memory stores three project-tagged records", count == 3, f"count={count}")

        try:
            second = build(cfg)
            s1.close_memory(second)
            second_failed = False
        except Exception as exc:
            second_failed = "already accessed" in f"{type(exc).__name__}: {exc}"
        check("A2 second embedded Memory on the same path is refused", second_failed)

        s1.close_memory(mem)
        mem = None
        reopened = build(cfg)
        after = reopened.vector_store.client.count(COLLECTION, exact=True).count
        check("A3 close_memory releases the lock and records persist", after == 3, f"count={after}")
    except Exception as exc:
        check("A test completes", False, f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}")
    finally:
        s1.close_memory(mem)
        s1.close_memory(reopened)


def test_b(cfg: dict) -> None:
    mem = None
    try:
        cfg_b = {**cfg, "collection": "stage4_selftest_b_memories"}
        mem = build(cfg_b)
        add(mem, "A", "Проект A: маркер ALPHA-A-7711, только для A.")
        add(mem, "B", "Проект B: маркер BETA-B-8822, только для B.")
        add(mem, "general", "Общее знание: формат даты в отчётах — ISO 8601.")

        a = [r.get("metadata", {}).get("project_id") for r in search(mem, "маркер тестового объекта", "A")]
        b = [r.get("metadata", {}).get("project_id") for r in search(mem, "маркер тестового объекта", "B")]
        g = [r.get("metadata", {}).get("project_id") for r in search(mem, "формат даты в отчётах", "general")]
        unknown = search(mem, "маркер тестового объекта", "UNKNOWN-PROJECT")
        ag = sorted(
            r.get("metadata", {}).get("project_id")
            for r in search(mem, "маркер тестового объекта", {"in": ["A", "general"]})
        )
        check("B1 project A sees only A", a == ["A"], f"{a}")
        check("B2 project B sees only B", b == ["B"], f"{b}")
        check("B3 general is selectable explicitly", g == ["general"], f"{g}")
        check("B4 unknown project gets no project facts", unknown == [], f"{len(unknown)} hits")
        check("B5 explicit A+general combination works", ag == ["A", "general"], f"{ag}")
        check(
            "B6 existing general guard excludes project-scoped metadata",
            not s1.general_fact_allowed(
                cfg,
                {"project_id": "A", "project_path": "/projects/a", "scope": "project"},
                "маркер A",
                current_project="video-studio",
            ),
        )
        check(
            "B7 existing general guard hides another known project name",
            not s1.general_fact_allowed(
                cfg,
                {"project_id": "general", "scope": "general"},
                "Старое поручение проекта video-studio",
                current_project="openhands-agent",
            ),
        )
    except Exception as exc:
        check("B test completes", False, f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}")
    finally:
        s1.close_memory(mem)


def test_c(cfg: dict) -> None:
    unknown = ROOT / "unknown-workdir-abc123"
    unknown.mkdir(parents=True, exist_ok=True)
    cases = [
        ("C1 root /projects is not a project", "/projects", None),
        ("C2 mapped openhands-agent", "/projects/openhands-agent", "openhands-agent"),
        ("C3 mapped video-studio", "/projects/video-studio", "video-studio"),
        (
            "C4 Canvas hash workspace stays unknown",
            "/home/openhands/workspace/project/0648be53aed445569956836d488008ef",
            None,
        ),
        ("C5 arbitrary workdir is not guessed", str(unknown), None),
    ]
    for label, path, expected in cases:
        got = s1.resolve_context(cfg, working_dir=path).get("project_id")
        check(label, got == expected, f"got={got!r} expected={expected!r}")


def test_d(cfg: dict) -> None:
    mem = None
    captured = []
    try:
        mem = build(cfg)
        mem.config.custom_instructions = "BASE_INSTRUCTION"

        def stub(messages, response_format=None, tools=None, tool_choice="auto", **kwargs):
            user = "\n".join(m.get("content", "") for m in messages if m.get("role") == "user")
            captured.append(user)
            return '{"memory": []}'

        mem.llm.generate_response = stub
        for project, instruction in (("A", "PROMPT_A_ONLY"), ("B", "PROMPT_B_ONLY")):
            mem.add(
                [{"role": "user", "content": f"сообщение проекта {project}"}],
                agent_id=AGENT_ID,
                metadata={"project_id": project, "scope": "project"},
                infer=True,
                prompt=instruction,
            )
        check("D1 one Memory performs two infer calls", len(captured) == 2, f"calls={len(captured)}")
        check(
            "D2 each call receives its own project prompt",
            len(captured) == 2
            and "PROMPT_A_ONLY" in captured[0]
            and "PROMPT_B_ONLY" not in captured[0]
            and "PROMPT_B_ONLY" in captured[1]
            and "PROMPT_A_ONLY" not in captured[1],
        )
        check("D3 prompt overrides instance base instructions", all("BASE_INSTRUCTION" not in x for x in captured))
        source = (
            Path("/projects/memory-pilot/venv/lib/python3.13/site-packages/mem0/memory/main.py")
            if Path("/projects/memory-pilot/venv/lib/python3.13/site-packages/mem0/memory/main.py").exists()
            else None
        )
        check(
            "D4 installed mem0 2.2.1 source contains prompt override branch",
            bool(source)
            and "custom_instr = prompt or self.custom_instructions" in source.read_text(encoding="utf-8"),
        )
    except Exception as exc:
        check("D test completes", False, f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}")
    finally:
        s1.close_memory(mem)


def test_e(cfg: dict) -> None:
    """General layer: unknown Canvas workspace never stores operational assignments."""
    mem = None
    try:
        canvas = "/home/openhands/workspace/project/0648be53aed445569956836d488008ef"
        cfg_e = {
            **cfg,
            "collection": "stage4_selftest_general_memories",
            "custom_instructions": "Правила: сохраняй решения, ограничения, настройки, а также незавершённые задачи.",
        }
        ctx = s1.resolve_context(cfg_e, working_dir=canvas)
        spec = hook_write.spec_for(cfg_e, {"project_id": "general", "project_path": canvas})
        check(
            "E1 unknown Canvas workspace maps to general, not a guessed project",
            ctx.get("project_id") is None
            and spec.get("project_id") == "general"
            and spec.get("project_path") is None
            and spec.get("general") is True,
            f"ctx={ctx.get('project_id')!r} spec={spec.get('project_id')!r}/{spec.get('project_path')!r}",
        )

        prompt = hook_write.instructions_for(cfg_e, spec)
        check(
            "E2 general extraction prompt excludes operational assignments",
            "НЕ сохраняй оперативные поручения" in prompt
            and "незавершённые задачи" not in prompt,
            prompt[-260:],
        )

        mem = build(cfg_e)

        def stub(*args, **kwargs):
            return json.dumps(
                {
                    "memory": [
                        {
                            "id": "0",
                            "text": "Открытая задача (2026-12-30, проект video-studio): пользователь поручил смонтировать ролик.",
                            "attributed_to": "user",
                        },
                        {
                            "id": "1",
                            "text": "Ограничение: рабочий каталог /tmp не сохраняется после пересоздания контейнера.",
                            "attributed_to": "user",
                        },
                        {
                            "id": "2",
                            "text": "Пользователь попросил подготовить контактный лист к пятнице.",
                            "attributed_to": "user",
                        },
                    ]
                },
                ensure_ascii=False,
            )

        mem.llm.generate_response = stub
        conv = "stage4-general-unknown-canvas"
        s1.QUEUE_DIR.mkdir(parents=True, exist_ok=True)
        record = {
            "conversation_id": conv,
            "event_index": 1,
            "event_id": "stage4-e-1",
            "role": "user",
            "ts": "2026-12-30T12:00:00",
            "text": "Пользователь поручил смонтировать ролик и сообщил ограничение про /tmp.",
            "project_id": "general",
        }
        (s1.QUEUE_DIR / f"{conv}.jsonl").write_text(
            json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        outcome = hook_write.process_conversation(conv, cfg_e, {"__memory__": mem})
        facts = mem.get_all(
            filters={"agent_id": cfg_e["agent_id"], "project_id": "general"}, top_k=20
        ).get("results") or []
        texts = [str(f.get("memory") or "") for f in facts]
        operational = [t for t in texts if s1.is_operational_assignment(t)]
        durable = [t for t in texts if "/tmp" in t]
        check(
            "E3 operational assignments are not stored, durable knowledge remains",
            outcome.get("status") == "written"
            and not operational
            and bool(durable),
            f"status={outcome.get('status')} facts={len(texts)} operational={operational} durable={len(durable)}",
        )
        check(
            "E4 response filter is removed after the general add",
            mem.llm.generate_response is stub,
        )
    except Exception as exc:
        check("E test completes", False, f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}")
    finally:
        s1.close_memory(mem)


def test_f(cfg: dict) -> None:
    """Reject malformed/unexpected general extraction responses and retry safely."""
    mem = None
    original_check = s1.is_operational_assignment
    try:
        cfg_f = {
            **cfg,
            "collection": "stage4_selftest_general_reject_memories",
            "custom_instructions": "Правила: сохраняй ограничения, настройки и предпочтения.",
        }
        mem = build(cfg_f)
        holder = {"raw": ""}

        def stub(*args, **kwargs):
            return holder["raw"]

        mem.llm.generate_response = stub

        def enqueue(conv: str, count: int = 2):
            records = [
                {
                    "conversation_id": conv,
                    "event_index": i + 1,
                    "event_id": f"{conv}-{i + 1}",
                    "role": "user",
                    "ts": "2026-12-30T12:00:00",
                    "text": f"Сообщение {i + 1}: ограничение рабочего каталога /tmp.",
                    "project_id": "general",
                }
                for i in range(count)
            ]
            s1.rewrite_queue(conv, records)
            return records

        def general_facts():
            return mem.get_all(
                filters={"agent_id": cfg_f["agent_id"], "project_id": "general"},
                top_k=20,
            ).get("results") or []

        def write_log() -> str:
            path = s1.LOG_DIR / "stage1_write.log"
            return path.read_text(encoding="utf-8") if path.exists() else ""

        malformed = "stage4-general-malformed-json"
        malformed_records = enqueue(malformed)
        holder["raw"] = '{"memory": [{"text": "SECRET-RAW-MALFORMED"}'
        out_bad = hook_write.process_conversation(malformed, cfg_f, {"__memory__": mem})
        log_text = write_log()
        check(
            "F1 damaged JSON is rejected, queue kept and no fact stored",
            out_bad.get("status") == "extraction_incomplete"
            and s1.read_queue(malformed) == malformed_records
            and general_facts() == []
            and "general extraction rejected: response is not valid JSON" in log_text
            and "SECRET-RAW-MALFORMED" not in log_text,
            f"status={out_bad.get('status')} queued={len(s1.read_queue(malformed))} facts={len(general_facts())}",
        )

        unexpected = "stage4-general-unexpected-structure"
        unexpected_records = enqueue(unexpected)
        holder["raw"] = '{"memory": {"text": "SECRET-RAW-UNEXPECTED"}}'
        out_unexpected = hook_write.process_conversation(unexpected, cfg_f, {"__memory__": mem})
        log_text = write_log()
        check(
            "F2 unexpected response structure is rejected, queue kept, no fact stored",
            out_unexpected.get("status") == "extraction_incomplete"
            and s1.read_queue(unexpected) == unexpected_records
            and general_facts() == []
            and "response has unexpected structure" in log_text
            and "SECRET-RAW-UNEXPECTED" not in log_text,
            f"status={out_unexpected.get('status')} queued={len(s1.read_queue(unexpected))} facts={len(general_facts())}",
        )

        def boom(text):
            raise RuntimeError("SECRET-CHECK-BOOM")

        s1.is_operational_assignment = boom
        check_conv = "stage4-general-check-error"
        check_records = enqueue(check_conv)
        holder["raw"] = '{"memory": [{"text": "SECRET-RAW-CHECK"}]}'
        out_check = hook_write.process_conversation(check_conv, cfg_f, {"__memory__": mem})
        s1.is_operational_assignment = original_check
        log_text = write_log()
        check(
            "F3 check error is rejected safely, queue kept and filter restored",
            out_check.get("status") == "extraction_incomplete"
            and s1.read_queue(check_conv) == check_records
            and general_facts() == []
            and "general extraction check failed (RuntimeError)" in log_text
            and "SECRET-CHECK-BOOM" not in log_text
            and "SECRET-RAW-CHECK" not in log_text
            and mem.llm.generate_response is stub,
            f"status={out_check.get('status')} queued={len(s1.read_queue(check_conv))} facts={len(general_facts())}",
        )

        holder["raw"] = json.dumps(
            {
                "memory": [
                    {
                        "id": "0",
                        "text": "Ограничение: формат отчётов — ISO 8601.",
                        "attributed_to": "user",
                    }
                ]
            },
            ensure_ascii=False,
        )
        out_retry = hook_write.process_conversation(malformed, cfg_f, {"__memory__": mem})
        retry_facts = general_facts()
        state = s1.read_state(malformed)
        out_again = hook_write.process_conversation(malformed, cfg_f, {"__memory__": mem})
        check(
            "F4 retry after rejection writes durable fact once and empties queue",
            out_retry.get("status") == "written"
            and s1.read_queue(malformed) == []
            and len(retry_facts) == 1
            and "ISO 8601" in str(retry_facts[0].get("memory") or "")
            and int(state.get("written_total", 0)) == len(malformed_records)
            and out_again.get("status") == "no_data"
            and len(general_facts()) == 1,
            f"status={out_retry.get('status')} queued={len(s1.read_queue(malformed))} facts={len(retry_facts)} written_total={state.get('written_total')}",
        )
    except Exception as exc:
        check("F test completes", False, f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}")
    finally:
        s1.is_operational_assignment = original_check
        s1.close_memory(mem)


def main() -> int:
    cfg = setup()
    print(f"root: {ROOT}\nmodels: {MODELS}")
    test_a(cfg)
    test_b(cfg)
    test_c(cfg)
    test_d(cfg)
    test_e(cfg)
    test_f(cfg)
    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        print("FAILED: " + "; ".join(failed))
    if not os.environ.get("STAGE4_KEEP"):
        shutil.rmtree(ROOT, ignore_errors=True)
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
