"""Bounded native tool streams. All frames are synthetic, no live endpoints."""
import json
import unittest
from unittest.mock import patch

from desk import model_gateway_protocol as protocol
from desk.model_gateway_protocol import StreamUsageTracker


def frame(obj):
    return ("data: " + json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\r\n\r\n").encode()


def chat(value, channel=0, choice=0):
    return {"choices": [{"index": choice, "delta": {"tool_calls": [
        {"index": channel, "function": {"arguments": value}},
    ]}}]}


def messages(value, index=1):
    return {"type": "content_block_delta", "index": index, "delta": {
        "type": "input_json_delta", "partial_json": value,
    }}


def responses(value, item="slot"):
    return {"type": "response.function_call_arguments.delta", "item_id": item, "delta": value}


def legacy(value):
    return {"choices": [{"index": 0, "delta": {"function_call": {"arguments": value}}}]}


class StreamGuardTests(unittest.TestCase):
    def start(self, name="chat"):
        return StreamUsageTracker(name, 0, clock=lambda: 1)

    def test_different_sse_deltas_and_network_chunks_detect_the_same_period(self):
        for name, event in (("chat", chat), ("chat", legacy), ("messages", messages), ("responses", responses)):
            with self.subTest(protocol=name, event=event.__name__):
                t = self.start(name)
                text = "重复abc=" * 7200
                pieces = []
                pos = 0
                while pos < len(text):
                    end = pos + (29 if len(pieces) % 2 else 46)
                    pieces.append(frame(event(text[pos:end])))
                    pos = end
                wire = b": heartbeat\r\n\r\n".join(pieces)
                for offset in range(0, len(wire), 13):
                    t.feed(wire[offset:offset + 13])
                self.assertEqual(t.abort_reason, "repeated_tool_arguments")
                self.assertEqual(t.finish()["prompt_tokens"], 0)
                self.assertFalse(t._tools)
                self.assertFalse(t._buf)

    def test_responses_output_index_and_chat_multiple_choices(self):
        response = responses("x" * 128)
        response["output_index"] = 1
        del response["item_id"]
        t = self.start("responses")
        t.feed(frame(response) * 530)
        self.assertEqual(t.abort_reason, "repeated_tool_arguments")
        t = self.start()
        row = chat("x" * 128, choice=2)
        row["choices"].insert(0, {"index": 0, "delta": {"content": "ordinary"}})
        t.feed(frame(row) * 530)
        self.assertEqual(t.abort_reason, "repeated_tool_arguments")

    def test_long_valid_payloads_and_non_parameter_fields_are_unaffected(self):
        for name, event in (("chat", chat), ("messages", messages), ("responses", responses)):
            t = self.start(name)
            t.feed(frame(event("A" * 1024 * 1024)))
            for number in range(320):
                t.feed(frame(event("row %05d " % number + "x" * 100)))
            for value in ("", " \t " * 56):
                t.feed(frame(event(value)) * 190)
            t.feed(frame(event("Z" * 1024 * 1024)))
            t.finish()
            self.assertFalse(t.abort_reason)
        for name, event in (
            ("chat", {"choices": [{"delta": {"content": "x" * 256, "reasoning_content": "y" * 256}}]}),
            ("messages", {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "s" * 256}}),
            ("responses", {"type": "response.function_call_arguments.done", "arguments": "a" * 256}),
            ("gemini", {"candidates": [{"content": {"parts": [{"functionCall": {"args": {"a": "x" * 256}}}]}}]}),
        ):
            with self.subTest(protocol=name):
                t = self.start(name)
                t.feed(frame(event) * 256)
                self.assertFalse(t.abort_reason)
                self.assertFalse(t._tools)

    def test_parallel_calls_and_completed_index_reuse_never_accumulate(self):
        for name, a, b, end in (
            ("chat", chat("b" * 128), chat("b" * 128, 1), {"choices": [{"index": 0, "finish_reason": "tool_calls"}]}),
            ("chat", chat("b" * 128), chat("b" * 128, choice=1), {"choices": [{"index": 0, "finish_reason": "stop"}]}),
            ("messages", messages("b" * 128, 0), messages("b" * 128, 1), {"type": "content_block_stop", "index": 0}),
            ("responses", responses("b" * 128, "a"), responses("b" * 128, "b"),
             {"type": "response.function_call_arguments.done", "item_id": "a"}),
        ):
            with self.subTest(protocol=name):
                t = self.start(name)
                t.feed((frame(a) + frame(b)) * 90)
                self.assertFalse(t.abort_reason)
                t.feed(frame(end) + frame(a) * 90)
                self.assertFalse(t.abort_reason)
                t.feed(frame(a) * 440)
                self.assertEqual(t.abort_reason, "repeated_tool_arguments")

    def test_conservative_cutoffs_allow_padding_and_short_blank_runs(self):
        for value, limit in (("A" * 128, 512), (" " * 128, 1032)):
            with self.subTest(limit=limit):
                t = self.start()
                t.feed(frame(chat(value)) * 136)
                self.assertFalse(t.abort_reason, "legitimate 17 KiB padding")
                t.feed(frame(chat(value)) * (limit - 137))
                self.assertFalse(t.abort_reason)
                t.feed(frame(chat(value)))
                self.assertEqual(t.abort_reason, "repeated_tool_arguments")

    def test_one_frame_does_not_count_as_many_events_and_channel_storage_is_bounded(self):
        t = self.start()
        obj = chat("s" * 128)
        obj["choices"][0]["delta"]["tool_calls"] *= 160
        t.feed(frame(obj))
        for i in range(200):
            t.feed(frame(chat("s", i)))
        for invalid in ([], {}, True, -1, None, 10**30):
            t.feed(frame(chat("a" * 136, invalid)) * 3)
        self.assertLessEqual(len(t._tools), 32)
        self.assertFalse(t.abort_reason)
        t.finish()
        self.assertFalse(t._tools)

    def test_ignore_done_and_usage_after_stop_keep_existing_counters(self):
        t = self.start()
        t.feed(frame({"usage": {"prompt_tokens": 10, "completion_tokens": 3}}))
        t.feed(frame(chat("payload!" * 16)) * 520 + frame({"usage": {"prompt_tokens": 999}}))
        t.feed(frame({"usage": {"completion_tokens": 999}}))
        stats = t.finish()
        self.assertEqual((stats["prompt_tokens"], stats["completion_tokens"]), (10, 3))
        self.assertEqual(t.abort_reason, "repeated_tool_arguments")
        self.assertNotIn("payload!", repr(vars(t)))

    def test_no_newline_is_bounded_and_a_valid_unterminated_tail_is_parsed_once(self):
        with patch.object(protocol, "SSE_LINE_LIMIT", 128):
            t = self.start()
            t.feed(b"data:" + b"x" * 123)
            self.assertFalse(t.abort_reason)
            t.feed(b"x")
            self.assertEqual(t.abort_reason, "event_line_too_long")
            self.assertFalse(t._buf)
            t.finish()
            t = self.start()
            t.feed(b"data:"+b"x"*124+b"\n\n")
            self.assertEqual(t.abort_reason, "event_line_too_long")
            t = self.start()
            t.feed(b":\n" * 2000 + b'data: {"usage":{"completion_tokens":17}}')
            self.assertEqual(t.finish()["completion_tokens"], 17)
            self.assertFalse(t.abort_reason)
