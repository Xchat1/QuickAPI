"""Daily aggregates. No request bodies, raw credentials or per-request rows enter SQLite."""

import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

from .model_ids import US_ANTHROPIC_PREFIX, public_model_id

_AGGREGATES = """
    COALESCE(SUM(calls), 0) calls, COALESCE(SUM(success), 0) success,
    COALESCE(SUM(calls - success), 0) failed, COALESCE(SUM(input_tokens), 0) input_tokens,
    COALESCE(SUM(output_tokens), 0) output_tokens,
    COALESCE(ROUND(SUM(elapsed_ms) / SUM(calls), 1), 0) avg_ms
"""
_USAGE_COLUMNS = (
    _AGGREGATES
    + """,
    COALESCE(SUM(cache_read_input_tokens), 0) cache_read_input_tokens,
    COALESCE(SUM(cache_write_input_tokens), 0) cache_write_input_tokens
"""
)
_PERIOD_SOURCE = " FROM daily_usage WHERE day BETWEEN ? AND ?"
_CONFIRMED_ROUTE = (
    "success > 0 AND resolved_model_id <> '' AND model_id <> '' AND model_id <> resolved_model_id"
)
_MERGE_USAGE = """
    ON CONFLICT(day, model_id, resolved_model_id, key_id) DO UPDATE SET
        calls = calls + excluded.calls, success = success + excluded.success,
        input_tokens = input_tokens + excluded.input_tokens,
        output_tokens = output_tokens + excluded.output_tokens,
        cache_read_input_tokens = cache_read_input_tokens + excluded.cache_read_input_tokens,
        cache_write_input_tokens = cache_write_input_tokens + excluded.cache_write_input_tokens,
        elapsed_ms = elapsed_ms + excluded.elapsed_ms
"""


def _migrate_model_ids(db):
    if db.execute("PRAGMA user_version").fetchone()[0] >= 1:
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        # Another instance may have migrated while we were waiting for its writer lock.
        if db.execute("PRAGMA user_version").fetchone()[0] >= 1:
            return
        db.create_function("public_model_id", 1, public_model_id, deterministic=True)
        # Stage only affected rows. Removing their original keys before merging
        # handles collisions on either model column without losing counters.
        prefix = US_ANTHROPIC_PREFIX + "*"
        db.execute(
            """
            CREATE TEMP TABLE legacy_model_usage AS SELECT * FROM daily_usage
            WHERE model_id GLOB ? OR resolved_model_id GLOB ?
        """,
            (prefix, prefix),
        )
        db.execute("""
            DELETE FROM daily_usage WHERE (day, model_id, resolved_model_id, key_id) IN (
                SELECT day, model_id, resolved_model_id, key_id FROM legacy_model_usage
            )
        """)
        db.execute(
            """
            INSERT INTO daily_usage
            SELECT day, public_model_id(model_id), public_model_id(resolved_model_id), key_id,
                   calls, success, input_tokens, output_tokens, cache_read_input_tokens,
                   cache_write_input_tokens, elapsed_ms FROM legacy_model_usage WHERE 1
        """
            + _MERGE_USAGE
        )
        db.execute("DROP TABLE legacy_model_usage")
        db.execute("PRAGMA user_version = 1")


def _period(days):
    if type(days) is not int or days not in (1, 7, 30):
        raise ValueError("days must be 1, 7 or 30")
    now = datetime.now().astimezone()
    first = now.date() - timedelta(days=days - 1)
    dates = [(first + timedelta(days=i)).isoformat() for i in range(days)]
    return dates, now.tzname()


class UsageStore:
    def __init__(self, state: Path | None):
        self._path = None if state is None else state / "usage.sqlite3"
        self._db = None
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="quickapi-usage")
        self._closing = None

    def _submit(self, func, *args):
        if self._closing is not None:
            raise sqlite3.ProgrammingError("Usage store is closed")
        return asyncio.get_running_loop().run_in_executor(self._worker, func, *args)

    def _connection(self) -> sqlite3.Connection:
        if self._db is None:
            if self._path is not None:
                self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            conn = sqlite3.connect(self._path or ":memory:")
            try:
                conn.row_factory = sqlite3.Row
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS daily_usage (
                        day TEXT NOT NULL, model_id TEXT NOT NULL, resolved_model_id TEXT NOT NULL,
                        key_id TEXT NOT NULL, calls INTEGER NOT NULL, success INTEGER NOT NULL,
                        input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
                        cache_read_input_tokens INTEGER NOT NULL, cache_write_input_tokens INTEGER NOT NULL,
                        elapsed_ms REAL NOT NULL, PRIMARY KEY (day, model_id, resolved_model_id, key_id)
                    ) WITHOUT ROWID
                """)
                _migrate_model_ids(conn)
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS daily_usage_confirmed_routes "
                    "ON daily_usage (resolved_model_id, model_id, success) WHERE "
                    + _CONFIRMED_ROUTE
                )
            except BaseException:
                conn.close()
                raise
            self._db = conn
        return self._db

    async def record(self, **values):
        # Disconnects may cancel a request while its insert is waiting behind
        # another writer. The accepted aggregate must still reach SQLite.
        await asyncio.shield(self._submit(self._record, values))

    def _record(self, values):
        values["model_id"] = public_model_id(values["model_id"])
        values["resolved_model_id"] = public_model_id(values["resolved_model_id"])
        with self._connection() as db:
            db.execute(
                """
                INSERT INTO daily_usage VALUES (
                    :day, :model_id, :resolved_model_id, :key_id, 1, :success, :input_tokens,
                    :output_tokens, :cache_read_input_tokens, :cache_write_input_tokens, :elapsed_ms
                )
            """
                + _MERGE_USAGE,
                values,
            )

    async def report(
        self, days: int, *, model_id: str | None = None, resolved_model_id: str | None = None
    ) -> dict:
        dates, zone = _period(days)
        result = await self._submit(self._report, dates, model_id, resolved_model_id)
        return {"days": days, "timezone": zone, **result}

    def _report(
        self, dates: list[str], model_id: str | None, resolved_model_id: str | None
    ) -> dict:
        bounds = (dates[0], dates[-1])
        source, params = _PERIOD_SOURCE, list(bounds)
        if model_id is not None:
            source += " AND model_id = ?"
            params.append(public_model_id(model_id))
        if resolved_model_id is not None:
            source += " AND resolved_model_id = ?"
            params.append(public_model_id(resolved_model_id))
        with self._connection() as db:
            # The selectors and aggregates describe a single SQLite snapshot.
            db.execute("BEGIN")
            totals = dict(db.execute("SELECT " + _USAGE_COLUMNS + source, params).fetchone())
            per_day = {
                row["date"]: dict(row)
                for row in db.execute(
                    "SELECT day AS date, " + _USAGE_COLUMNS + source + " GROUP BY day", params
                )
            }
            models = [
                dict(row)
                for row in db.execute(
                    "SELECT model_id, resolved_model_id, "
                    + _USAGE_COLUMNS
                    + source
                    + " GROUP BY model_id, resolved_model_id ORDER BY calls DESC, model_id, resolved_model_id",
                    params,
                )
            ]
            keys = [
                dict(row)
                for row in db.execute(
                    "SELECT key_id, "
                    + _USAGE_COLUMNS
                    + source
                    + " GROUP BY key_id ORDER BY calls DESC, key_id",
                    params,
                )
            ]
            model_ids, resolved_ids = set(), set()
            options = models
            if model_id is not None or resolved_model_id is not None:
                options = db.execute(
                    "SELECT DISTINCT model_id, resolved_model_id" + _PERIOD_SOURCE, bounds
                )
            for row in options:
                model_ids.add(row["model_id"])
                resolved_ids.add(row["resolved_model_id"])
        zero = dict.fromkeys(totals, 0)
        series = [per_day.get(date, {"date": date, **zero}) for date in dates]
        return {
            "totals": totals,
            "series": series,
            "models": models,
            "keys": keys,
            "model_options": {
                "model_ids": sorted(model_ids),
                "resolved_model_ids": sorted(resolved_ids),
            },
        }

    async def observed_models(self, days: int) -> dict:
        dates, zone = _period(days)
        data = await self._submit(self._observed_models, (dates[0], dates[-1]))
        return {"days": days, "timezone": zone, "data": data}

    def _observed_models(self, bounds):
        source = _PERIOD_SOURCE + " AND resolved_model_id <> ''"
        with self._connection() as db:
            db.execute("BEGIN")
            models = {
                row["resolved_model_id"]: {**row, "model_ids": []}
                for row in db.execute(
                    "SELECT resolved_model_id, "
                    + _AGGREGATES
                    + source
                    + " GROUP BY resolved_model_id ORDER BY calls DESC, resolved_model_id",
                    bounds,
                )
            }
            # One row per alias. Commas, quotes and other printable characters
            # inside a configured alias must not turn it into multiple entries.
            for row in db.execute(
                "SELECT DISTINCT resolved_model_id, model_id"
                + source
                + " ORDER BY resolved_model_id, model_id",
                bounds,
            ):
                models[row["resolved_model_id"]]["model_ids"].append(row["model_id"])
        return list(models.values())

    async def model_routes(self, resolved_model_id: str | None = None) -> dict[str, list[str]]:
        return await self._submit(self._model_routes, resolved_model_id)

    def _model_routes(self, resolved_model_id):
        query = "SELECT resolved_model_id, model_id FROM daily_usage WHERE " + _CONFIRMED_ROUTE
        params = ()
        if resolved_model_id is not None:
            query += " AND resolved_model_id = ?"
            params = (public_model_id(resolved_model_id),)
        query += " GROUP BY resolved_model_id, model_id ORDER BY resolved_model_id, SUM(success) DESC, model_id"
        routes = {}
        for actual, alias in self._connection().execute(query, params):
            routes.setdefault(actual, []).append(alias)
        return routes

    async def close(self):
        if self._closing is None:
            self._closing = self._submit(self._close)
            self._worker.shutdown(wait=False)
        await asyncio.shield(self._closing)

    def _close(self):
        if self._db is not None:
            self._db.close()
            self._db = None
