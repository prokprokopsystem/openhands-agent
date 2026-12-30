"""Shared primitives for the M3 stage-1 write path (capture -> batch write).

Nothing here talks to OpenHands internals: hooks are plain shell commands that
receive the HookEvent JSON on stdin, and the conversation transcript is read
from the SDK's own persistence directory (``event-*.json`` per event), which is
written by the agent server regardless of this plugin.

Scope: ``scope="global"`` writes every conversation it can attribute safely —
to the project taken from the conversation's own workspace metadata when that
workspace is a real project directory, otherwise to the general bucket. Nothing
is ever attributed to a project that cannot be derived from existing metadata,
and no document is created by this code.
"""

from __future__ import annotations

import contextlib
import fcntl
import gc
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

# Test harnesses point this at a temporary tree so the live store, queue and
# logs are never touched by an offline run.
ROOT = Path(os.environ.get("MEMORY_STAGE1_ROOT", "/projects/memory-pilot"))
STAGE1 = ROOT / "stage1"
CONFIG_PATH = Path(os.environ.get("MEMORY_STAGE1_CONFIG", STAGE1 / "config.json"))
# Queue/state/audit always live next to the active config, so a test config in a
# temp dir cannot touch the live queue.
BASE = CONFIG_PATH.parent
QUEUE_DIR = BASE / "queue"
STATE_DIR = BASE / "state"
LOG_DIR = ROOT / "logs"
AUDIT_LOG = BASE / "writes.jsonl"

EMBED_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
EMBED_DIMS = 384
MODELS = ROOT / "store" / "models"  # shared read-only fastembed cache
PROFILE = Path.home() / ".openhands" / "profiles" / "deepseek-chat.json"

SKIP_SOURCES = {"hook", "environment", "user_rejected", "agent_rejected"}
DECISION_RE = re.compile(r"\b[KК]\s?\d+\b")
DOC_DATE_RE = re.compile(r"Дата\s+пересмотра\s*:\s*([0-9]{4}-[0-9]{2}-[0-9]{2})")
SECTION_RE = re.compile(r"^#{2,3}\s*([KК]\s?\d+)\b(.*)$", re.MULTILINE)
STATUS_RE = re.compile(r"Статус\s*:\s*(.+)", re.IGNORECASE)


# ---------------------------------------------------------------- logging ----

def log(name: str, message: str) -> None:
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with (LOG_DIR / f"stage1_{name}.log").open("a", encoding="utf-8") as fh:
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            fh.write(f"{stamp} {message}\n")
    except Exception:
        pass


def protect_stdout() -> Any:
    """Keep a private handle on real stdout and point fd 1 at stderr.

    A hook's stdout is parsed as JSON by OpenHands; anything else printed there
    would be a protocol error. Library chatter (mem0, fastembed, urllib) must
    therefore never reach fd 1.
    """
    real = os.fdopen(os.dup(1), "w", encoding="utf-8")
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    return real


# ----------------------------------------------------------------- config ----

def load_config() -> dict[str, Any]:
    with CONFIG_PATH.open(encoding="utf-8") as fh:
        return json.load(fh)


def enabled(cfg: dict[str, Any]) -> bool:
    return bool(cfg.get("enabled"))


def general_id(cfg: dict[str, Any]) -> str:
    return str(cfg.get("general_project_id") or "general")


def global_scope(cfg: dict[str, Any]) -> bool:
    return str(cfg.get("scope") or "global") == "global"


def find_doc(cfg: dict[str, Any], project_path: Path) -> str | None:
    """Existing decision document of a project; nothing is ever created."""
    for relative in cfg.get("doc_candidates") or []:
        candidate = project_path / relative
        try:
            if candidate.is_file():
                return str(candidate)
        except Exception:
            continue
    return None


def explicit_spec(cfg: dict[str, Any], path: Path) -> dict[str, Any] | None:
    for key, spec in (cfg.get("projects") or {}).items():
        try:
            if Path(key).expanduser().resolve() == path:
                return spec
        except Exception:
            continue
    return None


def session_working_dir(cfg: dict[str, Any], session_id: str | None) -> str | None:
    """Workspace recorded by the agent server for this conversation."""
    if not session_id:
        return None
    root = Path(cfg.get("conversations_root", Path.home() / ".openhands/agent-canvas/conversations"))
    for name in (session_id.replace("-", ""), session_id):
        try:
            meta = json.loads((root / name / "meta.json").read_text(encoding="utf-8"))
        except Exception:
            continue
        working_dir = (meta.get("workspace") or {}).get("working_dir") or meta.get("working_dir")
        if working_dir:
            return working_dir
    return None


def resolve_context(
    cfg: dict[str, Any],
    working_dir: str | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Decide which project a conversation belongs to from the explicit map only.

    A directory that is not listed in ``projects`` is never turned into a project
    by its folder name. This keeps arbitrary work directories and Canvas hash
    workspaces in the general bucket instead of inventing a project identity.
    """
    ctx: dict[str, Any] = {
        "project_id": None,
        "project_path": None,
        "canonical_doc": None,
        "explicit": False,
        "write": True,
        "recall": True,
    }
    path_text = working_dir or session_working_dir(cfg, session_id)
    if not path_text:
        return ctx
    try:
        path = Path(path_text).expanduser().resolve()
    except Exception:
        return ctx

    spec = explicit_spec(cfg, path)
    if spec is not None:
        ctx.update(
            project_id=spec.get("project_id") or path.name,
            project_path=str(path),
            canonical_doc=spec.get("canonical_doc") or find_doc(cfg, path),
            explicit=True,
            write=bool(spec.get("write", True)),
            recall=bool(spec.get("recall", True)),
        )
        return ctx

    return ctx


# ------------------------------------------------------------- filesystem ----

def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


class queue_lock:
    """Non-blocking lock; a busy queue is simply retried on the next event."""

    def __init__(self, conv_hex: str) -> None:
        self.path = QUEUE_DIR / f"{conv_hex}.lock"
        self.fh = None

    def __enter__(self) -> bool:
        try:
            QUEUE_DIR.mkdir(parents=True, exist_ok=True)
            self.fh = self.path.open("w")
            fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except Exception:
            if self.fh:
                self.fh.close()
                self.fh = None
            return False

    def __exit__(self, *exc: Any) -> None:
        if self.fh:
            try:
                fcntl.flock(self.fh, fcntl.LOCK_UN)
            finally:
                self.fh.close()
                self.fh = None


@contextlib.contextmanager
def store_lock(store: str | Path, wait: float = 0.0):
    """Serialise access to the embedded Qdrant folder across hook processes.

    A local Qdrant store refuses to open twice ("already accessed by another
    instance"), so a recall during a write would otherwise drop the fragments
    and log an error. Callers that must not wait (the read hook) pass a small
    ``wait`` and skip the store when it is busy.
    """
    path = Path(store) / "stage1.lock"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("w")
    except Exception:
        # Cannot even place a lock file: do not pretend the store is busy, let
        # the caller hit the real error and record it.
        yield True
        return
    acquired = False
    deadline = time.time() + max(0.0, wait)
    try:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if time.time() >= deadline:
                    break
                time.sleep(0.2)
            except Exception:
                break
        yield acquired
    finally:
        if acquired:
            try:
                fcntl.flock(handle, fcntl.LOCK_UN)
            except Exception:
                pass
        handle.close()


def queue_path(conv_hex: str) -> Path:
    return QUEUE_DIR / f"{conv_hex}.jsonl"


def state_path(conv_hex: str) -> Path:
    return STATE_DIR / f"{conv_hex}.json"


def read_state(conv_hex: str) -> dict[str, Any]:
    try:
        with state_path(conv_hex).open(encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {"last_index": -1, "batches": [], "failures": 0}


def write_state(conv_hex: str, state: dict[str, Any]) -> None:
    _atomic_write(state_path(conv_hex), json.dumps(state, ensure_ascii=False, indent=1))


def read_queue(conv_hex: str) -> list[dict[str, Any]]:
    path = queue_path(conv_hex)
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except Exception:
                continue
    return out


def append_queue(conv_hex: str, records: list[dict[str, Any]]) -> None:
    if not records:
        return
    path = queue_path(conv_hex)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for record in records:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def rewrite_queue(conv_hex: str, keep: list[dict[str, Any]]) -> None:
    if keep:
        _atomic_write(
            queue_path(conv_hex),
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in keep),
        )
    else:
        try:
            queue_path(conv_hex).unlink()
        except FileNotFoundError:
            pass


def audit(entry: dict[str, Any]) -> None:
    try:
        AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with AUDIT_LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


# ------------------------------------------------------------- transcript ----

def events_dir(cfg: dict[str, Any], session_id: str) -> Path | None:
    root = Path(cfg.get("conversations_root", Path.home() / ".openhands/agent-canvas/conversations"))
    for name in (session_id.replace("-", ""), session_id):
        candidate = root / name / "events"
        if candidate.is_dir():
            return candidate
    return None


def _text_of(message: dict[str, Any]) -> str:
    parts = []
    for content in message.get("content") or []:
        if isinstance(content, dict) and content.get("type") == "text":
            parts.append(content.get("text") or "")
    return "\n".join(p for p in parts if p).strip()


def message_records(events_dir_path: Path, after_index: int, limit_chars: int) -> tuple[list[dict[str, Any]], int]:
    """Return new user/assistant messages and the highest event index seen."""
    records: list[dict[str, Any]] = []
    highest = after_index
    files = []
    for path in events_dir_path.glob("event-*.json"):
        match = re.match(r"event-(\d+)-", path.name)
        if not match:
            continue
        index = int(match.group(1))
        if index <= after_index:
            continue
        files.append((index, path))
    files.sort()
    for index, path in files:
        highest = max(highest, index)
        try:
            with path.open(encoding="utf-8") as fh:
                event = json.load(fh)
        except Exception:
            continue
        if event.get("kind") != "MessageEvent":
            continue
        if (event.get("source") or "") in SKIP_SOURCES:
            continue
        llm_message = event.get("llm_message") or {}
        role = llm_message.get("role")
        if role not in ("user", "assistant"):
            continue
        text = _text_of(llm_message)
        if len(text) < 2:
            continue
        if len(text) > limit_chars:
            text = text[:limit_chars] + "…"
        records.append(
            {
                "event_index": index,
                "event_id": event.get("id"),
                "role": role,
                "ts": event.get("timestamp"),
                "text": text,
            }
        )
    return records, highest


# ------------------------------------------------------------------- mem0 ----

def deepseek_credentials() -> tuple[str, str, str]:
    from base64 import b64encode

    try:
        from cryptography.fernet import Fernet
    except ModuleNotFoundError:  # cryptography ships with the system interpreter
        sys.path.append("/usr/local/lib/python3.13/site-packages")
        from cryptography.fernet import Fernet

    profile = json.loads(PROFILE.read_text(encoding="utf-8"))
    secret = os.environ["OH_SECRET_KEY"].encode()
    key = Fernet(b64encode(hashlib.sha256(secret).digest())).decrypt(profile["api_key"].encode()).decode()
    return key, profile["base_url"], profile["model"].split("/")[-1]


class ExtractionIncomplete(RuntimeError):
    """The model produced no usable extraction (truncated or empty answer)."""


class _GuardedCompletions:
    """Turn a truncated or empty completion into an error instead of "no facts".

    mem0 parses only ``message.content`` and treats an empty string as "nothing to
    remember", so a reasoning-model budget overrun used to look like a successful
    batch. Wrapping the client keeps that decision inside mem0 untouched while
    making the failure visible to the caller.
    """

    def __init__(self, inner):
        self._inner = inner

    def create(self, *args, **kwargs):
        response = self._inner.create(*args, **kwargs)
        for choice in getattr(response, "choices", []):
            finish = getattr(choice, "finish_reason", None)
            if finish == "length":
                raise ExtractionIncomplete(
                    "LLM output truncated before the answer (finish_reason=length)"
                )
            content = getattr(getattr(choice, "message", None), "content", None)
            if not (content or "").strip():
                raise ExtractionIncomplete("LLM returned empty content")
        return response

    def __getattr__(self, name):
        return getattr(self._inner, name)


def guard_extraction(mem):
    """Wrap the mem0 LLM client so truncated extractions raise."""
    try:
        chat = mem.llm.client.chat
        chat.completions = _GuardedCompletions(chat.completions)
    except Exception as exc:  # never break the write path on a guard failure
        log("write", f"extraction guard not installed: {type(exc).__name__}: {exc}")
    return mem


def extraction_failure(exc: BaseException) -> str | None:
    """Return the guard's reason if this exception (or its cause) is ours."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, ExtractionIncomplete):
            return str(current)
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return None


def build_memory(cfg: dict[str, Any], *, with_llm: bool = True):
    """Open the stage-1 store. The LLM is only configured for infer=True calls."""
    os.environ.setdefault("MEM0_TELEMETRY", "False")
    os.environ.setdefault("FASTEMBED_CACHE_PATH", str(MODELS))

    from mem0 import Memory
    from mem0.configs.base import MemoryConfig
    from mem0.embeddings.configs import EmbedderConfig
    from mem0.llms.configs import LlmConfig
    from mem0.vector_stores.configs import VectorStoreConfig

    store = Path(cfg.get("store", STAGE1 / "store"))
    if with_llm:
        key, base_url, model = deepseek_credentials()
    else:
        # Read-only paths (recall, health) must not need the encrypted profile
        # or OH_SECRET_KEY at all.
        key, base_url, model = "STAGE1-READ-ONLY", "", "deepseek-chat"
    llm = LlmConfig(
        provider="deepseek",
        config={
            "api_key": key,
            "model": model,
            "deepseek_base_url": base_url,
            "temperature": 0.1,
            # mem0 2.2.1 sends a ~34k-char extraction prompt; a reasoning model
            # spends the whole budget on reasoning_content at 2000 tokens.
            "max_tokens": int(cfg.get("extract_max_tokens", 8000)),
        },
    )
    mem = Memory(
        config=MemoryConfig(
            vector_store=VectorStoreConfig(
                provider="qdrant",
                config={
                    "path": str(store / "qdrant_db"),
                    "collection_name": cfg.get("collection", "stage1_memories"),
                    "embedding_model_dims": EMBED_DIMS,
                    "on_disk": True,
                },
            ),
            embedder=EmbedderConfig(
                provider="fastembed",
                config={"model": EMBED_MODEL, "embedding_dims": EMBED_DIMS},
            ),
            llm=llm,
            history_db_path=str(store / "history.db"),
            custom_instructions=cfg.get("custom_instructions"),
        )
    )
    if with_llm:
        guard_extraction(mem)
    return mem


def close_memory(mem: Any) -> None:
    """Release the embedded Qdrant folder lock and the SQLite history handle.

    mem0 2.2.1 closes its history DB in ``Memory.close()`` but leaves the local
    Qdrant client open; without the explicit client close the next process gets
    "Storage folder ... is already accessed by another instance".
    """
    if mem is None:
        return
    try:
        client = getattr(getattr(mem, "vector_store", None), "client", None)
        if client is not None:
            client.close()
    except Exception:
        pass
    try:
        mem.close()
    except Exception:
        pass


def release_store(cache: dict[str, Any] | None = None) -> None:
    """Close every cached Memory/Qdrant handle before dropping references."""
    if cache is not None:
        for value in list(cache.values()):
            if value is not None:
                close_memory(value)
        cache.clear()
    gc.collect()


OPERATIONAL_TASK_RE = re.compile(
    r"(?i)(?:"
    r"^\s*(?:открытая|незаверш[её]нная|текущая)\s+задача\b"
    r"|^\s*(?:оперативное|текущее|новое|старое)\s+поручение\b"
    r"|^\s*поручение(?:\s+(?:пользователя|владельца))?\s*(?:[:\-—]|$)"
    r"|\b(?:открытая|незаверш[её]нная|текущая)\s+задача\b"
    r"|\b(?:оперативное|текущее|новое|старое)\s+поручение\b"
    r"|\bпоручени[ея]\s+(?:пользователя|владельца|действует|активно)\b"
    r"|\b(?:пользователь|владелец)\s+(?:поручил|дал\s+(?:задание|поручение)|поставил\s+задачу|попросил\s+(?:сделать|подготовить|смонтировать|проверить))\b"
    r"|\b(?:что\s+нужно\s+сделать|следующее\s+действие)\b"
    r")"
)


def is_operational_assignment(text: str) -> bool:
    """Conservative detector for temporary task assignments in the general layer.

    It only catches explicit task/assignment wording, so durable facts such as
    limitations, settings, preferences and corrections remain storable. Existing
    records are never touched by this classifier.
    """
    return bool(OPERATIONAL_TASK_RE.search(text or ""))


def general_fact_allowed(
    cfg: dict[str, Any],
    meta: dict[str, Any],
    body: str,
    *,
    current_project: str | None,
) -> bool:
    """Best-effort guard for the shared general bucket.

    Existing records have no migration marker, so this uses the metadata and
    classification that already exist: project-scoped records, superseded or
    expired records and records naming another known project are not shown from
    the shared bucket. Old misattributed facts without such metadata cannot be
    reliably distinguished and are reported as a known limitation.
    """
    if meta.get("project_path") or str(meta.get("scope") or "") == "project":
        return False
    if meta.get("project_id") not in (None, "", general_id(cfg)):
        return False
    known = {general_id(cfg)}
    for spec in (cfg.get("projects") or {}).values():
        pid = str(spec.get("project_id") or "")
        if pid:
            known.add(pid)
    known.discard(general_id(cfg))
    lowered = (body or "").lower()
    for pid in known:
        if pid == current_project:
            continue
        if re.search(r"(?<![0-9a-zA-Zа-яА-ЯёЁ_-])" + re.escape(pid.lower()) + r"(?![0-9a-zA-Zа-яА-ЯёЁ_-])", lowered):
            return False
    return True


# ---------------------------------------------------------------- health ----

def last_fact_write(cfg: dict[str, Any]) -> dict[str, Any]:
    """Newest automatic batch that produced a fact, from the write audit.

    Read-only: the audit log is authoritative for *automatic* writes, because the
    mem0 history DB also holds manual and test records that never came from a
    conversation hook.
    """
    path = Path(cfg.get("audit_log") or AUDIT_LOG)
    newest: dict[str, Any] | None = None
    try:
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                try:
                    entry = json.loads(line)
                except Exception:
                    continue
                if entry.get("status") not in ("written", "already_written"):
                    continue
                if int(entry.get("facts") or 0) <= 0:
                    continue
                if newest is None or str(entry.get("at") or "") > str(newest.get("at") or ""):
                    newest = entry
    except FileNotFoundError:
        pass
    except Exception as exc:
        log("health", f"{path}: unreadable: {type(exc).__name__}: {exc}")

    result: dict[str, Any] = {
        "audit": str(path),
        "last_fact_at": (newest or {}).get("at"),
        "last_fact_batch": (newest or {}).get("batch_id"),
        "last_fact_conversation": (newest or {}).get("conversation"),
        "last_fact_count": (newest or {}).get("facts"),
    }
    stamp = result["last_fact_at"]
    if stamp:
        try:
            then = time.mktime(time.strptime(stamp[:19], "%Y-%m-%dT%H:%M:%S"))
            result["age_days"] = round((time.time() - then) / 86400, 1)
        except Exception:
            result["age_days"] = None
    else:
        result["age_days"] = None
    limit = float(cfg.get("health_max_age_days", 7))
    result["max_age_days"] = limit
    result["stale"] = result["age_days"] is None or result["age_days"] > limit
    return result


# ---------------------------------------------------------- canonical doc ----

def doc_facts(path: str | None) -> dict[str, Any]:
    """Parse the canonical decision document into {decision_id: status} + meta."""
    info: dict[str, Any] = {"path": path, "ok": False, "date": None, "sha256": None, "decisions": {}}
    if not path:
        # A project without a decision document is a normal case in global mode:
        # facts are still stored, they are just not doc-confirmed.
        info["reason"] = "no_project_document"
        return info
    try:
        raw = Path(path).read_bytes()
    except Exception as exc:
        info["reason"] = f"unreadable: {type(exc).__name__}"
        return info
    text = raw.decode("utf-8", "replace")
    info["ok"] = True
    info["sha256"] = hashlib.sha256(raw).hexdigest()[:12]
    match = DOC_DATE_RE.search(text)
    info["date"] = match.group(1) if match else None
    for section in SECTION_RE.finditer(text):
        decision = re.sub(r"\s+", "", section.group(1)).replace("К", "K")
        tail = text[section.end() : section.end() + 400]
        status = STATUS_RE.search(tail)
        info["decisions"][decision] = (status.group(1).strip() if status else "статус не указан")
    if not info["decisions"]:
        info["reason"] = "no_decisions_parsed"
    return info


def decision_ids(text: str) -> list[str]:
    return sorted({re.sub(r"\s+", "", m).replace("К", "K") for m in DECISION_RE.findall(text or "")})


def verify_against_doc(info: dict[str, Any], fact_text: str) -> dict[str, Any]:
    """A decision is doc-confirmed only if the doc names it and dates itself."""
    ids = decision_ids(fact_text)
    if not info.get("ok"):
        return {"doc_confirmed": False, "doc_reason": info.get("reason", "doc_unavailable")}
    if not info.get("date"):
        return {"doc_confirmed": False, "doc_reason": "doc_has_no_revision_date"}
    if not ids:
        return {"doc_confirmed": False, "doc_reason": "no_decision_id_in_fact"}
    missing = [i for i in ids if i not in info["decisions"]]
    if missing:
        return {"doc_confirmed": False, "doc_reason": "not_in_doc:" + ",".join(missing)}
    return {
        "doc_confirmed": True,
        "doc_reason": "listed_in_doc",
        "doc_ref": f"{info['path']} · дата {info['date']} · sha256 {info['sha256']}",
        "doc_statuses": {i: info["decisions"][i] for i in ids},
    }


# ------------------------------------------------------------- actuality ----

# Only the document's own wording decides whether a decision is still in force.
# A fact's text is never used for that: "отвергнутый вариант" is a record of a
# rejected alternative, not a cancellation of the decision it mentions.
CANCELLED_STATUS_RE = re.compile(
    r"отмен|не\s+действ|устарел|заменен|заменён|снят|прекращ|неактуал|не\s+применя",
    re.IGNORECASE,
)
ACTIVE_STATUS_RE = re.compile(r"действ|принят|утвержд|актуал|одобрен|в\s+силе", re.IGNORECASE)

# Negation words are dropped before comparing two statements: "X работает" and
# "X не работает" then differ only by these tokens, which is a contradiction,
# while both keep the same subject and predicate.
NEGATION_TOKENS = {"не", "нет", "нельзя", "никогда", "отсутствует"}
TOKEN_RE = re.compile(r"[0-9a-zA-Zа-яА-ЯёЁ_\-]+")
SIMILARITY_MIN_TOKENS = 4


def status_polarity(status: str | None) -> str:
    value = status or ""
    if CANCELLED_STATUS_RE.search(value):
        return "negative"
    if ACTIVE_STATUS_RE.search(value):
        return "positive"
    return "neutral"


def _tokens(text: str) -> set[str]:
    return {t for t in TOKEN_RE.findall((text or "").lower()) if len(t) > 1}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _identifiers(text: str) -> set[str]:
    """Tokens carrying a number: K1, Q0.2, LS1, X0.5, 24V."""
    return {t for t in _tokens(text) if any(ch.isdigit() for ch in t)}


def text_similarity(a: str, b: str) -> float:
    """Token overlap, but never for statements about different identifiers.

    "Q0.1" and "Q0.2" or "K1" and "K2" are different facts even when the rest of
    the wording matches, so a differing identifier forces similarity to zero.
    """
    if _identifiers(a) != _identifiers(b):
        return 0.0
    return _jaccard(_tokens(a), _tokens(b))


def contradicts(a: str, b: str, threshold: float = 0.75) -> bool:
    """Two statements that differ only by a negation word contradict each other."""
    left, right = _tokens(a), _tokens(b)
    if len(left) < SIMILARITY_MIN_TOKENS or len(right) < SIMILARITY_MIN_TOKENS:
        return False
    negated_left = bool(left & NEGATION_TOKENS)
    negated_right = bool(right & NEGATION_TOKENS)
    if negated_left == negated_right:
        return False
    return _jaccard(left - NEGATION_TOKENS, right - NEGATION_TOKENS) >= threshold


REASON_TEXT = {
    "no_project_document": "у проекта нет канонического документа",
    "doc_has_no_revision_date": "в документе нет даты пересмотра",
    "no_decision_id_in_fact": "в факте не назван номер решения",
    "no_decisions_parsed": "в документе не найдено решений",
    "doc_unavailable": "документ недоступен",
}


def explain_reason(reason: str) -> str:
    if reason.startswith("not_in_doc:"):
        return "в документе нет " + reason.split(":", 1)[1].replace(",", ", ")
    if reason.startswith("unreadable:"):
        return "документ недоступен"
    return REASON_TEXT.get(reason, reason or "актуальность не подтверждена")


def classify_fact(hit: dict[str, Any], info: dict[str, Any], *, today=None) -> dict[str, Any]:
    """Decide whether a stored fact may be shown as a currently valid statement.

    States: ``active`` (document confirms it and keeps it in force),
    ``history`` (superseded, expired, or cancelled by the document), and
    ``unconfirmed`` (no usable document or no decision id). Nothing is deleted:
    the fact stays in Mem0 and is only classified for the injected context.
    """
    from datetime import date as _date

    meta = hit.get("metadata") or {}
    text = " ".join((hit.get("memory") or "").split())
    ids = decision_ids(text)
    result: dict[str, Any] = {
        "state": "unconfirmed",
        "reason": "",
        "ids": ids,
        "doc_statuses": {},
        "text": text,
        "observed": meta.get("observation_date"),
    }

    if meta.get("superseded_by"):
        result.update(state="history", reason=f"заменён записью {str(meta['superseded_by'])[:8]}")
        return result
    expiry = meta.get("expiration_date")
    if expiry:
        try:
            if _date.fromisoformat(str(expiry)) < (today or _date.today()):
                result.update(state="history", reason=f"срок действия истёк {expiry}")
                return result
        except ValueError:
            pass

    if not info.get("ok"):
        result["reason"] = info.get("reason") or "doc_unavailable"
        return result
    if not info.get("date"):
        result["reason"] = "doc_has_no_revision_date"
        return result
    if not ids:
        result["reason"] = "no_decision_id_in_fact"
        return result

    # Only identifiers the document actually defines count: "реле K9" is not a
    # decision id merely because it looks like one.
    statuses = {i: info["decisions"][i] for i in ids if i in info["decisions"]}
    result["doc_statuses"] = statuses
    if not statuses:
        result["reason"] = "not_in_doc:" + ",".join(ids)
        return result

    cancelled = [i for i in ids if i in statuses and status_polarity(statuses[i]) == "negative"]
    if cancelled:
        result.update(
            state="history",
            reason="документ: " + "; ".join(f"{i} — {statuses[i]}" for i in cancelled),
        )
        return result

    result.update(
        state="active",
        reason="документ: " + "; ".join(f"{i} — {s}" for i, s in statuses.items()),
    )
    return result


def describe_state(cls: dict[str, Any], info: dict[str, Any], general: bool) -> str:
    """One-line verdict shown next to a stored fact."""
    if cls["state"] == "active":
        return f"документ {info.get('date') or '?'}: " + "; ".join(
            f"{i} — {s}" for i, s in cls["doc_statuses"].items()
        )
    if cls["state"] == "history":
        return f"не действует ({cls['reason']})"
    if general:
        return "общий факт, вне проекта — документально не подтверждается"
    label = f"актуальность не подтверждена: {explain_reason(cls['reason'])}"
    observed = (cls.get("observed") or "")[:10]
    if observed and info.get("date") and observed < str(info["date"]):
        label += f"; факт от {observed}, документ от {info['date']}"
    return label


def group_for_context(
    entries: list[dict[str, Any]],
    dedup_threshold: float = 0.75,
    contradiction_threshold: float = 0.75,
) -> tuple[list[dict], list[list[dict]], list[dict]]:
    """Split hits into active entries, contradiction groups and history.

    Contradiction: two statements that differ only by negation. If the document
    confirms one of them, it wins and the other becomes history; otherwise both
    are reported as an unresolved contradiction and neither is presented as
    the current state.
    """
    active = [e for e in entries if e["cls"]["state"] in ("active", "unconfirmed")]
    groups: list[list[dict]] = []

    for index, left in enumerate(active):
        for right in active[index + 1 :]:
            if left["project_id"] != right["project_id"]:
                continue
            if not contradicts(left["body"], right["body"], contradiction_threshold):
                continue
            left_active = left["cls"]["state"] == "active"
            right_active = right["cls"]["state"] == "active"
            if left_active != right_active:
                loser = right if left_active else left
                loser["cls"] = {
                    **loser["cls"],
                    "state": "history",
                    "reason": "противоречит подтверждённому документом факту",
                }
                continue
            for group in groups:
                if left in group:
                    if right not in group:
                        group.append(right)
                    break
            else:
                groups.append([left, right])

    conflicted = {id(entry) for group in groups for entry in group}
    active = [
        entry
        for entry in active
        if id(entry) not in conflicted and entry["cls"]["state"] in ("active", "unconfirmed")
    ]
    history = [entry for entry in entries if entry["cls"]["state"] == "history"]

    # Semantic dedup: keep one representative, count the rest. Nothing is
    # removed from the store; the duplicates stay addressable in Mem0.
    kept: list[dict] = []
    for entry in sorted(active, key=lambda e: (e["cls"]["state"] != "active", -e["score"])):
        for representative in kept:
            if representative["project_id"] != entry["project_id"]:
                continue
            if contradicts(representative["body"], entry["body"], contradiction_threshold):
                continue
            if text_similarity(representative["body"], entry["body"]) >= dedup_threshold:
                representative["dupes"].append(entry)
                break
        else:
            kept.append(entry)

    return kept, groups, history


# --------------------------------------------------------------- metrics ----

def dir_bytes(path: str | Path, skip_names: set[str] | None = None) -> int:
    total = 0
    for root, dirs, files in os.walk(path):
        if skip_names:
            dirs[:] = [d for d in dirs if d not in skip_names]
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def store_metrics(cfg: dict[str, Any]) -> dict[str, Any]:
    """Data size of the memory store; the model cache is reported separately."""
    store = Path(cfg.get("store", STAGE1 / "store"))
    models = Path(cfg.get("models_dir", MODELS))
    try:
        data = dir_bytes(store, skip_names={"models"} if models.is_relative_to(store) else None)
        models_bytes = dir_bytes(models) if models.is_dir() else 0
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    return {
        "ok": True,
        "store": str(store),
        "data_bytes": data,
        "data_mb": round(data / 1048576, 2),
        "models_bytes": models_bytes,
        "models_mb": round(models_bytes / 1048576, 1),
    }


def pending_metrics(cfg: dict[str, Any]) -> dict[str, Any]:
    """Unprocessed events still waiting in the capture queue."""
    queue = Path(cfg.get("queue_dir") or QUEUE_DIR)
    events = 0
    conversations = 0
    try:
        for path in sorted(queue.glob("*.jsonl")):
            conversations += 1
            with path.open(encoding="utf-8") as fh:
                events += sum(1 for line in fh if line.strip())
        locks = list(queue.glob("*.lock"))
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    now = time.time()
    orphans = [p for p in locks if not (queue / f"{p.stem}.jsonl").exists()]
    old = 0
    for path in locks:
        try:
            if now - path.stat().st_mtime > 86400:
                old += 1
        except OSError:
            pass
    return {
        "ok": True,
        "queue": str(queue),
        "conversations": conversations,
        "events": events,
        "lock_files": len(locks),
        "orphan_locks": len(orphans),
        "old_locks": old,
    }
