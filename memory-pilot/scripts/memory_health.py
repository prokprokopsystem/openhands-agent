"""Report how long ago the last automatic fact write succeeded.

Read-only. Exit code 1 means the age exceeds ``health_max_age_days`` (or there is
no successful write at all), so the check can be used by a cron/monitor.

Usage:
    python scripts/memory_health.py [--json] [--max-age-days N]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import stage1_common as s1  # noqa: E402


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
    if args.json:
        print(json.dumps(health, ensure_ascii=False))
    else:
        at = health["last_fact_at"] or "никогда"
        age = health["age_days"]
        age_text = f"{age:g} дн. назад" if age is not None else "нет данных"
        verdict = "STALE" if health["stale"] else "OK"
        print(
            f"{verdict}: последняя автоматическая запись фактов — {at} ({age_text}); "
            f"порог {health['max_age_days']:g} дн.; журнал {health['audit']}"
        )
    return 1 if health["stale"] else 0


if __name__ == "__main__":
    sys.exit(main())
