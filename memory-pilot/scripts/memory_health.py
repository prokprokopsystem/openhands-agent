"""Report the state of the automatic memory write path.

Read-only. Exit code 1 means at least one threshold is breached: the last
successful fact write is too old, too many captured events are still waiting in
the queue, or the memory store grew past its limit.

Usage:
    python scripts/memory_health.py [--json] [--max-age-days N]
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import stage1_common as s1  # noqa: E402


def collection_stats(cfg: dict) -> dict:
    """Point count and composition of the stage-1 collection (read-only)."""
    store = cfg.get("store", s1.STAGE1 / "store")
    collection = cfg.get("collection", "stage1_memories")
    with s1.store_lock(store, wait=3.0) as got:
        if not got:
            return {"ok": False, "reason": "store_busy"}
        mem = None
        try:
            mem = s1.build_memory(cfg, with_llm=False)
            client = mem.vector_store.client
            total = client.count(collection, exact=True).count
            points, _ = client.scroll(
                collection_name=collection,
                limit=2000,
                with_payload=True,
                with_vectors=False,
            )
            by_project = Counter((p.payload or {}).get("project_id") or "?" for p in points)
            expired = sum(1 for p in points if (p.payload or {}).get("expiration_date"))
            superseded = sum(1 for p in points if (p.payload or {}).get("superseded_by"))
        except Exception as exc:
            return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}
        finally:
            s1.close_memory(mem)
            s1.release_store()
    return {
        "ok": True,
        "collection": collection,
        "facts_total": total,
        "by_project": dict(by_project.most_common(6)),
        "expired": expired,
        "superseded": superseded,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true", help="print the raw result")
    parser.add_argument("--max-age-days", type=float, default=None)
    args = parser.parse_args()

    try:
        cfg = s1.load_config()
    except Exception as exc:
        print(f"config unreadable: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    if args.max_age_days is not None:
        cfg["health_max_age_days"] = args.max_age_days

    health = s1.last_fact_write(cfg)
    stats = collection_stats(cfg)
    usage = s1.store_metrics(cfg)
    pending = s1.pending_metrics(cfg)

    max_pending = int(cfg.get("health_max_pending_events", 40))
    max_store_mb = float(cfg.get("health_max_store_mb", 50))
    alerts: list[str] = []
    if health["stale"]:
        alerts.append(
            "запись устарела: "
            + (f"{health['age_days']} дн." if health["age_days"] is not None else "нет данных")
            + f" при пороге {health['max_age_days']:g} дн."
        )
    if pending.get("ok") and pending["events"] > max_pending:
        alerts.append(f"в очереди {pending['events']} событий при пороге {max_pending}")
    if usage.get("ok") and usage["data_mb"] > max_store_mb:
        alerts.append(f"хранилище {usage['data_mb']} МБ при пороге {max_store_mb:g} МБ")

    result = {
        "ok": not alerts,
        "alerts": alerts,
        "last_fact": health,
        "facts": stats,
        "store": usage,
        "queue": pending,
        "limits": {"max_age_days": health["max_age_days"], "max_pending_events": max_pending,
                   "max_store_mb": max_store_mb},
    }
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        at = health["last_fact_at"] or "никогда"
        age = health["age_days"]
        age_text = f"{age:g} дн. назад" if age is not None else "нет данных"
        facts_text = (
            f"{stats['facts_total']} ({', '.join(f'{k}: {v}' for k, v in stats['by_project'].items())})"
            if stats.get("ok")
            else f"недоступно ({stats.get('reason')})"
        )
        store_text = (
            f"{usage['data_mb']} МБ данных (модели {usage['models_mb']} МБ отдельно)"
            if usage.get("ok")
            else f"недоступно ({usage.get('error')})"
        )
        queue_text = (
            f"{pending['events']} событий в {pending['conversations']} очередях, "
            f"файлов блокировки {pending['lock_files']} (осиротевших {pending['orphan_locks']})"
            if pending.get("ok")
            else f"недоступно ({pending.get('error')})"
        )
        verdict = "ALERT" if alerts else "OK"
        print(
            f"{verdict}: последняя автоматическая запись фактов — {at} ({age_text}); "
            f"фактов {facts_text}; хранилище {store_text}; "
            f"необработанных: {queue_text}; журнал {health['audit']}"
        )
        for alert in alerts:
            print(f"  ! {alert}")
    return 0 if not alerts else 1


if __name__ == "__main__":
    sys.exit(main())
