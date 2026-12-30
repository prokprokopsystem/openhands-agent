"""SessionStart / SessionEnd hook: one batched Mem0 write per pending chunk.

Why these two events:
  * SessionStart fires when a conversation is constructed, i.e. *before* the
    first user message of the new chat. Flushing there guarantees that facts
    from a chat that was closed or killed are written before the new chat asks
    its first question, so recall can see them immediately.
  * SessionEnd flushes the conversation that is closing.

The hook never asks the user anything and never blocks: it exits 0 on every
path, and on any exception the queue keeps the messages, so the next event
retries them. A batch is idempotent through ``batch_id`` written into the
record metadata: if a crash happens after ``add()`` but before the queue is
trimmed, the retry finds the batch in the store and skips the duplicate write.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import stage1_common as s1  # noqa: E402

HOOK = "write"


def batch_messages(records: list[dict[str, Any]]) -> list[dict[str, str]]:
    """mem0 2.2.1 accepts list[dict] and drops bare strings inside a list."""
    return [
        {
            "role": "user" if record.get("role") == "user" else "assistant",
            "content": record.get("text", ""),
        }
        for record in records
    ]


def spec_for(cfg: dict[str, Any], record: dict[str, Any]) -> dict[str, Any]:
    """Resolve the write target from what capture recorded, not from a whitelist.

    The canonical document is re-checked here (not taken from the queue) so a
    document that appeared since capture is picked up, and a deleted one stops
    confirming decisions.
    """
    general = s1.general_id(cfg)
    project_id = general
    project_path = None
    path_text = record.get("project_path")
    doc = None
    if path_text:
        try:
            path = Path(path_text).resolve()
        except Exception:
            path = None
        if path is not None and path.is_dir():
            spec = s1.explicit_spec(cfg, path)
            if spec is not None:
                project_id = spec.get("project_id") or general
                project_path = str(path)
                doc = spec.get("canonical_doc") or s1.find_doc(cfg, path)
    if project_path is None:
        for spec in (cfg.get("projects") or {}).values():
            if str(spec.get("project_id") or "") == str(record.get("project_id") or ""):
                project_id = record["project_id"]
                doc = spec.get("canonical_doc")
                break
    return {
        "project_id": project_id,
        "project_path": project_path,
        "canonical_doc": doc,
        "general": project_path is None,
    }


def instructions_for(cfg: dict[str, Any], spec: dict[str, Any]) -> str:
    """Fill the extraction prompt for a project or for the general bucket."""
    template = cfg.get("custom_instructions") or ""
    if spec.get("project_path"):
        scope_line = f"проект «{spec['project_id']}» (каталог {spec['project_path']})"
        suffix = f" Указывай проект «{spec['project_id']}» в каждом факте."
    else:
        scope_line = "проект не определён — это общий разговор агента"
        template = template.replace(
            "а также незавершённые задачи",
            "а также долговременные предпочтения и знания",
        )
        suffix = (
            " Не приписывай факты проекту, если он не назван в диалоге. "
            "В общем слое НЕ сохраняй оперативные поручения, задания пользователя, "
            "просьбы выполнить работу и открытые задачи; сохраняй только "
            "долговременные знания, ограничения, настройки, предпочтения и исправления."
        )
    rendered = (
        template.replace("{{scope_line}}", scope_line)
        .replace("{{project_suffix}}", suffix)
        .replace("{{project_id}}", str(spec["project_id"]))
        .replace("{{date}}", time.strftime("%Y-%m-%d"))
    )
    if "{{project_suffix}}" not in template:
        rendered = rendered.rstrip() + suffix
    return rendered


@contextlib.contextmanager
def general_extraction_filter(mem, spec: dict[str, Any]):
    """Drop operational task assignments from a general-layer extraction response.

    Filtering happens before Mem0 persists extracted records, so no temporary
    assignment enters the general layer and no existing record is deleted. A
    response that cannot be verified is rejected with ExtractionIncomplete;
    the existing hook retry path keeps the queue intact for the next attempt.
    """
    if not spec.get("general"):
        yield
        return
    original = mem.llm.generate_response

    def rejected(reason: str):
        raise s1.ExtractionIncomplete(f"general extraction rejected: {reason}")

    def filtered(*args: Any, **kwargs: Any):
        raw = original(*args, **kwargs)
        try:
            if not isinstance(raw, str):
                rejected("response is not a string")
            try:
                data = json.loads(raw)
            except Exception as exc:
                rejected(f"response is not valid JSON ({type(exc).__name__})")
            if not isinstance(data, dict) or not isinstance(data.get("memory"), list):
                rejected("response has unexpected structure")
            kept = []
            for item in data["memory"]:
                if not isinstance(item, dict) or not isinstance(item.get("text"), str):
                    rejected("response has unexpected memory item")
                if not s1.is_operational_assignment(item["text"]):
                    kept.append(item)
            data["memory"] = kept
            return json.dumps(data, ensure_ascii=False)
        except s1.ExtractionIncomplete:
            raise
        except Exception as exc:
            raise s1.ExtractionIncomplete(
                f"general extraction check failed ({type(exc).__name__})"
            ) from exc

    mem.llm.generate_response = filtered
    try:
        yield
    finally:
        mem.llm.generate_response = original


def memory_for(cfg: dict[str, Any], cache: dict[str, Any]):
    """One Memory per hook process: a second embedded Qdrant client cannot open."""
    key = "__memory__"
    if key not in cache:
        cache[key] = s1.build_memory(cfg, with_llm=True)
    return cache[key]


def daily_limit_path() -> Path:
    return s1.BASE / "daily_limit.json"


def utc_day() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def reserve_daily_attempt(
    cfg: dict[str, Any],
    conv_hex: str,
    batch_id: str,
) -> bool:
    """Atomically reserve the paid extraction attempt for the current UTC day.

    Caller holds the inter-process store_lock() for the whole hook run. A
    missing file is a fresh install; a malformed or unreadable file refuses the
    paid call instead of resetting the counter. A reservation is written before
    ``mem.add(infer=True)`` and is never returned when the LLM fails.
    """
    try:
        limit = int(cfg.get("max_paid_attempts_per_utc_day", 1))
    except Exception:
        s1.log(HOOK, "daily limit config invalid, paid write refused")
        return False
    if limit <= 0:
        s1.log(HOOK, "daily limit disabled (0), paid write refused")
        return False

    path = daily_limit_path()
    today = utc_day()
    attempts = 0
    if path.exists():
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                raise ValueError("state is not an object")
            day = state.get("day")
            attempts = state.get("attempts")
            if not isinstance(day, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
                raise ValueError("day is invalid")
            if not isinstance(attempts, int) or isinstance(attempts, bool) or attempts < 0:
                raise ValueError("attempts is invalid")
        except Exception as exc:
            s1.log(HOOK, f"daily limit state unreadable/corrupt, paid write refused: {type(exc).__name__}: {exc}")
            return False
        if day > today:
            s1.log(HOOK, f"daily limit day {day} is in the future of {today}, paid write refused")
            return False
        if day == today and attempts >= limit:
            s1.log(HOOK, f"daily limit reached for {today}: {attempts}/{limit}, queue kept")
            return False
        if day < today:
            attempts = 0

    new_state = {
        "schema": 1,
        "day": today,
        "attempts": attempts + 1,
        "limit": limit,
        "last_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "last_conversation": conv_hex,
        "last_batch_id": batch_id,
    }
    try:
        s1._atomic_write(path, json.dumps(new_state, ensure_ascii=False, indent=1) + "\n")
    except Exception as exc:
        s1.log(HOOK, f"daily limit reservation failed, paid write refused: {type(exc).__name__}: {exc}")
        return False
    return True


def mark_doc(info: dict[str, Any], mem, results: list[dict[str, Any]]) -> dict[str, int]:
    stats = {"marked": 0, "confirmed": 0}
    for fact in results:
        memory_id = fact.get("id")
        if not memory_id or fact.get("event") not in ("ADD", "UPDATE"):
            continue
        verdict = s1.verify_against_doc(info, fact.get("memory") or "")
        metadata = {
            "doc_confirmed": verdict["doc_confirmed"],
            "doc_reason": verdict["doc_reason"],
            "doc_checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        if verdict.get("doc_ref"):
            metadata["doc_ref"] = verdict["doc_ref"]
        if verdict.get("doc_statuses"):
            metadata["doc_statuses"] = verdict["doc_statuses"]
        try:
            mem.update(memory_id, metadata=metadata)
            stats["marked"] += 1
            stats["confirmed"] += int(bool(verdict["doc_confirmed"]))
        except Exception as exc:
            s1.log(HOOK, f"{memory_id}: doc mark failed: {type(exc).__name__}: {exc}")
    return stats


def process_conversation(conv_hex: str, cfg: dict[str, Any], cache: dict[str, Any]) -> dict[str, Any]:
    outcome: dict[str, Any] = {"conversation": conv_hex, "status": "no_data", "records": 0, "facts": 0}
    with s1.queue_lock(conv_hex) as locked:
        if not locked:
            outcome["status"] = "busy"
            return outcome

        pending = s1.read_queue(conv_hex)
        if not pending:
            return outcome

        batch_size = int(cfg.get("max_messages_per_batch", 40))
        batch = pending[:batch_size]
        ids = ",".join(str(r.get("event_id")) for r in batch)
        batch_id = hashlib.sha256(f"{conv_hex}|{ids}".encode()).hexdigest()[:16]

        spec = spec_for(cfg, batch[0])

        agent_id = cfg.get("agent_id", "stage1-write")
        metadata = {
            "project_id": spec["project_id"],
            "scope": "project" if spec.get("project_path") else "general",
            "observation_date": (batch[0].get("ts") or "")[:10],
            "source": f"conversation:{batch[0].get('conversation_id')}",
            "source_conversation": batch[0].get("conversation_id"),
            "source_event_range": f"{batch[0].get('event_index')}..{batch[-1].get('event_index')}",
            "batch_id": batch_id,
            "stage": "stage1-auto",
        }
        if spec.get("project_path"):
            metadata["project_path"] = spec["project_path"]
        outcome.update(records=len(batch), batch_id=batch_id, project_id=spec["project_id"])

        try:
            mem = memory_for(cfg, cache)
            already = mem.get_all(
                filters={"agent_id": agent_id, "batch_id": batch_id}, top_k=5
            ).get("results") or []
            if already:
                outcome["status"] = "already_written"
                written = already
            else:
                if not reserve_daily_attempt(cfg, conv_hex, batch_id):
                    outcome["status"] = "daily_limit"
                    s1.log(HOOK, f"{conv_hex}: batch {batch_id} not processed, queue kept")
                    return outcome
                with general_extraction_filter(mem, spec):
                    written = mem.add(
                        batch_messages(batch),
                        agent_id=agent_id,
                        metadata=metadata,
                        infer=True,
                        prompt=instructions_for(cfg, spec),
                    )
                outcome["status"] = "written"
        except Exception as exc:
            reason = s1.extraction_failure(exc)
            outcome["status"] = "extraction_incomplete" if reason else "failed"
            outcome["error"] = reason or f"{type(exc).__name__}: {exc}"
            s1.log(
                HOOK,
                f"{conv_hex}: batch {batch_id} {outcome['status']}, "
                f"{len(batch)} turns kept: {outcome['error']}",
            )
            state = s1.read_state(conv_hex)
            state["failures"] = int(state.get("failures", 0)) + 1
            state["last_failure"] = outcome["error"]
            state["last_failure_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            s1.write_state(conv_hex, state)
            s1.audit({**outcome, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
            return outcome

        facts = [
            f
            for f in (
                written.get("results", []) if isinstance(written, dict) else (written or [])
            )
            if f.get("event") in ("ADD", "UPDATE") and f.get("id")
        ]
        info = s1.doc_facts(spec.get("canonical_doc"))
        stats = mark_doc(info, mem, facts)
        outcome["facts"] = len(facts)
        outcome["doc_confirmed"] = stats["confirmed"]
        outcome["doc_checked"] = stats["marked"]

        state = s1.read_state(conv_hex)
        state.setdefault("batches", []).append(
            {
                "batch_id": batch_id,
                "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "records": len(batch),
                "facts": len(facts),
                "event_range": metadata["source_event_range"],
                "status": outcome["status"],
            }
        )
        state["written_total"] = int(state.get("written_total", 0)) + len(batch)
        s1.write_state(conv_hex, state)
        s1.rewrite_queue(conv_hex, pending[len(batch) :])
        s1.audit({**outcome, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
        s1.log(HOOK, f"{conv_hex}: {outcome['status']} batch {batch_id}, {len(batch)} turns -> {len(facts)} facts")
    return outcome


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--conv", help="conversation hex id to flush")
    parser.add_argument("--sweep", action="store_true", help="flush every queued conversation")
    args = parser.parse_args()

    real_stdout = s1.protect_stdout()
    try:
        event: dict[str, Any] = {}
        if not args.conv and not args.sweep:
            try:
                event = json.load(sys.stdin)
            except Exception:
                event = {}
            session_id = (event.get("session_id") or "").replace("-", "")
            if session_id:
                args.conv = session_id
            else:
                args.sweep = True

        try:
            cfg = s1.load_config()
        except Exception as exc:
            s1.log(HOOK, f"config unreadable: {exc}")
            return 0
        if not s1.enabled(cfg):
            s1.log(HOOK, "disabled by config")
            return 0

        cache: dict[str, Any] = {}
        targets: list[str] = []
        if args.conv:
            targets.append(args.conv)
        if args.sweep:
            for path in sorted(s1.QUEUE_DIR.glob("*.jsonl")):
                name = path.stem
                if name not in targets:
                    targets.append(name)

        max_batches = int(cfg.get("max_batches_per_run", 3))
        store = cfg.get("store", s1.STAGE1 / "store")
        with s1.store_lock(store, wait=60) as got:
            if not got:
                s1.log(HOOK, "store busy for 60s, queue kept for the next event")
                real_stdout.close()
                return 0
            try:
                attempts = 0
                for conv_hex in targets:
                    if attempts >= max_batches:
                        break
                    attempts += 1
                    try:
                        process_conversation(conv_hex, cfg, cache)
                    except Exception as exc:
                        s1.log(HOOK, f"{conv_hex}: unexpected: {type(exc).__name__}: {exc}")
                        continue
                health = s1.last_fact_write(cfg)
                s1.log(
                    HOOK,
                    "health: last automatic fact write {at} ({age} days ago){warn}".format(
                        at=health["last_fact_at"] or "never",
                        age=health["age_days"] if health["age_days"] is not None else "?",
                        warn=(
                            f", STALE (limit {health['max_age_days']:g} days)"
                            if health["stale"]
                            else ""
                        ),
                    ),
                )
            finally:
                s1.release_store(cache)
    except Exception as exc:
        s1.log(HOOK, f"fatal: {type(exc).__name__}: {exc}")
    finally:
        real_stdout.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
