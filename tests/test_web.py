from contextlib import ExitStack
from decimal import Decimal
from datetime import date
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from oms_rag.knowledge import build, TOPICS

STOCK = "货号 DEMO-01 在 W1 的可用库存是多少？"
PAYMENT = "银行 29 按支票日期 2025-01-10 至 2025-01-12 的付款金额"
DEPOSIT = "银行 29 按存款日期 2025-01-10 至 2025-01-12 的存款单金额"
SALES = "2025-01-10 至 2025-01-12 各币种订单销售额"


@unittest.skipUnless(all(importlib.util.find_spec(pkg) for pkg in ("fastapi", "httpx", "uvicorn")),
                     "install requirements-web-test.txt")
class WebTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from fastapi.testclient import TestClient
        from oms_rag.web import create_app
        stack = ExitStack()
        stack.enter_context(patch("oms_rag.web.web_default_model", return_value=("gpt-6-luna", "low")))
        cls.addClassCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        cls.log = root / "audit.jsonl"
        source, topics, index = root / "source.json", root / "topics.json", root / "index.db"
        source.write_text(json.dumps({"说明": {"字段行格式": ["Ordinal","Column","Type","Nullable"]},
                                      "tables": {}}), encoding="utf-8")
        cards = json.loads(TOPICS.read_text(encoding="utf-8"))
        topics.write_text(json.dumps([dict(c, pointers=[], columns={}) for c in cards]), encoding="utf-8")
        build(source, index, topics_path=topics)
        cls.review_log = root / "review.jsonl"
        cls.client = stack.enter_context(TestClient(create_app(index, "demo", cls.log, review_log=cls.review_log)))
        cls.sql = stack.enter_context(TestClient(create_app(index, "sqlserver", root / "sql.log", review_log=root / "sql-review.jsonl")))
        cls.off = stack.enter_context(TestClient(create_app(index, "demo", root / "off.log",
                                                           agent_mode="off", review_log=root / "off-review.jsonl")))
        cls.full = stack.enter_context(TestClient(create_app(index, "demo", root / "full.log",
                                                            agent_mode="full", review_log=root / "full-review.jsonl")))

    def ask(self, question, client=None):
        return (client or self.client).post("/api/ask", json={"question": question})

    def request_events(self, log, response):
        return [event for line in log.read_text(encoding="utf-8").splitlines()
                if (event := json.loads(line))["id"] == response.headers["X-Request-ID"]]

    def test_export_xlsx_from_answer(self):
        import io
        import openpyxl
        from oms_rag.export import MEDIA_TYPES
        with patch("oms_rag.sales.business_today", return_value=date(2025, 1, 11)):
            data = self.ask("昨天的销售订单，金额最大的订单是哪个？").json()
        self.assertRegex(data["export_id"], r"^[a-f0-9]{32}$")
        response = self.client.get(f"/api/export/{data['export_id']}", params={"format": "xlsx"})
        self.assertEqual(200, response.status_code)
        self.assertEqual(MEDIA_TYPES["xlsx"], response.headers["content-type"])
        self.assertIn("filename*=UTF-8''", response.headers["content-disposition"])
        ws = openpyxl.load_workbook(io.BytesIO(response.content))["Results"]
        self.assertEqual(len(data["rows"]), ws.max_row - 1)
        self.assertIn('"operation": "export"', self.log.read_text(encoding="utf-8"))

    def test_export_unknown_or_expired_id_is_410(self):
        self.assertEqual(410, self.client.get("/api/export/" + "0" * 32, params={"format": "xlsx"}).status_code)

    def test_export_rejects_bad_format_and_id(self):
        self.assertEqual(422, self.client.get("/api/export/" + "0" * 32, params={"format": "csv"}).status_code)
        self.assertEqual(422, self.client.get("/api/export/abc", params={"format": "xlsx"}).status_code)

    def test_export_pdf_too_large_is_413(self):
        with patch("oms_rag.sales.business_today", return_value=date(2025, 1, 11)):
            export_id = self.ask("昨天的销售订单，金额最大的订单是哪个？").json()["export_id"]
        with patch("oms_rag.export.PDF_ROW_LIMIT", 0):
            self.assertEqual(413, self.client.get(f"/api/export/{export_id}", params={"format": "pdf"}).status_code)

    def test_clarify_has_no_export_id(self):
        self.assertNotIn("export_id", self.ask("货号 DEMO-01 的可用库存是多少？").json())

    def test_unanswered_questions_are_logged(self):
        question = "把滞销的货都下架"
        self.assertEqual("unsupported", self.ask(question).json()["status"])
        event = json.loads(self.review_log.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual((question, "unsupported"), (event["question"], event["outcome"]))
        reply = self.client.post("/api/ask", json=dict(question="第二行呢", previous_question="商品清单",
                                                       previous_row={"position": 2, "ids": {}}))
        self.assertEqual("clarify", reply.json()["status"])
        event = json.loads(self.review_log.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(("第二行呢", "clarify"), (event["effective_question"], event["outcome"]))

    def test_followup_keeps_all_products_in_completed_list(self):
        products = ["ACT-FAST", "ACT-SLOW", "ACT-DEAD", "ACT-NEW", "ACT-OFFSET", "ACT-RECENT"]
        result = self.client.post("/api/ask", json=dict(question="它们现在各有多少箱可用库存？",
            previous_question="最好卖的 6 个货号", previous_products=products, product_issue="multiple")).json()
        self.assertEqual("analysis.product_activity", result["intent"])
        self.assertEqual(set(products), {r["product"] for r in result["rows"]})

    def test_assets_offer_downloads(self):
        script = self.client.get("/results.js").text
        self.assertIn("下载 Excel", script); self.assertIn("Download PDF", script)
        self.assertIn("/api/export/", self.client.get("/app.js").text)

    def test_download_request_answers_and_flags_format(self):
        with patch("oms_rag.sales.business_today", return_value=date(2025, 1, 11)):
            data = self.ask("帮我导出昨天的销售订单，金额最大的订单是哪个？PDF").json()
        self.assertEqual("pdf", data["download"])
        self.assertIn("export_id", data)
        self.assertNotIn("导出", data["effective_question"])

    def test_download_survives_clarification(self):
        data = self.ask("帮我下载货号 DEMO-01 的可用库存").json()
        self.assertEqual(("clarify", "xlsx"), (data["status"], data["download"]))
        self.assertNotIn("export_id", data)

    def test_dated_order_list_does_not_depend_on_model(self):
        with patch("oms_rag.sales.business_today", return_value=date(2025, 1, 10)), \
                patch("oms_rag.explore.request_plan", side_effect=AssertionError("unexpected planning request")):
            for q in ("帮我下载今天的销售订单清单", "Download today's sales orders as Excel"):
                data = self.ask(q).json()
                self.assertEqual(("analysis.current_orders", "passed"), (data["intent"], data["verification"]["status"]))
                self.assertTrue(data["export_id"])
                self.assertTrue(all(r["order_day"] == "2025-01-10" for r in data["rows"]))

    def test_qualified_order_list_keeps_user_filters(self):
        with patch("oms_rag.explore.request_plan", return_value=({"status":"clarify","message":"Which customer?"}, "m")) as model:
            self.assertEqual("clarify", self.ask("帮我下载今天客户ABC的销售订单清单").json()["status"])
        self.assertTrue(model.called)

    def test_export_blocks_on_failed_completeness(self):
        from oms_rag.checks import Issue
        with patch("oms_rag.sales.business_today", return_value=date(2025, 1, 11)):
            export_id = self.ask("昨天的销售订单，金额最大的订单是哪个？").json()["export_id"]
        with patch("oms_rag.web.crosscheck", return_value=[Issue("row_count_mismatch", "block", "导出 1 个不同的 order_no，独立计数为 2")]):
            response = self.client.get(f"/api/export/{export_id}", params={"format": "xlsx"})
        self.assertEqual(409, response.status_code)

    def test_health_reports_agent_mode(self):
        self.assertEqual("checks", self.client.get("/health").json()["agent"])

    def test_health_reports_example_switch(self):
        for value in ("off", "on"):
            with self.subTest(value=value), patch.dict(os.environ, OMS_RAG_EXAMPLES=value):
                self.assertEqual(value, self.client.get("/health").json()["examples"])

    def test_health_reports_probes_and_model(self):
        with patch.dict(os.environ):
            os.environ.pop("OMS_RAG_PROBES", None)
            body = self.client.get("/health").json()
            self.assertEqual(("off", "gpt-6-luna/low"), (body["probes"], body["model"]))
            os.environ["OMS_RAG_PROBES"] = "on"
            self.assertEqual("on", self.client.get("/health").json()["probes"])

    def test_probes_are_audited_and_logged_for_review_on_a_pass(self):
        probed = dict(status="answered", intent="analysis.current_orders", message="m", definition="d",
                      query_plan=dict(dataset="current_orders", groups=["status"], metrics=[], filters=[], sort=[], limit=101),
                      sources=["dbo.orders"], rows=[{"status": "only-in-answer"}], truncated=False,
                      probes=[dict(tool="probe_dataset", rows=2)] * 3)
        with patch("oms_rag.web.answer", return_value=probed):
            response = self.ask("当前订单各状态有几张")
        self.assertEqual(200, response.status_code)
        self.assertNotIn("probes", response.json())
        self.assertNotIn("probes", response.json()["verification"])
        self.assertNotIn("probe_dataset", response.text)
        audit, = self.request_events(self.log, response)
        self.assertEqual(3, audit["probes"])
        self.assertNotIn("probe_dataset", json.dumps(audit))
        review, = self.request_events(self.review_log, response)
        self.assertEqual("passed", review["status"])
        self.assertEqual(probed["probes"], review["trace"][0]["probes"])
        self.assertNotIn("only-in-answer", json.dumps(review))

    def test_audit_includes_probes_from_discarded_replan(self):
        from oms_rag.checks import Issue
        plan = dict(status="ready", message="Orders", dataset="current_orders", groups=["status"],
                    metrics=[dict(field="*", op="count")], filters=[], sort=[], limit=101)
        attempts = iter((1, 2))

        def reply(body, tools, *, trace, deadline):
            trace.extend(dict(tool=tools[0].name, rows=i) for i in range(next(attempts)))
            return plan.copy(), "m"

        with (patch.dict(os.environ, {"OMS_RAG_PROBES": "on"}),
              patch("oms_rag.explore.request_with_tools", side_effect=reply),
              patch("oms_rag.agent.check_result", return_value=[Issue("mismatch", "block", "Recheck the plan")])):
            response = self.ask("当前订单各状态有几张")
        self.assertEqual(200, response.status_code)
        self.assertEqual("blocked", response.json()["verification"]["status"])
        self.assertNotIn("probe_dataset", response.text)
        audit, = self.request_events(self.log, response)
        self.assertEqual(3, audit["probes"])
        review, gap = self.request_events(self.review_log, response)
        self.assertEqual([1, 2], [len(step["probes"]) for step in review["trace"]])
        self.assertTrue(review["trace"][1]["no_progress"])
        self.assertEqual("clarify", gap["outcome"])

    def test_failed_probe_is_counted_on_503_and_the_next_request_starts_at_zero(self):
        args = dict(dataset="current_orders", groups=["status"], metrics=[], filters=[], sort=[], limit=1)
        call = dict(type="function_call", name="probe_dataset", call_id="first", arguments=json.dumps(args))
        with (patch.dict(os.environ, {"OMS_RAG_PROBES": "on"}),
              patch("oms_rag.chatgpt._post", return_value={"output": [call]}) as post,
              patch("oms_rag.probes.execute_analysis", side_effect=RuntimeError("private database detail")) as read):
            response = self.ask("当前订单各状态有几张")
            fixed = self.ask(STOCK)
        post.assert_called_once()
        read.assert_called_once()
        self.assertEqual(503, response.status_code)
        self.assertNotIn("private database detail", response.text)
        audit, = self.request_events(self.log, response)
        self.assertEqual(("query_failed", 1), (audit["error"], audit["probes"]))
        self.assertNotIn("private database detail", json.dumps(audit))
        self.assertEqual(200, fixed.status_code)
        fixed_audit, = self.request_events(self.log, fixed)
        self.assertEqual(0, fixed_audit["probes"])

    def test_answer_has_verification(self):
        with patch("oms_rag.sales.business_today", return_value=date(2025, 1, 11)):
            data = self.ask("昨天的销售订单，金额最大的订单是哪个？").json()
        self.assertEqual("passed", data["verification"]["status"])
        self.assertNotIn("trace", data["verification"])
        self.assertIn('"verification"', self.log.read_text(encoding="utf-8"))

    def test_blocked_answer_is_logged_for_review(self):
        wrong = dict(status="answered", intent="analysis.current_orders", rows=[{"n": 1}], truncated=False, message="m",
                     definition="d", query_plan=dict(dataset="current_orders", groups=["order_no"], metrics=[], sort=[], limit=101,
                     filters=[dict(field="order_day", op="eq", value="2025-01-11")]))
        with patch("oms_rag.web.answer", return_value=wrong), patch("oms_rag.sales.business_today", return_value=date(2025, 1, 11)):
            data = self.ask("昨天的销售订单清单").json()
        self.assertEqual(("clarify", "blocked"), (data["status"], data["verification"]["status"]))
        line, gap = map(json.loads, self.review_log.read_text(encoding="utf-8").splitlines()[-2:])
        self.assertEqual((line["id"], "clarify"), (gap["id"], gap["outcome"]))
        self.assertEqual(("昨天的销售订单清单", 2), (line["question"], line["rounds"]))   # 同一计划重试一次后停止

    def test_off_answer_has_no_verification(self):
        self.assertNotIn("verification", self.ask(STOCK, self.off).json())

    def test_probes_without_verification_stay_in_the_private_logs(self):
        events = [dict(tool="probe_tables", rows=1)]
        answer = dict(status="answered", intent="inventory.warehouse", message="ok", rows=[], probes=events)
        with patch("oms_rag.web.answer", return_value=answer):
            response = self.ask(STOCK, self.off)
        self.assertEqual(200, response.status_code)
        self.assertNotIn("verification", response.json())
        self.assertNotIn("probes", response.json())
        audit, = self.request_events(self.log.parent / "off.log", response)
        self.assertEqual(1, audit["probes"])
        review, = self.request_events(self.log.parent / "off-review.jsonl", response)
        self.assertEqual(("off", "skipped", events), (review["mode"], review["status"], review["trace"][0]["probes"]))

    def test_export_ttl_and_query_error(self):
        with patch("oms_rag.web.monotonic", return_value=100):
            token = self.ask(STOCK).json()["export_id"]
        url = f"/api/export/{token}"
        with patch("oms_rag.web.monotonic", return_value=999), \
                patch("oms_rag.web.build_export", side_effect=RuntimeError("private configuration")):
            response = self.client.get(url, params={"format": "xlsx"})
            self.assertEqual(503, response.status_code)
            self.assertNotIn("private configuration", response.text)
        with patch("oms_rag.web.monotonic", return_value=1000):
            self.assertEqual(410, self.client.get(url, params={"format": "pdf"}).status_code)

    def test_export_cache_keeps_latest_128_tokens(self):
        with patch("oms_rag.web.answer", return_value=dict(status="answered", intent="inventory.warehouse",
                                                          message="ok", rows=[{"n": 1}])):
            tokens = [self.ask(STOCK).json()["export_id"] for _ in range(129)]
        self.assertEqual(410, self.client.get("/api/export/" + tokens[0], params={"format":"xlsx"}).status_code)
        self.assertEqual(200, self.client.get("/api/export/" + tokens[1], params={"format":"xlsx"}).status_code)

    def test_review_timeout_still_serves_answer_and_file(self):
        with patch("oms_rag.critic.request_plan", side_effect=RuntimeError("model timeout")):
            response = self.ask(STOCK, self.full)
        self.assertEqual(200, response.status_code)
        data = response.json()
        self.assertEqual(("answered", "unreviewed"), (data["status"], data["verification"]["status"]))
        self.assertEqual(12, data["rows"][0]["available_qty"])
        self.assertEqual(200, self.full.get("/api/export/" + data["export_id"], params={"format":"xlsx"}).status_code)


    def test_anonymous_page(self):
        self.assertEqual(200, self.client.get("/").status_code)

    def test_model_selection_is_request_scoped(self):
        from oms_rag.chatgpt import request_model
        seen = []

        def observe(*args, **kwargs):
            seen.append(request_model.get())
            return {"status": "clarify", "message": "请补充条件"}

        with patch("oms_rag.web.answer", side_effect=observe), patch(
                "oms_rag.web.web_default_model", return_value=("gpt-6.2-sol", "medium")):
            for model in ("gpt-6-astra", "gpt-6.1-sol", "gpt-6.2-astra", "gpt-6.2-sol"):
                response = self.client.post("/api/ask", json={"question": STOCK, "model_profile": model})
                self.assertEqual(200, response.status_code)
            self.assertEqual(422, self.client.post("/api/ask", json={"question": STOCK, "model_profile": "other"}).status_code)
            self.assertEqual(200, self.ask(STOCK).status_code)
        self.assertEqual(seen, [("gpt-6-astra", "low"), ("gpt-6.1-sol", "high"), ("gpt-6.2-astra", "high"),
                                ("gpt-6.2-sol", "medium"), ("gpt-6.2-sol", "medium")])

    def test_body_cannot_set_permissions_or_database(self):
        for field in ("role", "target", "intent", "parameters", "sql"):
            response = self.client.post("/api/ask",
                                        json={"question": PAYMENT, field: "finance"})
            self.assertEqual(422, response.status_code)

    def test_allowed_result_and_audit(self):
        response = self.ask(STOCK)
        data = response.json()
        self.assertEqual(200, response.status_code)
        self.assertEqual(12, data["rows"][0]["available_qty"])
        self.assertEqual(False, data["truncated"])
        for key in ("definition", "parameters", "sources", "unit"):
            self.assertTrue(data[key])
        self.assertNotIn("tsql", data)
        audit = self.log.read_text(encoding="utf-8")
        entry, = [row for line in audit.splitlines() if (row := json.loads(line))["id"] == response.headers["X-Request-ID"]]
        self.assertEqual(("inventory.warehouse", 1, None),
                         (entry["metric"], entry["rows"], entry["error"]))
        self.assertGreater(entry["ms"], 0)
        self.assertNotIn("DEMO-01", audit)

    def test_all_domains_without_credentials(self):
        self.assertEqual("0.98", self.ask(PAYMENT).json()["rows"][0]["payment_amount"])
        self.assertEqual("22.500006", self.ask(DEPOSIT).json()["rows"][0]["deposit_amount"])
        self.assertEqual("answered", self.ask(SALES).json()["status"])
        self.assertEqual(2, len(self.ask("采购单 00001234 的未到货明细").json()["rows"]))

    def test_english_sales_and_dated_followup_at_public_entry(self):
        with patch("oms_rag.sales.business_today", return_value=date(2025, 1, 11)):
            first = self.ask("What were our sales today?").json()
            follow = self.client.post("/api/ask", json={"question":"And yesterday?",
                "previous_question":"What were our sales today?"}).json()
        self.assertEqual("en", first["language"])
        self.assertIn("CAD 7.30", first["message"])
        self.assertIn("USD 33.35", follow["message"])
        self.assertEqual("What were our sales yesterday?", follow["effective_question"])
        self.assertTrue(follow["answered_at"])

    def test_availability_clarification_and_warehouse_reply_without_a_model(self):
        q = "货号 DEMO-01 的可用库存是多少？"
        with patch("oms_rag.explore.request_plan", side_effect=AssertionError("unexpected model call")):
            first = self.ask(q).json()
            self.assertEqual("clarify", first["status"])
            self.assertNotIn("rows", first)
            result = self.client.post("/api/ask", json=dict(previous_question=q, clarification=first["message"],
                                                           question="只看 W2。")).json()
            self.assertEqual(["DEMO-01", "2"], result["parameters"])
            self.assertEqual(-1, result["rows"][0]["available_qty"])

    def test_continuation_accepts_only_server_issued_cursor(self):
        self.assertEqual(410, self.client.post("/api/more",json={"cursor":"0"*32}).status_code)
        self.assertEqual(422, self.client.post("/api/more",json={"cursor":"0"*32,"sql":"SELECT 1"}).status_code)
        first = dict(status="answered", intent="database.query", rows=[{"n": i} for i in range(100)],
                     message="Records", definition="Records", truncated=True, query_plan={"base":"dbo.inv"},
                     sources=["dbo.inv"])
        with patch("oms_rag.web.answer", return_value=first):
            token = self.ask("Show the records").json()["next_cursor"]
        with (patch("oms_rag.catalog.load_catalog", return_value={}) as metadata,
              patch("oms_rag.relational.execute_relational", return_value=dict(first, rows=[{"n":100}], truncated=False)) as read):
            more = self.client.post("/api/more",json={"cursor":token}).json()
        metadata.assert_called_once_with("demo", ["dbo.inv"])
        self.assertEqual([{"n":100}], more["rows"])
        self.assertIsNone(more["next_cursor"])
        self.assertEqual(100, read.call_args.kwargs["offset"])

    def test_conversation_reference_and_clarification(self):
        earlier = [{"number": 1, "question": STOCK}]
        for new_question, clarification in (("再问第一个问题", None), ("W1", "请指定仓号。")):
            with self.subTest(new_question=new_question), patch(
                    "oms_rag.followup.model_plan", return_value=({"question": STOCK}, "test")) as rewrite:
                data = self.client.post("/api/ask", json={"question": new_question, "previous_question": PAYMENT,
                    "earlier_questions": earlier, "clarification": clarification}).json()
                self.assertEqual(STOCK, data["effective_question"])
                self.assertEqual(12, data["rows"][0]["available_qty"])
                context = rewrite.call_args.args[-1]
                self.assertEqual(earlier, context["earlier_questions"])
                self.assertEqual(clarification, context["clarification"])

    def test_product_reference_queries_the_returned_item(self):
        for previous, question, clarification in (
                ("哪件商品销售额最高？", "它的UPC号码是什么？", None),
                ("它的UPC号码是什么？", "它的UPC号码是什么？", "请提供商品货号。"),
                ("Which product sold best?", "What's its UPC?", None)):
            with self.subTest(question=question), patch("oms_rag.explore.model_plan", side_effect=AssertionError):
                result = self.client.post("/api/ask", json=dict(previous_question=previous,
                    previous_product="SCAN-M", clarification=clarification, question=question)).json()
                self.assertIn("SCAN-M", result["effective_question"])
                self.assertEqual([{"product": "SCAN-M", "barcode": "001234567890"}], result["rows"])
        result = self.client.post("/api/ask", json=dict(previous_question="哪件商品销售额最高？",
            previous_product="SCAN-M", question="货号 A-PACK 的UPC号码是什么？")).json()
        self.assertNotIn("effective_question", result)
        self.assertEqual("PACK-001", result["rows"][0]["barcode"])

    def test_luna_resolves_row_and_earlier_turn_references(self):
        from oms_rag.chatgpt import request_model
        earlier = [dict(number=1, question="哪件商品卖得最多？", ids={"product": "A-PACK"})]
        row = dict(position=2, ids={"order_no": "7102", "product": "DEMO-A"})
        for question, selected in (("第二张的客户是谁？", row), ("回到第一问，它的库存呢？", None)):
            def rewrite(name, schema, instructions, context):
                self.assertEqual(("gpt-6-luna", "low"), request_model.get())
                self.assertEqual(earlier, context["earlier_questions"])
                self.assertEqual(selected, context["selected_row"])
                return {"question": STOCK}, "gpt-6-luna"
            with self.subTest(question=question), patch("oms_rag.followup.model_plan", side_effect=rewrite):
                data = self.client.post("/api/ask", json=dict(question=question, previous_question="是哪些订单卖的？",
                    model_profile="gpt-6-luna", previous_row=selected, earlier_questions=earlier)).json()
                self.assertEqual(STOCK, data["effective_question"])
        missing = self.client.post("/api/ask", json=dict(question="第九张呢？", previous_question="哪些订单？",
            previous_row=dict(position=9, ids={}), model_profile="gpt-6-luna")).json()
        self.assertEqual("clarify", missing["status"])
        self.assertIn("9", missing["message"])

    def test_row_subject_survives_a_rewrite_that_only_mentions_the_customer(self):
        from oms_rag.followup import resolve_followup
        row = dict(position=2, subject="order_no", ids=dict(order_no="7102", customer="C08"))
        with patch("oms_rag.followup.model_plan", return_value=({"question": "客户 C08 是谁？"}, "gpt-6-luna")):
            resolved = resolve_followup("第二张的客户是谁？", "按订单列出开票数量", selected_row=row)
        self.assertIn("订单号", resolved)
        self.assertIn("7102", resolved)
        self.assertIn("客户", resolved)

    def test_product_reference_with_multiple_items_or_an_unmatched_barcode(self):
        for issue in ("multiple", "unmatched_barcode"):
            with self.subTest(issue=issue), patch("oms_rag.explore.request_plan", side_effect=AssertionError):
                context = dict(previous_question="上一份商品查询", product_issue=issue, model_profile="gpt-6-luna")
                data = self.client.post("/api/ask", json=dict(context, question="它在 W1 的可用库存是多少？")).json()
                self.assertEqual("clarify", data["status"])
                new = self.client.post("/api/ask", json=dict(context,
                    question="换个问题，采购单 00001234 的未到货明细")).json()
                self.assertEqual(["00001234"], new["parameters"])

    def test_invoiced_product_breakdown_keeps_original_scope(self):
        filters = [dict(field="invoice_day", op="eq", value="2025-01-11"), dict(field="unit", op="eq", value="PC")]
        context = dict(previous_question="今天卖得最多的产品是哪个", previous_product="DEMO-A",
                       previous_sales_filters=filters)
        def ask(question, **changes):
            return self.client.post("/api/ask", json={**context, "question": question, **changes}).json()
        with patch("oms_rag.explore.request_plan", side_effect=AssertionError("unexpected model call")):
            for q in ("是哪些订单卖的", "它是哪些订单卖的？", "Which orders included it?"):
                result = ask(q)
                self.assertEqual([(7101, 5), (7102, 4)], [(r["order_no"], r["sum_invoiced_qty"]) for r in result["rows"]])
                self.assertIn("2025-01-11", result["effective_question"])
                self.assertIn("DEMO-A", result["effective_question"])
            retry = ask("是哪些订单卖的", previous_question="是哪些订单卖的", clarification="请提供商品货号")
            self.assertEqual(result["rows"], retry["rows"])
            for field, value in (("warehouse", "2"), ("invoice_day", "2025-01-12"), ("unit", "BOX")):
                scoped = [f for f in filters if f["field"] != field] + [dict(field=field, op="eq", value=value)]
                self.assertEqual([], ask("是哪些订单卖的", previous_sales_filters=scoped)["rows"])
            self.assertEqual(9, ask("哪些客户买了")["rows"][0]["sum_invoiced_qty"])
            self.assertEqual(99001, ask("哪些发票？")["rows"][0]["invoice_no"])
            other = ask("货号 A-PACK 的UPC号码是什么？")
            self.assertEqual("A-PACK", other["rows"][0]["product"])

    def test_unrecognized_wording_carries_result_into_general_planning(self):
        filters = [dict(field="invoice_day", op="eq", value="2025-01-11")]
        earlier = [dict(number=1, question="第一名是谁？", answer="货号 DEMO-A，共 9 PC。")]
        with patch("oms_rag.explore.request_plan", return_value=(
                {"status": "clarify", "message": "请指定条件"}, "test")) as model:
            self.client.post("/api/ask", json=dict(previous_question="今天卖得最多的产品是哪个",
                previous_answer="货号 DEMO-A。", earlier_questions=earlier,
                previous_sales_filters=filters, previous_product="DEMO-A", question="买家都有谁？"))
        context = json.loads(model.call_args.args[0]["input"])["previous_result"]
        self.assertEqual("货号 DEMO-A。", context["answer"])
        self.assertEqual(earlier, context["earlier_turns"])
        self.assertEqual("DEMO-A", context["product"])
        self.assertEqual(filters, context["invoiced_sales_filters"])

    def test_per_buyer_quantity_uses_the_returned_cohort_after_clarification(self):
        buyers = dict(field="customer", op="in", value=["ANALYSIS", "another customer"])
        scope = [dict(field="product", op="eq", value="DEMO-A"), dict(field="invoice_day", op="eq", value="2025-01-11"),
                 dict(field="unit", op="eq", value="PC"), buyers]
        payload = dict(question="他们分别买了多少", previous_product="DEMO-A", previous_sales_groups=["customer"],
                       previous_sales_filters=scope, previous_question="他们分别买了多少", clarification="请提供货号。")
        with patch("oms_rag.explore.request_plan", side_effect=AssertionError):
            result = self.client.post("/api/ask", json=payload).json()
            self.assertEqual(scope, result["query_plan"]["filters"])
            self.assertEqual(9, result["rows"][0]["sum_invoiced_qty"])
            buyers["value"] = ["not a buyer"]
            self.assertEqual([], self.client.post("/api/ask", json=payload).json()["rows"])
            payload["previous_sales_filters"] = scope[:-1]
            self.assertEqual("clarify", self.client.post("/api/ask", json=payload).json()["status"])

    def test_sql_precision_truncation_and_sanitized_failure(self):
        with patch("oms_rag.answer.run_sqlserver", return_value=([{"available_qty": Decimal("123456789012.123456")}], True)):
            data = self.ask(STOCK, self.sql).json()
            self.assertEqual("123456789012.123456", data["rows"][0]["available_qty"])
            self.assertTrue(data["truncated"])
        with patch("oms_rag.answer.run_sqlserver", side_effect=RuntimeError("sensitive DSN")):
            response = self.ask(STOCK, self.sql)
            self.assertEqual(503, response.status_code)
            self.assertNotIn("DSN", response.text)

    def test_unknown_question_has_no_retrieval_metadata(self):
        with patch("oms_rag.explore.request_plan", return_value=({"status": "clarify", "message": "请明确成本口径"}, "test")):
            response = self.ask("今天的利润是多少？")
        self.assertEqual("clarify", response.json()["status"])
        self.assertNotIn("rows", response.json())
        self.assertNotIn("retrieved", response.json())
