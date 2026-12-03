import json
import unittest

from quickapi.api_prompt import render
from quickapi.responses_input import to_chat_request


class ResponsesInputTests(unittest.TestCase):
    def test_string_and_role_history_with_reasoning_effort(self):
        chat, custom = to_chat_request(
            {
                "model": "quick",
                "stream": True,
                "input": "你好",
                "instructions": "Be concise.",
                "reasoning": {"effort": "high", "summary": "auto"},
                "previous_response_id": "resp_123",
            }
        )
        self.assertEqual(render(chat, False).text, "System: Be concise.\n\nUser: 你好")
        self.assertEqual(
            (chat["model"], chat["stream"], chat["reasoning_effort"], custom),
            ("quick", True, "high", set()),
        )
        chat, _ = to_chat_request(
            {
                "input": [
                    {"role": "system", "content": "policy"},
                    {"role": "developer", "content": [{"type": "input_text", "text": "details"}]},
                    {"type": "reasoning", "encrypted_content": "private ciphertext", "summary": []},
                    {
                        "type": "reasoning",
                        "summary": [{"type": "summary_text", "text": "Reviewed the inputs."}],
                    },
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "answer"}],
                    },
                    {
                        "role": "user",
                        "content": [
                            {"type": "input_image", "image_url": "data:image/png;base64,aGk="},
                            {"type": "input_text", "text": "inspect"},
                        ],
                    },
                ]
            }
        )
        prompt = render(chat, False)
        self.assertIn("Assistant: answer", prompt.text)
        self.assertIn("Reviewed the inputs.", prompt.text)
        self.assertNotIn("ciphertext", prompt.text)
        self.assertEqual(prompt.final, "User: inspect")
        self.assertEqual(prompt.attachments[0].data, b"hi")

    def test_function_custom_and_namespaces_in_tool_loop(self):
        patch_text = "*** Begin Patch\nfixture\n*** End Patch"
        tools = [
            {"type": "function", "name": "read", "parameters": {"type": "object"}, "strict": False},
            {
                "type": "namespace",
                "name": "workspace",
                "description": "Edit this workspace.",
                "tools": [
                    {
                        "type": "custom",
                        "name": "apply_patch",
                        "format": {
                            "type": "grammar",
                            "syntax": "lark",
                            "definition": "start: /.+/",
                        },
                    }
                ],
            },
        ]
        body = {
            "tools": tools,
            "input": [
                {"role": "user", "content": "update fixture"},
                {
                    "type": "function_call",
                    "id": "fc_not_call_id",
                    "call_id": "c1",
                    "name": "read",
                    "arguments": "{}",
                },
                {
                    "type": "function_call_output",
                    "call_id": "c1",
                    "output": [
                        {"type": "input_text", "text": "read output"},
                        {"type": "input_file", "filename": "fixture.txt", "file_data": "aGk="},
                    ],
                },
                {
                    "type": "custom_tool_call",
                    "call_id": "c2",
                    "namespace": "workspace",
                    "name": "apply_patch",
                    "input": patch_text,
                },
                {"type": "custom_tool_call_output", "call_id": "c2", "output": "edit completed"},
            ],
        }
        chat, custom = to_chat_request(body)
        self.assertEqual(custom, {"workspace.apply_patch"})
        schema = chat["tools"][1]["function"]["parameters"]
        self.assertEqual(schema["required"], ["input"])
        self.assertIn("lark", schema["properties"]["input"]["description"])
        assistant = next(
            m for m in chat["messages"] if m.get("tool_calls", [{}])[0].get("id") == "c2"
        )
        self.assertEqual(
            json.loads(assistant["tool_calls"][0]["function"]["arguments"]), {"input": patch_text}
        )
        prompt = render(chat, False)
        self.assertEqual(prompt.tool_names, {"read", "workspace.apply_patch"})
        self.assertIn('ToolCall read({}) [id="c1"]', prompt.text)
        self.assertIn('Tool [id="c2"]: edit completed', prompt.text)
        self.assertNotIn("fc_not_call_id", prompt.text)
        self.assertEqual(prompt.attachments[0].data, b"hi")
        self.assertEqual(prompt.attachments[0].name, "fixture.txt")

    def test_forced_named_selection_and_none(self):
        tools = [{"type": "function", "name": "read"}, {"type": "custom", "name": "apply_patch"}]
        chosen, custom = to_chat_request(
            {"input": "x", "tools": tools, "tool_choice": {"type": "custom", "name": "apply_patch"}}
        )
        self.assertEqual(render(chosen, False).tool_names, {"apply_patch"})
        self.assertEqual(custom, {"apply_patch"})
        self.assertIn("must call", render(chosen, False).text)
        disabled, custom = to_chat_request({"input": "x", "tools": tools, "tool_choice": "none"})
        self.assertEqual(render(disabled, False).tool_names, set())
        self.assertEqual(custom, set())
        for bad in ("required", {"type": "custom", "name": "missing"}, {"type": "allowed_tools"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                to_chat_request({"input": "x", "tools": [], "tool_choice": bad})

    def test_explicit_errors_for_incompatible_or_ambiguous_features(self):
        cases = [
            {"tools": [{"type": "web_search"}]},
            {"tools": [{"type": "file_search"}]},
            {"tools": [{"type": "tool_search", "execution": "client"}]},
            {"tools": [{"type": "function", "name": "x"}, {"type": "custom", "name": "x"}]},
            {"tools": [{"type": "function", "name": "ns.x"}]},
            {"input": [{"type": "item_reference", "id": "saved"}]},
            {"input": [{"id": "saved"}]},
            {"input": [{"role": "user", "content": [{"type": "input_image", "file_id": "saved"}]}]},
            {"input": [{"type": "function_call_output", "output": "ok"}]},
            {"input": [{"type": "remote_mcp_call", "id": "saved"}]},
            {"conversation": "conv_saved"},
            {"prompt": {"id": "prompt_saved"}},
            {"text": {"format": {"type": "json_schema"}}},
            {"parallel_tool_calls": 1},
            {"metadata": {"key": 123}},
            {"metadata": ["bad"]},
            {"metadata": {"key": "x" * 513}},
            {"reasoning": {"effort": {"x": 1}}},
            {"reasoning": {"summary": True}},
            {"tool_choice": {}},
            {"tools": ""},
        ]
        for change in cases:
            with self.subTest(change=change), self.assertRaises((TypeError, ValueError)):
                to_chat_request({"input": "x", **change})

    def test_valid_sdk_options(self):
        body = {
            "input": "ok",
            "parallel_tool_calls": False,
            "text": {"verbosity": "medium"},
            "metadata": {"env": "fixture"},
            "reasoning": {"summary": "auto", "effort": "xhigh"},
        }
        chat, _ = to_chat_request(body)
        self.assertEqual(chat["reasoning_effort"], "xhigh")
