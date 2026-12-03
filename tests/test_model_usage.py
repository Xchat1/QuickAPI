import asyncio
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from quickapi.admin import admin_access, setup_admin
from quickapi.admin_metrics import AdminMetrics
from quickapi.keys import CONFIG
from quickapi.usage_store import UsageStore

ALIAS = "推理, #+?' A"
ACTUAL = "provider.region/model-family-version-2026-12-03-a"
OTHER = "provider.region/model-family-version-2026-12-03-b"


class ModelIdMigrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.path = self.state / "usage.sqlite3"
        self.day = datetime.now().astimezone().date().isoformat()
        store = UsageStore(self.state)
        try:
            await store.report(1)
        finally:
            await store.close()
        # Pre-migration databases have this same table, no schema version and
        # potentially all four raw/short combinations in one day/key.
        rows = [
            ("us.anthropic.pilot", "us.anthropic.claude-test", 1),
            ("pilot", "us.anthropic.claude-test", 2),
            ("us.anthropic.pilot", "claude-test", 3),
            ("pilot", "claude-test", 4),
            ("us.anthropic.claude-test", "claude-test", 1),
            ("keep-alias", "eu.anthropic.claude", 1),
            ("us.other.pilot", "US.anthropic.claude", 1),
            ("other.us.anthropic.pilot", "us.provider.other", 1),
            ("old-empty", "", 1),
        ]
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executemany(
                "INSERT INTO daily_usage VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (self.day, alias, actual, "key", n, n - 1, 10 * n, 3 * n, n, 2 * n, 11.5 * n)
                    for alias, actual, n in rows
                ],
            )
            db.execute("PRAGMA user_version=0")

    async def test_concurrent_migration_and_write_merge_all_measures_once(self):
        first, second = UsageStore(self.state), UsageStore(self.state)
        event = {
            "day": self.day,
            "model_id": "us.anthropic.pilot",
            "resolved_model_id": "us.anthropic.claude-test",
            "key_id": "key",
            "success": 1,
            "input_tokens": 10,
            "output_tokens": 3,
            "cache_read_input_tokens": 1,
            "cache_write_input_tokens": 2,
            "elapsed_ms": 11.5,
        }
        try:
            await asyncio.gather(first.record(**event), second.record(**event))
        finally:
            await asyncio.gather(first.close(), second.close())
        for _ in range(2):
            metrics = AdminMetrics(self.state)
            try:
                short = await metrics.usage(1, model_id="pilot", resolved_model_id="claude-test")
                old_url = await metrics.usage(
                    1, model_id="us.anthropic.pilot", resolved_model_id="us.anthropic.claude-test"
                )
                self.assertEqual(old_url, short)
                self.assertEqual(
                    short["totals"],
                    {
                        "calls": 12,
                        "success": 8,
                        "failed": 4,
                        "input_tokens": 120,
                        "output_tokens": 36,
                        "cache_read_input_tokens": 12,
                        "cache_write_input_tokens": 24,
                        "avg_ms": 11.5,
                    },
                )
                self.assertEqual((await metrics.usage(1))["totals"]["calls"], 17)
                self.assertEqual(
                    (await metrics.usage(1, resolved_model_id=""))["totals"]["calls"], 1
                )
                expected_options = [
                    "",
                    "US.anthropic.claude",
                    "claude-test",
                    "eu.anthropic.claude",
                    "us.provider.other",
                ]
                self.assertEqual(short["model_options"]["resolved_model_ids"], expected_options)
                for value in ("us.anthropic.claude-test", "claude-test"):
                    self.assertEqual(await metrics.model_routes(value), {"claude-test": ["pilot"]})
                observed = await metrics.observed_models(1)
                self.assertEqual(
                    next(r for r in observed["data"] if r["resolved_model_id"] == "claude-test")[
                        "calls"
                    ],
                    13,
                )
            finally:
                await metrics.close()
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM daily_usage").fetchone()[0], 6)
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)

    async def test_failed_migration_restores_original_rows_and_retries(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            before = db.execute("SELECT * FROM daily_usage ORDER BY 1,2,3,4").fetchall()
            db.execute("""
                CREATE TRIGGER abort_merge BEFORE INSERT ON daily_usage WHEN NEW.model_id = 'pilot'
                BEGIN SELECT RAISE(ABORT, 'simulated merge failure'); END
            """)
        metrics = AdminMetrics(self.state)
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                await metrics.usage(1)
            with closing(sqlite3.connect(self.path)) as db, db:
                after = db.execute("SELECT * FROM daily_usage ORDER BY 1,2,3,4").fetchall()
                self.assertEqual(after, before)
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 0)
                db.execute("DROP TRIGGER abort_merge")
            recovered = await metrics.usage(1, model_id="pilot")
            self.assertEqual(recovered["totals"]["calls"], 10)
        finally:
            await metrics.close()


class ModelRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_historical_successes_rank_real_aliases_across_keys_and_exact_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            store = UsageStore(state)
            try:
                for alias, actual, success, day, key in [
                    # Long before the dashboard window; both keys/dates establish the same route.
                    (ALIAS, ACTUAL, 1, "2020-01-01", "key-1"),
                    (ALIAS, ACTUAL, 1, "2020-01-02", "key-2"),
                    ("A", ACTUAL, 1, "2020-01-01", "key-1"),
                    ("A", ACTUAL, 0, "2020-01-01", "key-1"),
                    ("A", ACTUAL, 0, "2020-01-01", "key-1"),
                    ("B", ACTUAL, 1, "2020-01-01", "key-1"),
                    ("failed", ACTUAL, 0, "2020-01-01", "key-1"),
                    (ACTUAL, ACTUAL, 1, "2020-01-01", "key-1"),
                    ("", ACTUAL, 1, "2020-01-01", "key-1"),
                    ("B", "", 1, "2020-01-01", "key-1"),
                    ("B", OTHER, 1, "2020-01-01", "key-1"),
                    ("self-only", "self-only", 1, "2020-01-01", "key-1"),
                ]:
                    await store.record(
                        day=day,
                        model_id=alias,
                        resolved_model_id=actual,
                        key_id=key,
                        success=success,
                        input_tokens=0,
                        output_tokens=0,
                        elapsed_ms=1,
                        cache_read_input_tokens=0,
                        cache_write_input_tokens=0,
                    )
            finally:
                await store.close()
            metrics = AdminMetrics(state)
            try:
                expected = {ACTUAL: [ALIAS, "A", "B"], OTHER: ["B"]}
                self.assertEqual(await metrics.model_routes(), expected)
                self.assertEqual(await metrics.model_routes(ACTUAL), {ACTUAL: expected[ACTUAL]})
                for value in ("", "missing", "self-only", ACTUAL.upper(), "' OR 1=1 --"):
                    self.assertEqual(await metrics.model_routes(value), {})
            finally:
                await metrics.close()


class ModelUsageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state = Path(tmp.name)
        self.today = datetime.now().astimezone().date()
        seed = UsageStore(state)
        try:
            for age, alias, actual, key, ok, elapsed in (
                (0, ALIAS, ACTUAL, "k-a", 1, 10),
                (0, ALIAS, ACTUAL, "k-b", 0, 30),
                (1, ALIAS, ACTUAL, "k-a", 1, 30),
                (0, "B", ACTUAL, "k-a", 1, 70),
                (0, ALIAS, OTHER, "k-b", 1, 9),
                (0, "", ACTUAL, "k-b", 1, 60),
                (0, ALIAS, "", "k-a", 0, 1),
                (0, "", "", "k-b", 0, 2),
                (29, "old", "last-month", "k-a", 1, 30),
                (30, "expired", "out-of-window", "k-a", 1, 30),
            ):
                await seed.record(
                    day=(self.today - timedelta(days=age)).isoformat(),
                    model_id=alias,
                    resolved_model_id=actual,
                    key_id=key,
                    success=ok,
                    input_tokens=10,
                    output_tokens=2,
                    cache_read_input_tokens=4,
                    cache_write_input_tokens=1,
                    elapsed_ms=elapsed,
                )
        finally:
            await seed.close()
        metrics = AdminMetrics(state)
        self.addAsyncCleanup(metrics.close)
        app = web.Application(middlewares=[admin_access])
        app[CONFIG] = {"quick": {"agent_modes": {ALIAS: "smart"}}}
        setup_admin(app, metrics, None)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def get_report(self, route="/admin/api/usage", **query):
        response = await self.client.get(route, params=query, headers={"X-QuickAPI-Admin": "1"})
        self.assertEqual(response.status, 200)
        return await response.json()

    async def test_usage_filters_total_series_keys_models_and_leaves_period_selectors_unfiltered(
        self,
    ):
        report = await self.get_report(model_id=ALIAS, resolved_model_id=ACTUAL)
        self.assertEqual(report["days"], 7)
        self.assertEqual(
            report["model_options"],
            {
                "model_ids": ["", "B", ALIAS],
                "resolved_model_ids": ["", ACTUAL, OTHER],
            },
        )
        self.assertEqual(report["totals"]["calls"], 3)
        self.assertEqual(report["totals"]["input_tokens"], 30)
        self.assertEqual(report["totals"]["output_tokens"], 6)
        self.assertEqual(report["totals"]["cache_read_input_tokens"], 12)
        self.assertEqual([d["calls"] for d in report["series"]], [0, 0, 0, 0, 0, 1, 2])
        self.assertEqual({r["key_id"]: r["calls"] for r in report["keys"]}, {"k-a": 2, "k-b": 1})
        self.assertEqual(
            report["models"], [{"model_id": ALIAS, "resolved_model_id": ACTUAL, **report["totals"]}]
        )
        for query, count in (
            ({}, 8),
            ({"model_id": ALIAS}, 5),
            ({"resolved_model_id": ACTUAL}, 5),
            ({"model_id": ""}, 2),
            ({"resolved_model_id": ""}, 2),
            ({"model_id": "", "resolved_model_id": ""}, 1),
            ({"model_id": "' OR 1=1 --"}, 0),
        ):
            with self.subTest(query=query):
                filtered = await self.get_report(**query)
                self.assertEqual(filtered["totals"]["calls"], count)
                self.assertEqual(sum(d["calls"] for d in filtered["series"]), count)
                self.assertEqual(sum(k["calls"] for k in filtered["keys"]), count)
                self.assertEqual(sum(m["calls"] for m in filtered["models"]), count)
                self.assertEqual(filtered["model_options"], report["model_options"])

    async def test_observed_groups_full_actual_ids_across_aliases_keys_and_days(self):
        route = "/admin/api/models/observed"
        report = await self.get_report(route)
        self.assertEqual(report["days"], 30)
        self.assertTrue(report["timezone"])
        self.assertEqual(
            [r["resolved_model_id"] for r in report["data"]], [ACTUAL, "last-month", OTHER]
        )
        self.assertEqual(
            report["data"][0],
            {
                "resolved_model_id": ACTUAL,
                "model_ids": ["", "B", ALIAS],
                "calls": 5,
                "success": 4,
                "failed": 1,
                "input_tokens": 50,
                "output_tokens": 10,
                "avg_ms": 40.0,
            },
        )
        day = await self.get_report(route, days="1")
        self.assertEqual(day["data"][0]["calls"], 4)
        self.assertEqual(day["data"][0]["avg_ms"], 42.5)
        self.assertEqual([r["resolved_model_id"] for r in day["data"]], [ACTUAL, OTHER])
        catalog = await self.get_report("/admin/api/models")
        self.assertEqual(catalog, {"data": [{"id": ALIAS, "agent_mode": "smart"}]})
        for endpoint in (route, "/admin/api/usage"):
            response = await self.client.get(
                endpoint, params={"days": "3"}, headers={"X-QuickAPI-Admin": "1"}
            )
            self.assertEqual(response.status, 400)
            response = await self.client.get(endpoint)
            self.assertEqual(response.status, 403)
