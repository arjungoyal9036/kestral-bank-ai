"""PostgreSQL access for this service's own database (database-per-service)."""
import os
import time

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from common import get_logger

_pool: ConnectionPool | None = None
log = get_logger("db")


def init(schema_sql: str) -> None:
    global _pool
    _pool = ConnectionPool(os.environ["DATABASE_URL"], min_size=1, max_size=10,
                           kwargs={"row_factory": dict_row}, open=False)
    for attempt in range(1, 31):
        try:
            _pool.open(wait=True, timeout=5)
            break
        except Exception as exc:  # database still starting
            log.warning(f"database not ready (attempt {attempt}): {exc}")
            time.sleep(2)
    with _pool.connection() as conn:
        conn.execute(schema_sql)


def pool() -> ConnectionPool:
    assert _pool is not None, "db.init() not called"
    return _pool


def ping() -> bool:
    try:
        with pool().connection() as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:
        return False
