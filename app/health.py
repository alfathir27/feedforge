"""Liveness and readiness.

/healthz  the process is up and serving. No I/O, so a slow database never
          makes the orchestrator kill healthy API processes.
/readyz   this process can do useful work: the app pool reaches Postgres,
          and the schema is at the migration head this code was built for.
          503 otherwise, so a load balancer stops routing here. Also reports
          the app pool's state.
"""

from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import QueuePool

log = logging.getLogger(__name__)

ALEMBIC_INI = Path(__file__).resolve().parent.parent / "alembic.ini"


@lru_cache(maxsize=1)
def expected_heads() -> frozenset[str]:
    """Migration heads shipped with this code (read from the scripts, no DB)."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config(str(ALEMBIC_INI)))
    return frozenset(script.get_heads())


def pool_state(engine: Engine) -> dict[str, Any]:
    pool = engine.pool
    state: dict[str, Any] = {"status": pool.status()}
    if isinstance(pool, QueuePool):
        state.update(
            size=pool.size(),
            checked_in=pool.checkedin(),
            checked_out=pool.checkedout(),
            overflow=pool.overflow(),
        )
    return state


def readiness(engine: Engine, heads: frozenset[str]) -> tuple[bool, dict[str, Any]]:
    report: dict[str, Any] = {"expected_heads": sorted(heads)}
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
            current = frozenset(
                conn.execute(text("SELECT version_num FROM alembic_version")).scalars()
            )
    except SQLAlchemyError as exc:
        # Do not echo the driver message: it can contain host names and users.
        log.warning("readiness check failed", extra={"error": type(exc).__name__})
        report.update(database="unreachable", error=type(exc).__name__)
        report["pool"] = pool_state(engine)
        return False, report

    report["database"] = "ok"
    report["current_heads"] = sorted(current)
    migrations_ok = current == heads
    report["migrations"] = "ok" if migrations_ok else "behind_or_diverged"
    report["pool"] = pool_state(engine)
    return migrations_ok, report
