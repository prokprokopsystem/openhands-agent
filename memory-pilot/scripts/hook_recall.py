"""UserPromptSubmit hook: inject relevant long-term memories into the chat (M3 read stage).

OpenHands runs this as a shell hook with the HookEvent JSON on stdin and parses
stdout as JSON; `additionalContext` is appended to the user message. Only that
one JSON object may reach stdout — everything diagnostic goes to the log file.

The search is local (fastembed + embedded Qdrant): no LLM, no network egress.
Any failure exits 0 with no output, so a broken index can never block a chat.
"""

import json
import os
import sys
import time
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

from assignment_context import assignment_fragment  # noqa: E402

LOG = SCRIPTS.parent / "logs" / "hook_recall.log"
# Ingest-time owner of the records (see scripts/ingest.py).
AGENT_ID = "m2-pilot"

TOP_K = 8
MAX_FRAGMENTS = 4
FRAGMENT_CHARS = 300
TOTAL_CHARS = 1600
MIN_QUERY_CHARS = 3

STAGE1_MAX_FACTS = 3
STAGE1_HISTORY_ITEMS = 2

# OpenHands parses stdout as JSON, so nothing but the final object may land
# there. Keep a private handle on the real stdout and point fd 1 at stderr, so
# any library chatter (mem0/fastembed/spaCy warnings) is harmless by design.
_OUT = os.fdopen(os.dup(1), "w", encoding="utf-8")
os.dup2(2, 1)
sys.stdout = sys.stderr


def log(message: str) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n")
    except Exception:
        pass


def emit(text: str) -> None:
    _OUT.write(json.dumps({"additionalContext": text}, ensure_ascii=False))
    _OUT.flush()


def degraded_notice(session_id: str | None, reason: str) -> None:
    """Tell the model once per session that memory is unavailable, then stay quiet."""
    marker = LOG.parent / f"degraded-{session_id or 'unknown'}.flag"
    try:
        if marker.exists():
            return
        marker.touch()
    except Exception:
        return
    emit(
        "[Долговременная память Mem0 недоступна — отвечай по текущему контексту "
        f"и не утверждай, что помнишь прошлые беседы. Причина: {reason[:120]}]"
    )


def project_context(working_dir: str | None, session_id: str | None = None) -> tuple[dict, dict | None]:
    """Resolve the explicit project map once for both recall paths."""
    import stage1_common as s1

    try:
        cfg = s1.load_config()
    except Exception:
        return {}, None
    return cfg, s1.resolve_context(cfg, working_dir, session_id)


def fragments(query: str, project_id: str | None) -> list[str]:
    import memcfg
    import stage1_common as s1

    if not project_id:
        return []
    # Qdrant local mode happily creates an empty store at a missing path, which
    # would look like "no memories" instead of an outage. Fail loudly instead.
    if not (memcfg.STORE / "qdrant_db").is_dir():
        raise RuntimeError(f"store missing: {memcfg.STORE / 'qdrant_db'}")

    with s1.store_lock(memcfg.STORE, wait=3.0) as got:
        if not got:
            log("m2 store busy, fragments skipped")
            return []
        mem = None
        try:
            mem = memcfg.memory()
            names = [c.name for c in mem.vector_store.list_cols().collections]
            if memcfg.COLLECTION not in names:
                raise RuntimeError(f"collection {memcfg.COLLECTION!r} missing")
            count = mem.vector_store.client.count(memcfg.COLLECTION, exact=False).count
            if not count:
                raise RuntimeError(f"collection {memcfg.COLLECTION!r} is empty")

            result = mem.search(
                query,
                top_k=TOP_K,
                filters={"agent_id": AGENT_ID, "project_id": project_id},
            )

            out: list[str] = []
            seen: set[tuple[str, str]] = set()
            for hit in result.get("results", []):
                meta = hit.get("metadata") or {}
                if meta.get("project_id") != project_id or meta.get("superseded_by"):
                    continue
                key = (meta.get("project_id", "?"), f"{meta.get('source_path')}#{meta.get('section')}")
                if key in seen:
                    continue
                seen.add(key)

                body = " ".join((hit.get("memory") or "").split())
                if len(body) > FRAGMENT_CHARS:
                    body = body[:FRAGMENT_CHARS].rsplit(" ", 1)[0] + "…"
                out.append(
                    f"- {meta.get('project_id', '?')} · {meta.get('source_path', '?')}"
                    f" · §{meta.get('section', '?')}"
                    f" · дата {meta.get('doc_date', '?')}\n  {body}"
                )
                if len(out) >= MAX_FRAGMENTS:
                    break
            return out
        finally:
            s1.close_memory(mem)
            mem = None
            s1.release_store()


def stage1_fragments(query: str, working_dir: str | None, session_id: str | None = None) -> list[str]:
    """Facts written automatically (M3 stage-1 write path), project first.

    Kept separate from the corpus search: a missing or broken stage-1 store must
    not be reported as "memory unavailable". In global mode a project chat sees
    its own project facts plus generally useful facts; a chat without a project
    sees only the general bucket, so nothing is borrowed from a random project.
    """
    import stage1_common as s1

    cfg = s1.load_config()
    if not s1.enabled(cfg):
        return []
    ctx = s1.resolve_context(cfg, working_dir, session_id)
    if not ctx.get("recall", True):
        return []
    if not s1.global_scope(cfg) and not ctx.get("explicit"):
        return []

    general = s1.general_id(cfg)
    targets: list[str] = []
    if ctx.get("project_id"):
        targets.append(ctx["project_id"])
        if s1.global_scope(cfg) and cfg.get("recall_include_general") and general not in targets:
            targets.append(general)
    elif s1.global_scope(cfg):
        # No project was identified: only the shared bucket is eligible.
        targets.append(general)
    if not targets:
        return []

    per_project = int(cfg.get("recall_fetch_per_project", 6))
    with s1.store_lock(cfg["store"], wait=3.0) as got:
        if not got:
            log("stage1 store busy, fragments skipped")
            return []
        mem = None
        hits: list[tuple[str, dict]] = []
        try:
            mem = s1.build_memory(cfg, with_llm=False)
            for project_id in targets:
                try:
                    found = mem.search(
                        query,
                        top_k=per_project,
                        filters={"agent_id": cfg.get("agent_id", "stage1-write"), "project_id": project_id},
                    )
                except Exception as exc:
                    log(f"stage1 search for {project_id} failed: {type(exc).__name__}: {exc}")
                    continue
                hits.extend((project_id, hit) for hit in found.get("results") or [])
        finally:
            s1.close_memory(mem)
            mem = None
            s1.release_store()
    if not hits:
        return []

    # Current status is taken from the document itself at read time: a fact
    # stored yesterday may describe a decision the document has since replaced.
    info = s1.doc_facts(ctx.get("canonical_doc"))
    entries: list[dict] = []
    for project_id, hit in hits:
        meta = hit.get("metadata") or {}
        body = " ".join((hit.get("memory") or "").split())
        if not body:
            continue
        label = meta.get("project_id") or project_id
        # Ownership comes from project_id, not project_path: facts written
        # before 6 December carry no path but do belong to their project.
        is_general = label == general
        cls = s1.classify_fact(hit, info)
        if is_general:
            if cls["state"] == "history":
                continue
            if not s1.general_fact_allowed(
                cfg, meta, body, current_project=ctx.get("project_id")
            ):
                continue
            # The general bucket is not covered by any project's document.
            cls = {**cls, "state": "unconfirmed", "reason": "general_fact", "doc_statuses": {}}
        entries.append(
            {
                "project_id": label,
                "general": is_general,
                "meta": meta,
                "body": body,
                "score": float(hit.get("score") or 0.0),
                "cls": cls,
                "dupes": [],
            }
        )
    if not entries:
        return []

    kept, conflicts, history = s1.group_for_context(
        entries,
        dedup_threshold=float(cfg.get("dedup_similarity", 0.75)),
        contradiction_threshold=float(cfg.get("contradiction_similarity", 0.75)),
    )

    out: list[str] = []
    if info.get("ok") and info.get("date"):
        out.append(
            f"[Канонический документ: {info['path']}, дата {info['date']} — "
            "при расхождении действует документ]"
        )

    def short(text: str, limit: int = FRAGMENT_CHARS) -> str:
        return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "…"

    def fact_line(entry: dict) -> str:
        meta = entry["meta"]
        conv = str(meta.get("source_conversation") or "?")
        verdict = s1.describe_state(entry["cls"], info, entry["general"])
        tail = ""
        if entry["dupes"]:
            tail = f" · ещё {len(entry['dupes'])} похожих по смыслу (сохранены в Mem0)"
        return (
            f"- {entry['project_id']} · записано из разговора {conv[:8]}"
            f" · {meta.get('observation_date', '?')} · {verdict}{tail}\n"
            f"  {short(entry['body'])}"
        )

    # A contradiction is more useful than a third similar fact, so it takes a slot.
    fact_budget = max(1, int(cfg.get("recall_max_facts", STAGE1_MAX_FACTS)) - len(conflicts))
    shown = 0
    general_used = 0
    for entry in kept:
        if shown >= fact_budget:
            break
        if entry["general"] and general_used >= 1:
            continue
        out.append(fact_line(entry))
        shown += 1
        if entry["general"]:
            general_used += 1

    for group in conflicts:
        lines = [
            f"- ⚠ ПРОТИВОРЕЧИЕ ({group[0]['project_id']}): два сохранённых факта "
            "противоречат друг другу; что действует — не установлено."
        ]
        for index, entry in enumerate(group[:2]):
            lines.append(f"  {'AB'[index]}: {short(entry['body'], 200)}")
        out.append("\n".join(lines))

    seen_history: set[tuple[str, str]] = set()
    for entry in history:
        reason = entry["cls"]["reason"]
        key = (entry["project_id"], reason)
        if not reason or key in seen_history:
            continue
        seen_history.add(key)
        out.append(
            f"- история ({entry['project_id']}): {reason}; "
            "старая запись сохранена в Mem0 и не подаётся как действующая"
        )
        if len(seen_history) >= int(cfg.get("recall_history_items", STAGE1_HISTORY_ITEMS)):
            break
    return out


def main() -> int:
    try:
        event = json.load(sys.stdin)
    except Exception as exc:
        log(f"bad stdin: {exc}")
        return 0

    query = (event.get("message") or "").strip()
    if len(query) < MIN_QUERY_CHARS:
        return 0
    session_id = event.get("session_id")

    started = time.time()
    degraded: str | None = None
    assignment = ""
    try:
        parts = stage1_fragments(query[:1000], event.get("working_dir"), session_id)
    except Exception as exc:
        log(f"stage1 search failed: {type(exc).__name__}: {exc}")
        parts = []
    try:
        cfg, ctx = project_context(event.get("working_dir"), session_id)
        assignment = assignment_fragment((ctx or {}).get("project_path"), query)
        project_id = ctx.get("project_id") if ctx and ctx.get("recall", True) else None
        parts += fragments(query[:1000], project_id)
    except Exception as exc:
        log(f"search failed: {type(exc).__name__}: {exc}")
        degraded = f"{type(exc).__name__}: {exc}"
    elapsed = time.time() - started

    if not parts and not assignment:
        if degraded:
            degraded_notice(session_id, degraded)
        else:
            log(f"no hits ({elapsed:.2f}s): {query[:60]!r}")
        return 0

    def render(items: list[str]) -> str:
        return (
            f"[Долговременная память Mem0 — локальный поиск, {len(items)} фрагм., "
            f"{elapsed:.1f}s]\n"
            + "\n".join(items)
            + "\n[Источник указан в каждой строке. Это подборка, а не полный ответ: "
            "если нужного нет — скажи и поищи иначе.]"
        )

    # Drop whole fragments instead of cutting one mid-sentence.
    kept: list[str] = []
    for part in parts:
        if len(render(kept + [part])) > TOTAL_CHARS:
            break
        kept.append(part)

    text = assignment
    if kept:
        memory_text = render(kept)
        if degraded:
            # Corpus search failed but stage-1 facts are usable: say so instead of
            # presenting a partial selection as the whole memory.
            memory_text += (
                "\n[Часть памяти недоступна (поиск по корпусу не выполнен): "
                f"{degraded[:120]} — подборка неполная.]"
            )
        text = f"{assignment}\n\n{memory_text}" if assignment else memory_text
    log(f"{len(kept)} hits, assignment={bool(assignment)} ({elapsed:.2f}s): {query[:60]!r}")
    emit(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
