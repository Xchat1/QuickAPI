import unittest

from quickapi.errors import UpstreamError
from quickapi.responses_output import ResponsesWriter


class ResponsesOutputTests(unittest.TestCase):
    def setUp(self):
        self.requested = "us.anthropic.claude-original"
        self.raw_usage = {
            "input_tokens": 8,
            "cache_write_input_tokens": 3,
            "cache_read_input_tokens": 5,
            "output_tokens": 4,
            "resolved_model_id": "us.anthropic.claude-reported",
        }

    def test_text_stream_and_completed_object(self):
        saved = []
        writer = ResponsesWriter(self.requested, "abc", on_completed=saved.append)
        events = list(writer.start(False))
        events.extend(writer.text("中文"))
        events.extend(writer.text(" us.anthropic.claude-literal"))
        self.assertFalse(saved)
        events.extend(writer.finish(False, "", [], self.raw_usage))
        self.assertEqual(
            [event["sequence_number"] for event in events], list(range(len(events)))
        )
        self.assertEqual(
            [event["type"].removeprefix("response.") for event in events],
            [
                "created",
                "in_progress",
                "output_item.added",
                "content_part.added",
                "output_text.delta",
                "output_text.delta",
                "output_text.done",
                "content_part.done",
                "output_item.done",
                "completed",
            ],
        )
        self.assertEqual(events[0]["response"]["model"], "claude-original")
        self.assertEqual(events[0]["response"]["output"], [])
        self.assertEqual(events[2]["item"]["content"], [])
        for event in events[3:8]:
            self.assertEqual(event["item_id"], "msg_abc")
            self.assertEqual((event["output_index"], event["content_index"]), (0, 0))
        value = "中文 us.anthropic.claude-literal"
        self.assertEqual(events[6]["text"], value)
        self.assertEqual(events[7]["part"]["text"], value)
        final = events[-1]["response"]
        self.assertEqual(saved, [final])
        self.assertEqual(final["id"], "resp_abc")
        self.assertEqual(final["model"], "claude-reported")
        self.assertEqual(final["output"], [events[8]["item"]])
        self.assertEqual(final["output"][0]["id"], events[2]["item"]["id"])
        self.assertEqual(
            final["usage"],
            {
                "input_tokens": 16,
                "input_tokens_details": {"cached_tokens": 5, "cache_write_tokens": 3},
                "output_tokens": 4,
                "output_tokens_details": {"reasoning_tokens": 0},
                "total_tokens": 20,
            },
        )
        regular = ResponsesWriter(self.requested, "abc").complete(
            value, [], self.raw_usage
        )
        self.assertEqual(regular["output"], final["output"])
        self.assertEqual(regular["usage"], final["usage"])

    def test_buffered_function_custom_and_namespace(self):
        raw = "*** Begin Patch\n+你好\n*** End Patch\n"
        calls = [
            {"name": "read", "id": "read-id", "input": {"path": 'a"b'}},
            {"name": "files.patch", "id": "patch-id", "input": {"input": raw}},
            {"name": "files.read", "id": "read-2", "input": {"path": "中文"}},
        ]
        writer = ResponsesWriter("quick", "xyz", {"files.patch"})
        events = [
            *writer.start(True),
            *writer.finish(True, "hidden envelope", calls, {}),
        ]
        self.assertEqual(
            [e["sequence_number"] for e in events], list(range(len(events)))
        )
        self.assertFalse(any("output_text" in e["type"] for e in events))
        final = events[-1]["response"]
        self.assertEqual(final["status"], "completed")
        self.assertIsNone(final["usage"])
        self.assertEqual(
            final["output"],
            ResponsesWriter("quick", "xyz", {"files.patch"}).complete("", calls, {})[
                "output"
            ],
        )
        for index, (out, event, field, expected) in enumerate(
            zip(
                final["output"],
                [
                    "function_call_arguments",
                    "custom_tool_call_input",
                    "function_call_arguments",
                ],
                ["arguments", "input", "arguments"],
                ['{"path":"a\\"b"}', raw, '{"path":"中文"}'],
            )
        ):
            offset = 2 + 4 * index
            added, delta, done, item_done = events[offset : offset + 4]
            self.assertEqual(added["item"][field], "")
            self.assertEqual(added["item"]["id"], out["id"])
            self.assertEqual(
                [delta["type"], done["type"]],
                [f"response.{event}.delta", f"response.{event}.done"],
            )
            self.assertEqual(delta["item_id"], out["id"])
            self.assertEqual(done["item_id"], out["id"])
            self.assertEqual(delta["delta"], expected)
            self.assertEqual(done[field], expected)
            self.assertEqual(
                [e["output_index"] for e in [added, delta, done, item_done]],
                [index] * 4,
            )
            self.assertEqual(item_done["item"], out)
            self.assertEqual(out["call_id"], calls[index]["id"])
        self.assertNotIn("namespace", final["output"][0])
        self.assertEqual(final["output"][1]["namespace"], "files")
        self.assertEqual(final["output"][1]["name"], "patch")
        self.assertEqual(final["output"][2]["name"], "read")
        self.assertEqual(final["output"][2]["namespace"], "files")

    def test_malformed_free_form_is_preserved_as_text_and_empty_text_completes(self):
        for value, calls in [
            ("raw reply", [{"name": "patch", "id": "p", "input": {"wrong": []}}]),
            ("", []),
        ]:
            with self.subTest(value=value):
                writer = ResponsesWriter("model", "req", {"patch"})
                events = [*writer.start(True), *writer.finish(True, value, calls, {})]
                final = events[-1]["response"]
                self.assertEqual(final["output"][0]["type"], "message")
                self.assertEqual(final["output"][0]["content"][0]["text"], value)
                chunks = [
                    event["delta"]
                    for event in events
                    if event["type"] == "response.output_text.delta"
                ]
                self.assertEqual("".join(chunks), value)

    def test_options_allowlist_and_one_shot_callback(self):
        saved = []
        options = {
            "tools": [{"type": "custom", "name": "patch"}],
            "tool_choice": "required",
            "previous_response_id": "resp_previous",
            "store": False,
            "instructions": "Help.",
            "parallel_tool_calls": False,
            "metadata": {"topic": "general"},
            "reasoning": {"effort": "low"},
        }
        writer = ResponsesWriter(
            "us.anthropic.us.anthropic.claude",
            "r",
            custom_tools={"patch"},
            request_options={
                **options,
                "headers": {"Authorization": "test-secret"},
                "input": "sensitive-input",
                "api_key": "test-key",
                "model": "wrong-model",
            },
            on_completed=saved.append,
        )
        calls = [{"name": "patch", "id": "c1", "input": {"input": "abc"}}]
        final = writer.complete("", calls, {})
        self.assertEqual({key: final[key] for key in options}, options)
        self.assertEqual(final["model"], "us.anthropic.claude")
        for key in ["headers", "api_key", "input"]:
            self.assertNotIn(key, final)
        self.assertEqual(saved, [final])
        writer.complete("", calls, {})
        self.assertEqual(saved, [final])

    def test_required_or_named_and_parallel_tool_constraints_precede_success_events(
        self,
    ):
        read = {"id": "1", "name": "ns.read", "input": {"path": "a"}}
        write = {"id": "2", "name": "patch", "input": {"input": "a"}}
        custom = {"patch"}
        for options, calls in [
            ({"tool_choice": "required"}, []),
            ({"tool_choice": "required"}, [{**write, "input": {"wrong": "x"}}]),
            ({"tool_choice": {"type": "function", "name": "read"}}, [read]),
            (
                {
                    "tool_choice": {
                        "type": "function",
                        "name": "read",
                        "namespace": "ns",
                    }
                },
                [read, write],
            ),
            ({"tool_choice": {"type": "custom", "name": "ns.read"}}, [read]),
            ({"tool_choice": {"type": "custom", "name": "patch"}}, []),
            ({"parallel_tool_calls": False}, [read, write]),
        ]:
            with self.subTest(options=options, calls=calls):
                callbacks = []
                writer = ResponsesWriter(
                    "quick",
                    "r",
                    custom,
                    request_options=options,
                    on_completed=callbacks.append,
                )
                with self.assertRaises(UpstreamError) as failure:
                    writer.complete("raw", calls, {})
                self.assertEqual(
                    (failure.exception.status, failure.exception.code),
                    (502, "tool_choice_not_satisfied"),
                )
                with self.assertRaises(UpstreamError):
                    next(writer.finish(True, "raw", calls, {}))
                self.assertFalse(callbacks)
        for options, calls in [
            ({"tool_choice": "required"}, [read, write]),
            (
                {
                    "tool_choice": {
                        "type": "function",
                        "name": "read",
                        "namespace": "ns",
                    }
                },
                [read],
            ),
            (
                {
                    "tool_choice": {"type": "custom", "name": "patch"},
                    "parallel_tool_calls": False,
                },
                [write],
            ),
        ]:
            with self.subTest(options=options):
                writer = ResponsesWriter("quick", "r", custom, request_options=options)
                self.assertEqual(
                    len(writer.complete("raw", calls, {})["output"]), len(calls)
                )

    def test_failure_is_typed_terminal_and_preserves_partial_text(self):
        saved = []
        writer = ResponsesWriter("quick", "r", on_completed=saved.append)
        events = [*writer.start(False), *writer.text("partial")]
        events.extend(
            writer.fail({"error": {"code": "timeout", "message": "upstream timed out"}})
        )
        self.assertEqual(events[-1]["type"], "response.failed")
        self.assertEqual(events[-1]["sequence_number"], len(events) - 1)
        final = events[-1]["response"]
        self.assertEqual(final["status"], "failed")
        self.assertEqual(final["output"][0]["status"], "incomplete")
        self.assertEqual(final["output"][0]["content"][0]["text"], "partial")
        self.assertEqual(
            final["error"],
            {
                "code": "server_error",
                "type": "timeout",
                "message": "upstream timed out",
            },
        )
        self.assertFalse(saved)
        writer = ResponsesWriter("quick", "r")
        events = [
            *writer.start(True),
            *writer.fail({"error": {"code": "rate_limited", "message": "retry"}}),
        ]
        self.assertEqual(events[-1]["response"]["output"], [])
        self.assertEqual(events[-1]["response"]["error"]["code"], "rate_limit_exceeded")
