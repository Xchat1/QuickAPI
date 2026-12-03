import asyncio
import unittest
from tempfile import SpooledTemporaryFile
from unittest.mock import patch

from quickapi.admin_metrics import CallUsage, current_call
from quickapi.errors import UpstreamError
from quickapi.exact_model import verified_turn


async def source(*events):
    for event in events:
        if isinstance(event, Exception):
            raise event
        yield event


class ExactModelTests(unittest.IsolatedAsyncioTestCase):
    async def test_waits_for_completion_then_replays_in_original_order(self):
        release, received = asyncio.Event(), asyncio.Event()
        frames = [
            ("thinking", "分析"),
            ("text", "first\n第二行"),
            ("usage", {"resolved_model_id": "us.example-v1"}),
            ("text", ' final "part" '),
            ("done", None),
        ]

        async def paused():
            for event in frames[:-1]:
                yield event
            received.set()
            await release.wait()
            yield frames[-1]

        wrapper = verified_turn(paused(), "us.example-v1")
        first = asyncio.create_task(anext(wrapper))
        await asyncio.wait_for(received.wait(), 2)
        self.assertFalse(first.done())
        release.set()
        self.assertEqual([await first, *[row async for row in wrapper]], frames)

    async def test_mismatch_updates_usage_and_exposes_no_reply_or_tool_use(self):
        usage = {"resolved_model_id": "actual-v2", "input_tokens": 12, "output_tokens": 3}
        call = CallUsage()
        token = current_call.set(call)
        try:
            events = source(
                ("thinking", "hidden reason"),
                ("text", '{"type":"tool_use"}'),
                ("usage", usage),
                ("done", None),
            )
            with self.assertRaises(UpstreamError) as error:
                await anext(verified_turn(events, "expected-v1"))
            self.assertEqual(
                (error.exception.status, error.exception.code), (409, "model_mismatch")
            )
            self.assertIn("expected-v1", str(error.exception))
            self.assertIn("actual-v2", str(error.exception))
            self.assertNotIn("tool_use", str(error.exception))
            self.assertEqual(call.resolved_model_id, "actual-v2")
            self.assertEqual((call.input_tokens, call.output_tokens), (12, 3))
        finally:
            current_call.reset(token)

    async def test_missing_or_conflicting_identity_and_error_sanitization(self):
        for payload in (
            {},
            {"model": "target"},
            {"resolved_model_id": None},
            {"resolved_model_id": ""},
        ):
            with self.subTest(payload=payload):
                events = source(("text", "invisible"), ("usage", payload), ("done", None))
                with self.assertRaises(UpstreamError) as error:
                    await anext(verified_turn(events, "target"))
                self.assertEqual(
                    (error.exception.status, error.exception.code), (409, "model_unverified")
                )
        values = [{"resolved_model_id": value} for value in ("TARGET", "target")]
        with self.assertRaises(UpstreamError) as error:
            await anext(
                verified_turn(source(*[("usage", v) for v in values], ("done", None)), "target")
            )
        self.assertEqual(error.exception.code, "model_mismatch")
        unsafe = "https://example.invalid/?token=fixture-never-echo"
        with self.assertRaises(UpstreamError) as error:
            await anext(
                verified_turn(
                    source(("usage", {"resolved_model_id": unsafe}), ("done", None)), "bad\nrequest"
                )
            )
        self.assertNotIn("fixture-never-echo", str(error.exception))
        self.assertNotIn("bad\nrequest", str(error.exception))

    async def test_incomplete_turn_and_upstream_error_never_replay_partial_output(self):
        confirmed = ("usage", {"resolved_model_id": "wanted"})
        with self.assertRaises(UpstreamError) as incomplete:
            await anext(verified_turn(source(("text", "partial"), confirmed), "wanted"))
        self.assertEqual(incomplete.exception.status, 502)
        original = UpstreamError("source refused", 403, "content_filter")
        with self.assertRaises(UpstreamError) as failure:
            await anext(verified_turn(source(confirmed, ("text", "partial"), original), "wanted"))
        self.assertIs(failure.exception, original)
        with self.assertRaises(UpstreamError) as late:
            await anext(verified_turn(source(confirmed, ("done", None), original), "wanted"))
        self.assertIs(late.exception, original)

    async def test_spills_to_bounded_buffer_and_cleans_up_on_cancellation(self):
        closed, waiting = asyncio.Event(), asyncio.Event()

        async def pending():
            try:
                yield "text", "x" * 256
                waiting.set()
                await asyncio.Event().wait()
            finally:
                closed.set()

        with (
            SpooledTemporaryFile(max_size=32, mode="w+b") as temp,
            patch("quickapi.exact_model.SpooledTemporaryFile", return_value=temp),
            patch("quickapi.exact_model._MEMORY_LIMIT", 32),
        ):
            task = asyncio.create_task(anext(verified_turn(pending(), "target")))
            await asyncio.wait_for(waiting.wait(), 2)
            self.assertGreater(temp.tell(), 32)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(closed.is_set())
            self.assertTrue(temp.closed)
        with patch("quickapi.exact_model._TURN_LIMIT", 60):
            with self.assertRaises(UpstreamError) as limit:
                await anext(verified_turn(source(("text", "y" * 100)), "target"))
            self.assertEqual(limit.exception.code, "model_verification_limit")

    async def test_exact_match_recognizes_only_the_single_us_anthropic_namespace(self):
        requested = "claude-v1"
        raw_usage = {"resolved_model_id": "us.anthropic.claude-v1"}
        frames = [("text", "Literal us.anthropic.claude-v1"), ("usage", raw_usage), ("done", None)]
        self.assertEqual(
            [event async for event in verified_turn(source(*frames), requested)], frames
        )
        for native, shown in (
            ("us.anthropic.claude-v2", "claude-v2"),
            ("eu.anthropic.claude-v1", "eu.anthropic.claude-v1"),
            ("us.anthropic.us.anthropic.claude-v1", "us.anthropic.claude-v1"),
            ("US.anthropic.claude-v1", "US.anthropic.claude-v1"),
            ("org/us.anthropic.claude-v1", "org/us.anthropic.claude-v1"),
        ):
            with self.subTest(native=native):
                events = source(("usage", {"resolved_model_id": native}), ("done", None))
                with self.assertRaises(UpstreamError) as failure:
                    await anext(verified_turn(events, requested))
                self.assertEqual(
                    (failure.exception.status, failure.exception.code), (409, "model_mismatch")
                )
                self.assertIn("Requested model claude-v1 ", str(failure.exception))
                self.assertIn("Quick reported " + shown + ".", str(failure.exception))
                if native != shown:
                    self.assertNotIn(native, str(failure.exception))

    async def test_mismatch_error_applies_safety_check_after_shortening(self):
        private_model = "sk-" + "x" * 32
        secret_shaped = "us.anthropic." + private_model
        events = source(("usage", {"resolved_model_id": secret_shaped}), ("done", None))
        with self.assertRaises(UpstreamError) as error:
            await anext(verified_turn(events, "claude-v1"))
        self.assertEqual(error.exception.code, "model_mismatch")
        self.assertNotIn(private_model, str(error.exception))
