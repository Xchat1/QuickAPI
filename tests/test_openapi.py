import json
import tempfile
from pathlib import Path

from aiohttp.test_utils import AioHTTPTestCase

from quickapi.app import create_app
from quickapi.config import load_config


class PublicContractTests(AioHTTPTestCase):
    async def get_application(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        state = Path(workspace.name)
        path = state / "fixture.yaml"
        path.write_text("api:\n  api_key: fixture-only-master\n", encoding="utf-8")
        config = load_config(str(path))
        config["quick"]["agent_path"] = str(state / "absent-agent")
        return create_app(config, state, settings_path=path)

    async def test_unauthenticated_document_covers_actual_public_routes(self):
        response = await self.client.get("/openapi.json")
        self.assertEqual(response.status, 200)
        spec = await response.json()
        self.assertEqual(spec["openapi"], "3.1.0")
        self.assertEqual(spec["servers"], [{"url": "/"}])
        self.assertEqual(spec["paths"]["/openapi.json"]["get"]["security"], [])
        actual = {
            (route.resource.canonical, route.method.lower())
            for route in self.app.router.routes()
            if route.method != "HEAD" and not route.resource.canonical.startswith("/admin")
        }
        documented = {
            (path, method) for path, methods in spec["paths"].items() for method in methods
        }
        self.assertEqual(documented, actual)
        self.assertIn(("/v1/models/{model_id}", "get"), actual)
        self.assertEqual(set(spec["paths"]["/v1/responses"]), {"post"})
        self.assertNotIn("fixture-only-master", json.dumps(spec))
        self.assertEqual((await self.client.get("/v1/models")).status, 401)
        methods = spec["components"]["securitySchemes"]
        self.assertEqual(methods["ApiKeyAuth"]["name"], "x-api-key")
        self.assertEqual(methods["BearerAuth"]["scheme"], "bearer")
        self.assertEqual(spec["security"], [{"BearerAuth": []}, {"ApiKeyAuth": []}, {}])

    async def test_schemas_resolve_and_streams_describe_actual_events(self):
        spec = await (await self.client.get("/openapi.json")).json()
        pending = [spec]
        while pending:
            item = pending.pop()
            if isinstance(item, dict):
                if "$ref" in item:
                    reference = item["$ref"].split("/")
                    self.assertEqual(reference[:3], ["#", "components", "schemas"])
                    self.assertIn(reference[3], spec["components"]["schemas"])
                pending.extend(item.values())
            elif isinstance(item, list):
                pending.extend(item)
        for path in ("/v1/chat/completions", "/v1/messages", "/v1/responses"):
            operation = spec["paths"][path]["post"]
            self.assertTrue(operation["requestBody"]["required"])
            self.assertIn("401", operation["responses"])
            self.assertIn("429", operation["responses"])
            self.assertIn("504", operation["responses"])
            content = operation["responses"]["200"]["content"]
            self.assertEqual(set(content), {"application/json", "text/event-stream"})
            frames = content["text/event-stream"]["example"].strip().split("\n\n")
            if path.endswith(("/messages", "/responses")):
                events = []
                for frame in frames:
                    event, data = frame.splitlines()
                    payload = json.loads(data.removeprefix("data: "))
                    self.assertEqual(payload["type"], event.removeprefix("event: "))
                    events.append(payload)
                if path.endswith("/messages"):
                    self.assertEqual(events[-1]["type"], "message_stop")
                else:
                    self.assertEqual(events[0]["type"], "response.created")
                    self.assertEqual(events[-1]["type"], "response.completed")
                    self.assertEqual(
                        [e["sequence_number"] for e in events], list(range(len(events)))
                    )
                    completed = events[-1]["response"]
                    self.assertEqual(completed["object"], "response")
                    self.assertEqual(completed["model"], "claude-sonnet-5-5")
                    self.assertEqual(completed["usage"]["total_tokens"], 3)
                    deltas = [
                        e["delta"]
                        for e in events
                        if e["type"] == "response.output_text.delta"
                    ]
                    self.assertEqual(
                        "".join(deltas), completed["output"][0]["content"][0]["text"]
                    )
            else:
                self.assertEqual(frames[-1], "data: [DONE]")
                self.assertEqual(
                    json.loads(frames[0].removeprefix("data: "))["object"],
                    "chat.completion.chunk",
                )
        single = spec["paths"]["/v1/models/{model_id}"]["get"]
        self.assertEqual(single["parameters"][0]["in"], "path")
        self.assertTrue(single["parameters"][0]["required"])
        self.assertIn("404", single["responses"])

    async def test_responses_documents_history_and_client_tools(self):
        spec = await (await self.client.get("/openapi.json")).json()
        post = spec["paths"]["/v1/responses"]["post"]
        body = post["requestBody"]["content"]["application/json"]
        schemas = spec["components"]["schemas"]
        request = schemas[body["schema"]["$ref"].rsplit("/", 1)[1]]
        self.assertIn("input", request["required"])
        fields = request["properties"]
        self.assertTrue(fields["store"]["default"])
        self.assertIn("previous_response_id", fields)
        self.assertFalse(body["example"]["store"])
        self.assertIsInstance(body["example"]["input"], str)
        tools = fields["tools"]["items"]["oneOf"]
        kinds = {t["properties"]["type"]["const"] for t in tools}
        self.assertTrue({"function", "custom"} <= kinds)
        items = schemas["ResponsesInputItem"]["oneOf"]
        kinds = {t["properties"]["type"]["const"] for t in items}
        self.assertTrue(
            {
                "message",
                "function_call",
                "custom_tool_call",
                "function_call_output",
                "custom_tool_call_output",
            }
            <= kinds
        )
        self.assertIn("previous_response_id", post["responses"]["404"]["description"])
