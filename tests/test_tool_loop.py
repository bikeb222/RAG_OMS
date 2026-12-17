from decimal import Decimal
import json
import sys
from time import monotonic
import unittest
from unittest.mock import Mock, patch

from oms_rag.chatgpt import Tool, MAX_PROBES, request_calls, request_model, request_plan, request_with_tools


SCHEMA = {"type": "object", "properties": {"dataset": {"type": "string"}},
          "required": ["dataset"], "additionalProperties": False}
ARGUMENTS = {"dataset": "current_orders"}
REASONING = {"type": "reasoning", "id": "r1", "encrypted_content": "encrypted", "summary": []}
FINAL = {"type": "message", "content": [{"type": "output_text", "text": '{"status": "ready"}'}]}
INVALID_PLAN = "模型未返回有效的查询计划。"
BUDGET_ERROR = {"error": "Probe budget exhausted. Return the final plan now."}


def call(call_id, *, name="probe_dataset", arguments=json.dumps(ARGUMENTS)):
    return {"type": "function_call", "name": name, "call_id": call_id, "arguments": arguments}


def response(*items, status="completed", model="luna-snap"):
    reply = Mock()
    reply.json.return_value = {"status": status, "model": model, "output": list(items)}
    return reply


class ToolLoopTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.client.RequestError = ConnectionError
        self.client.HTTPStatusError = type("HTTPStatusError", (Exception,), {})
        self.enterContext(patch.dict(sys.modules, httpx=self.client))
        settings = {"api_key": lambda: "fake", "setting": lambda key, default: default}
        self.enterContext(patch("oms_rag.chatgpt.category_settings", return_value=settings))
        self.addCleanup(request_calls.reset, request_calls.set(0))
        self.addCleanup(request_model.reset, request_model.set(("gpt-6-luna", "medium")))
        self.body = {"store": False, "instructions": "Choose a plan.", "input": "{}"}
        self.trace = []
        self.tool = Tool("probe_dataset", "Inspect a dataset.", SCHEMA, Mock(return_value={"rows": [ARGUMENTS]}))
        self.tools = [self.tool]

    def loop(self, *replies, max_calls=MAX_PROBES, deadline=None):
        self.client.post.side_effect = replies
        return request_with_tools(self.body, self.tools, trace=self.trace, max_calls=max_calls,
                                  deadline=monotonic() + 60 if deadline is None else deadline)

    def bodies(self):
        return [post.kwargs["json"] for post in self.client.post.call_args_list]

    def test_replays_all_items_and_serializes_sql_values_as_tool_output(self):
        self.body["store"] = True
        rows = [{"value": "中文", "amount": Decimal("10.20")}]
        self.tool.run.return_value = {"rows": rows, "row_count": 5}
        commentary = {"type": "message", "content": [{"type": "output_text", "text": "Checking."}]}
        items = [REASONING, commentary, call("first")]
        result = self.loop(response(*items, model="earlier-model"), response(FINAL))
        self.assertEqual(({"status": "ready"}, "luna-snap"), result)
        self.tool.run.assert_called_once_with(ARGUMENTS)
        first, second = self.bodies()
        self.assertEqual([{"role": "user", "content": "{}"}], first["input"])
        self.assertEqual([*first["input"], *items], second["input"][:-1])
        self.assertEqual({"type": "function_call_output", "call_id": "first",
                          "output": '{"rows": [{"value": "中文", "amount": "10.20"}], "row_count": 5}'},
                         second["input"][-1])
        for body in (first, second):
            self.assertFalse(body["store"])
            self.assertFalse(body["parallel_tool_calls"])
            self.assertEqual(["reasoning.encrypted_content"], body["include"])
            self.assertEqual([{"type": "function", "name": self.tool.name, "description": self.tool.description,
                               "parameters": SCHEMA, "strict": True}], body["tools"])
            self.assertEqual(self.body["instructions"], body["instructions"])
        entry, = self.trace
        self.assertGreaterEqual(entry["ms"], 0)
        self.assertEqual({"tool": self.tool.name, "arguments": ARGUMENTS, "rows": 1, "error": None, "ms": entry["ms"]},
                         entry)
        self.assertEqual(2, request_calls.get())

    def test_dispatches_to_the_named_tool(self):
        table = Tool("probe_tables", "Inspect a table.", SCHEMA, Mock(return_value={"rows": []}))
        self.tools.append(table)
        self.loop(response(call("table", name=table.name)), response(FINAL))
        table.run.assert_called_once_with(ARGUMENTS)
        self.tool.run.assert_not_called()
        self.assertEqual([self.tool.name, table.name], [tool["name"] for tool in self.bodies()[0]["tools"]])

    def test_budget_exhausted_within_one_response_answers_every_call(self):
        self.loop(response(call("first"), call("overflow"), call("also-overflow")), response(FINAL), max_calls=1)
        self.tool.run.assert_called_once_with(ARGUMENTS)
        self.assertEqual(1, len(self.trace))
        first, last = self.bodies()
        self.assertNotEqual("none", first.get("tool_choice"))
        self.assertEqual("none", last["tool_choice"])
        outputs = [(item["call_id"], json.loads(item["output"])) for item in last["input"]
                   if item.get("type") == "function_call_output"]
        self.assertEqual([("first", {"rows": [ARGUMENTS]}), ("overflow", BUDGET_ERROR),
                          ("also-overflow", BUDGET_ERROR)], outputs)

    def test_model_that_keeps_calling_fails_on_first_disabled_request(self):
        with self.assertRaisesRegex(ValueError, INVALID_PLAN):
            self.loop(*(response(call(str(i))) for i in range(6)), max_calls=2)
        first, second, third = self.bodies()
        self.assertNotEqual("none", second.get("tool_choice"))
        self.assertEqual([*first["input"], call("0")], second["input"][:-1])
        self.assertEqual([*second["input"], call("1")], third["input"][:-1])
        self.assertEqual("none", third["tool_choice"])
        self.assertEqual((2, 2, 3), (len(self.trace), self.tool.run.call_count, request_calls.get()))

    def test_existing_trace_counts_across_planning_requests(self):
        previous = {"tool": "previous", "arguments": {}, "rows": 0, "error": None, "ms": 3}
        self.trace.append(previous)
        self.loop(response(call("last")), response(FINAL), max_calls=2)
        self.loop(response(FINAL), max_calls=2)
        first, second, third = self.bodies()
        self.assertNotEqual("none", first.get("tool_choice"))
        self.assertEqual(("none", "none"), (second["tool_choice"], third["tool_choice"]))
        self.assertEqual(first["input"], third["input"])
        self.assertEqual(previous, self.trace[0])
        self.assertEqual(2, len(self.trace))
        self.tool.run.assert_called_once()

    def test_past_initial_deadline_accepts_only_a_final_answer(self):
        self.assertEqual(({"status": "ready"}, "luna-snap"), self.loop(response(FINAL), deadline=0))
        with self.assertRaisesRegex(ValueError, INVALID_PLAN):
            self.loop(response(call("too-late")), response(FINAL), deadline=0)
        self.assertEqual(["none", "none"], [body["tool_choice"] for body in self.bodies()])
        self.assertEqual([], self.trace)
        self.tool.run.assert_not_called()

    def test_deadline_is_checked_before_each_tool_in_a_response(self):
        with patch("oms_rag.chatgpt.monotonic", return_value=10) as clock:
            def run(arguments):
                clock.return_value = 20
                return {"rows": []}

            self.tool.run.side_effect = run
            self.loop(response(call("allowed"), call("late")), response(FINAL), deadline=20)
        self.tool.run.assert_called_once()
        last = self.bodies()[-1]
        self.assertEqual(BUDGET_ERROR, json.loads(last["input"][-1]["output"]))
        self.assertEqual("none", last["tool_choice"])
        self.assertEqual(1, len(self.trace))

    def test_unknown_tool_and_malformed_arguments_consume_budget(self):
        calls = [call("unknown", name="missing"), call("invalid-json", arguments="{"),
                 call("array", arguments="[]")]
        self.loop(response(*calls), response(FINAL), max_calls=len(calls))
        self.tool.run.assert_not_called()
        last = self.bodies()[-1]
        self.assertEqual("none", last["tool_choice"])
        errors = [json.loads(item["output"])["error"] for item in last["input"][-len(calls):]]
        self.assertEqual("Unknown tool.", errors[0])
        self.assertTrue(all(errors))
        self.assertEqual(errors, [entry["error"] for entry in self.trace])
        self.assertEqual([ARGUMENTS, "{", []], [entry["arguments"] for entry in self.trace])
        self.assertEqual([0, 0, 0], [entry["rows"] for entry in self.trace])

    def test_rejected_probe_and_operational_failure_both_count(self):
        self.tool.run.return_value = {"error": "Unknown field."}
        self.loop(response(call("rejected")), response(FINAL), max_calls=2)
        self.assertEqual({"error": "Unknown field."}, json.loads(self.bodies()[-1]["input"][-1]["output"]))
        self.tool.run.side_effect = RuntimeError("Read connection lost.")
        with self.assertRaisesRegex(RuntimeError, "Read connection lost"):
            self.loop(response(call("failed")), response(FINAL), max_calls=2)
        self.assertEqual(["Unknown field.", "Read connection lost."], [entry["error"] for entry in self.trace])
        self.assertEqual([0, 0], [entry["rows"] for entry in self.trace])
        self.assertEqual(3, request_calls.get())

    def test_plain_request_preserves_original_wire_body(self):
        self.client.post.return_value = response(FINAL)
        expected = dict(self.body, model="gpt-6-luna", reasoning={"effort": "medium"})
        self.assertEqual(({"status": "ready"}, "luna-snap"), request_plan(self.body))
        sent, = self.bodies()
        self.assertEqual(json.dumps(expected).encode(), json.dumps(sent).encode())
        self.assertEqual(1, request_calls.get())

    def test_invalid_responses_and_http_errors_keep_their_public_messages(self):
        http_error = self.client.HTTPStatusError()
        http_error.response = Mock(status_code=429)
        for reply, exception, message in (
            (response(FINAL, status="incomplete"), ValueError, INVALID_PLAN),
            (response({"type": "message", "content": []}), ValueError, INVALID_PLAN),
            (response({"type": "function_call", "name": self.tool.name, "arguments": "{}"}), ValueError, INVALID_PLAN),
            (response({"type": "message", "content": [{"type": "output_text", "text": "[]"}]}), ValueError, INVALID_PLAN),
            (ConnectionError(), RuntimeError, "ChatGPT API 连接失败或超时。"),
            (http_error, RuntimeError, "ChatGPT API 返回 HTTP 429。"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(exception, message):
                self.loop(reply)
        self.assertEqual(6, request_calls.get())
