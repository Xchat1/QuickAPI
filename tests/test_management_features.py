"""Exercise management-to-public API workflows against a real, isolated HTTP app."""

import json
import tempfile
from pathlib import Path
from urllib.parse import quote

import yaml
from aiohttp.test_utils import AioHTTPTestCase

from quickapi.app import create_app
from quickapi.config import load_config

ADMIN = {"X-QuickAPI-Admin": "1"}
SPECIAL_MODEL = "lab/版本+v2:preview#blue?50%"


MODE_COUNTS = {"console": 1, "chat": 2, "messages": 3, "shared": 4}


class UsageBridge:
    async def start(self):
        pass

    async def close(self):
        pass

    def health(self):
        return {"upstream_state": "ok", "lanes": 1, "lanes_detail": []}

    async def turn(self, *, agent_mode, **kwargs):
        count = MODE_COUNTS[agent_mode]
        yield "text", "mock reply"
        usage = {
            "input_tokens": count * 10,
            "output_tokens": count * 2,
            "cache_read_input_tokens": count,
            "cache_write_input_tokens": 1,
            "resolved_model_id": f"resolved/{agent_mode}",
        }
        yield "usage", usage
        yield "usage", usage.copy()  # Repeated cumulative frames must not duplicate billing.
        yield "done", None


class ManagementFixture(AioHTTPTestCase):
    master = ""

    async def get_application(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        state = Path(temp.name)
        config = state / "fixture.yaml"
        config.write_text(
            yaml.safe_dump(
                {
                    "api": {"api_key": self.master},
                    "quick": {
                        "agent_modes": {
                            "console-alias": "console",
                            "openai-alias": "chat",
                            "messages-alias": "messages",
                            "legacy-alias": "shared",
                            SPECIAL_MODEL: "model-detail",
                        }
                    },
                },
                allow_unicode=True,
            ),
            encoding="utf-8",
        )
        return create_app(
            load_config(str(config)), state, bridge=UsageBridge(), settings_path=config
        )

    @property
    def admin_headers(self):
        if self.master:
            return {**ADMIN, "Authorization": "Bearer " + self.master}
        return ADMIN

    async def issue(self, name):
        response = await self.client.post(
            "/admin/api/keys", headers=self.admin_headers, json={"name": name}
        )
        self.assertEqual(response.status, 201)
        data = await response.json()
        self.assertTrue(data["secret"].startswith(data["prefix"]))
        return data


class InitiallyAnonymousTests(ManagementFixture):
    async def test_first_creation_closes_anonymous_access_and_final_revoke_keeps_it_closed(self):
        self.assertEqual((await self.client.get("/v1/models")).status, 200)
        before = await self.client.get("/admin/api/keys", headers=ADMIN)
        self.assertEqual(await before.json(), {"data": [], "enabled": False})
        key = await self.issue("test client")
        self.assertEqual((await self.client.get("/v1/models")).status, 401)
        self.assertEqual(
            (
                await self.client.get(
                    "/v1/models", headers={"Authorization": "Bearer " + key["secret"]}
                )
            ).status,
            200,
        )
        self.assertEqual(
            (await self.client.get("/v1/models", headers={"x-api-key": key["secret"]})).status, 200
        )
        management = await self.client.get(
            "/admin/api/keys", headers={**ADMIN, "x-api-key": key["secret"]}
        )
        self.assertEqual(management.status, 401)
        revoked = await self.client.delete(f"/admin/api/keys/{key['id']}", headers=ADMIN)
        self.assertEqual(revoked.status, 200)
        public = await revoked.json()
        self.assertNotIn("secret", public)
        self.assertIsNotNone(public["revoked_at"])
        after = await self.client.get("/admin/api/keys", headers=ADMIN)
        self.assertEqual(await after.json(), {"data": [public], "enabled": True})
        for headers in ({}, {"x-api-key": key["secret"]}):
            self.assertEqual((await self.client.get("/v1/models", headers=headers)).status, 401)


class ConfiguredManagementTests(ManagementFixture):
    master = "legacy-fixture-key"

    async def test_configured_key_preserves_management_and_client_credentials_stay_scoped(self):
        self.assertEqual((await self.client.get("/v1/models")).status, 401)
        self.assertEqual((await self.client.get("/admin/api/status", headers=ADMIN)).status, 401)
        self.assertEqual(
            (await self.client.get("/v1/models", headers={"x-api-key": self.master})).status, 200
        )
        named = await self.issue("client fixture")
        client = {"x-api-key": named["secret"]}
        self.assertEqual((await self.client.get("/v1/models", headers=client)).status, 200)
        for path in ("/admin/api/status", "/admin/api/settings", "/admin/api/usage"):
            self.assertEqual((await self.client.get(path, headers={**ADMIN, **client})).status, 401)
        self.assertEqual(
            (
                await self.client.delete(
                    f"/admin/api/keys/{named['id']}", headers={**ADMIN, **client}
                )
            ).status,
            401,
        )
        self.assertEqual(
            (
                await self.client.post("/admin/api/chat", headers={**ADMIN, **client}, json={})
            ).status,
            401,
        )
        self.assertEqual((await self.client.get("/v1/models", headers=client)).status, 200)
        self.assertEqual(
            (await self.client.get("/admin/api/status", headers=self.admin_headers)).status, 200
        )

    async def test_model_detail_and_catalog_accept_encoded_model_ids(self):
        api_headers = {"Authorization": "Bearer " + self.master}
        encoded = quote(SPECIAL_MODEL, safe="")
        found = await self.client.get("/v1/models/" + encoded, headers=api_headers)
        self.assertEqual(found.status, 200)
        row = await found.json()
        self.assertEqual(row["id"], SPECIAL_MODEL)
        self.assertEqual(row["agent_mode"], "model-detail")
        catalog = await self.client.get("/admin/api/models", headers=self.admin_headers)
        self.assertIn(
            {"id": SPECIAL_MODEL, "agent_mode": "model-detail"}, (await catalog.json())["data"]
        )
        missing = await self.client.get("/v1/models/no-such-model", headers=api_headers)
        self.assertEqual(missing.status, 404)
        self.assertEqual((await missing.json())["error"]["code"], "model_not_found")

    async def test_usage_for_admin_legacy_and_both_named_client_protocols(self):
        openai, anthropic = await self.issue("OpenAI"), await self.issue("Anthropic")
        cases = (
            ("/admin/api/chat", "console-alias", "console", self.admin_headers, "admin"),
            (
                "/v1/chat/completions",
                "openai-alias",
                "chat",
                {"Authorization": "Bearer " + openai["secret"]},
                openai["id"],
            ),
            (
                "/v1/messages",
                "messages-alias",
                "messages",
                {"x-api-key": anthropic["secret"]},
                anthropic["id"],
            ),
            (
                "/v1/chat/completions",
                "legacy-alias",
                "shared",
                {"x-api-key": self.master},
                "legacy",
            ),
        )
        for route, alias, mode, headers, _ in cases:
            data = {
                "model": alias,
                "messages": [{"role": "user", "content": "private fixture prompt"}],
            }
            if route == "/admin/api/chat":
                data["stream"] = True
            response = await self.client.post(route, headers=headers, json=data)
            self.assertEqual(response.status, 200)
            if data.get("stream"):
                self.assertEqual(response.content_type, "text/event-stream")
                self.assertIn("data: [DONE]", await response.text())
            else:
                body = await response.json()
                self.assertEqual(body["model"], "resolved/" + mode)
                self.assertIn("usage", body)
        report = await self.client.get("/admin/api/usage?days=1", headers=self.admin_headers)
        self.assertEqual(report.status, 200)
        dashboard = await report.json()
        self.assertEqual(dashboard["totals"]["calls"], len(cases))
        self.assertEqual(dashboard["totals"]["success"], len(cases))
        self.assertEqual(dashboard["totals"]["failed"], 0)
        model_rows = {row["model_id"]: row for row in dashboard["models"]}
        key_rows = {row["key_id"]: row for row in dashboard["keys"]}
        self.assertEqual(set(model_rows), {case[1] for case in cases})
        self.assertEqual(set(key_rows), {case[-1] for case in cases})
        for _, alias, mode, _, key_id in cases:
            count = MODE_COUNTS[mode]
            self.assertEqual(model_rows[alias]["resolved_model_id"], "resolved/" + mode)
            for row in (model_rows[alias], key_rows[key_id]):
                self.assertEqual(row["calls"], 1)
                self.assertEqual(row["cache_read_input_tokens"], count)
                self.assertEqual(row["cache_write_input_tokens"], 1)
                self.assertEqual(row["input_tokens"], 11 * count + 1)
                self.assertEqual(row["output_tokens"], 2 * count)
        raw = json.dumps(dashboard)
        for private in (
            openai["secret"],
            anthropic["secret"],
            self.master,
            "private fixture prompt",
        ):
            self.assertNotIn(private, raw)
