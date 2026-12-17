"""Wording coverage, registration completeness and model-free fixed-route audits."""
from contextlib import redirect_stdout
from datetime import date
from importlib import import_module, util
from io import StringIO
import json
from pathlib import Path
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
TODAY = date(2026, 11, 28)
FLAG_NAMES = {"stored", "exact_names", "blank_status", "zero_empty",
              "preserve_currency"}


class RouteGeneralizationTests(unittest.TestCase):
    maxDiff = None

    def registry(self):
        self.assertIsNotNone(util.find_spec("oms_rag.rule_registry"), "The wording registry is missing.")
        return import_module("oms_rag.rule_registry")

    def audit_tool(self):
        self.assertIsNotNone(util.find_spec("tools.route_audit"), "The route audit is missing.")
        return import_module("tools.route_audit")

    def test_every_rule_fires_on_most_paraphrases_of_its_own_questions(self):
        from tools.pool import DEFAULT_TUNE, load

        registry = self.registry()
        tune = {c["id"]: c for c in load(DEFAULT_TUNE)}
        paraphrases = load(ROOT / "eval/pool/route_paraphrases.jsonl")
        failing = {}
        for name, rule in registry.RULES.items():
            originals = {i for i, c in tune.items() if rule(c["question"], TODAY)}
            mine = [p for p in paraphrases if p["of"] in originals]
            if not originals:
                continue
            hit = sum(rule(p["question"], TODAY) for p in mine)
            if len(mine) < 3 * len(originals) or hit * 3 < len(mine) * 2:
                failing[name] = f"{hit}/{len(mine)}"
        self.assertEqual({}, failing)

    def test_every_wording_rule_is_registered(self):
        self.assertEqual([], self.registry().unregistered_regex_functions())

    def test_registered_rules_evaluate_public_questions_without_errors(self):
        from tools.pool import DEFAULT_TUNE, load
        registry = self.registry()
        cases = [*load(DEFAULT_TUNE), *load(ROOT / "eval/pool/route_paraphrases.jsonl")]
        for name, rule in registry.RULES.items():
            for case in cases:
                with self.subTest(rule=name, source=case.get("id", case.get("of"))):
                    self.assertIs(type(rule(case["question"], TODAY)), bool)

    def test_regex_scan_includes_compiled_search_and_rejects_new_private_callers(self):
        registry = self.registry()
        source = "import re\nP = re.compile('x')\ndef overlooked(q):\n    return P.search(q)\n"
        self.assertEqual(["business_scope.overlooked"], registry.unregistered_regex_functions(
            {"business_scope": source}))
        source = "import re\ndef receipt_request(q):\n    return re.search('receipt', q)\ndef transaction_count(q,today):\n    return receipt_request(q)\n"
        source += "\ndef new_route(q):\n    return receipt_request(q)\n"
        self.assertIn("transaction_reports.receipt_request", registry.unregistered_regex_functions(
            {"transaction_reports": source}))

    def test_private_builder_exemption_rejects_module_and_method_callers(self):
        registry = self.registry()
        source = "import re\ndef receipt_request(q):\n    return re.search('receipt', q)\ndef transaction_count(q,today):\n    return receipt_request(q)\n"
        for extra in ("\nreceipt_request('new wording')\n",
                      "\nclass NewRoute:\n    def answer(self, q):\n        return receipt_request(q)\n"):
            with self.subTest(extra=extra):
                self.assertIn("transaction_reports.receipt_request", registry.unregistered_regex_functions(
                    {"transaction_reports": source + extra}))
        external = "from oms_rag.transaction_reports import receipt_request as build\ndef route(q):\n    return build(q)\n"
        self.assertIn("transaction_reports.receipt_request", registry.unregistered_regex_functions(
            {"transaction_reports": source, "other": external}))
        for external in (
            "def route(q):\n    from oms_rag.transaction_reports import receipt_request as build\n    return build(q)\n",
            "import oms_rag.transaction_reports\nNEW = oms_rag.transaction_reports.receipt_request\n",
        ):
            with self.subTest(external=external):
                self.assertIn("transaction_reports.receipt_request", registry.unregistered_regex_functions(
                    {"transaction_reports": source, "other": external}))

    def test_question_postprocessing_does_not_have_a_blanket_regex_exemption(self):
        registry = self.registry()
        for fn in ("prepare_business_fields", "preserve_document_grain", "validate_scope", "round_each_payment"):
            source = f"import re\ndef {fn}(q, plan):\n    return re.search('new trigger', q)\n"
            self.assertIn(f"business_scope.{fn}", registry.unregistered_regex_functions({"business_scope": source}))

    def test_registered_parent_cannot_return_or_pass_an_exempt_builder(self):
        registry = self.registry()
        base = "import re\ndef receipt_request(q):\n    return re.search('gap', q)\n"
        direct = base + "def transaction_count(q, today):\n    return receipt_request(q)\n"
        self.assertEqual([], registry.unregistered_regex_functions({"transaction_reports": direct}))
        external = ("from oms_rag.transaction_reports import transaction_count\n"
                    "def new_route(q):\n    return transaction_count('get-builder', None)(q)\n")
        for body in (
            "return receipt_request",
            "builder = receipt_request\n    return builder(q)",
            "return wrapper(receipt_request)(q)",
            "return {'builder': receipt_request}",
            "return lambda other: receipt_request(other)",
        ):
            source = base + f"def transaction_count(q, today):\n    {body}\n"
            with self.subTest(body=body):
                self.assertIn("transaction_reports.receipt_request", registry.unregistered_regex_functions(
                    {"transaction_reports": source, "other": external}))

    def test_star_import_cannot_hide_an_extra_public_helper_caller(self):
        registry = self.registry()
        source = ("import re\ndef receipt_request(q):\n    return re.search('sku', q)\n"
                  "def transaction_count(q, today):\n    return receipt_request(q)\n")
        external = ("from oms_rag.transaction_reports import *\n"
                    "def new_route(q):\n    return receipt_request(q)\n")
        self.assertIn("transaction_reports.receipt_request", registry.unregistered_regex_functions(
            {"transaction_reports": source, "other": external}))

    def test_extracted_predicates_keep_their_negative_and_context_conditions(self):
        registry = self.registry()
        pairs = {
            "deletion_intent": ("deletable item codes", "item codes"),
            "unqualified_slow_intent": ("slow sellers", "slow sellers with no sales for 90 days"),
            "preserve_payment_nulls": ("preserve null", "amount totals"),
            "sales_unit_grain": ("nonblank sales units", "stock units"),
            "document_regular_invoices": ("常规开票", "普通付款"),
            "positive_invoice_lines": ("positive regular-invoice lines", "positive receipt lines"),
            "same_vendor_match": ("same vendor", "vendor id"),
            "warehouse_ledger_population": ("available stock", "available stock from master"),
            "received_purchase_lines": ("partially received purchase lines", "partially received orders"),
            "cancelled_purchase_lines": ("purchase lines with some cancellations", "some cancellations"),
            "exclude_blank_order_skus": ("order lines drop empty codes", "order lines keep empty codes"),
            "nonblank_categories": ("category name", "category name include blank"),
            "supplier_id_only": ("supplier ID", "supplier ID and address"),
            "round_payment_zero": ("Round each payment to cents, null as zero", "Round each payment to cents"),
            "unrestricted_current_orders": ("current sales orders", "current sales orders with status eq OPEN"),
            "regular_invoice_type": ("regular invoices", "regular invoices with source type"),
            "valid_transaction_date": ("filled transaction date", "missing transaction date"),
            "preserve_currency_spelling": ("retain original currency spelling", "uppercase currency"),
            "available_quantity_wording": ("available quantities", "ordered quantities"),
            "blank_invoice_currency_as_usd": ("regular invoices with blank currency as USD", "regular invoices with blank currency, do not default to USD"),
            "keep_order_line_grain": ("order lines entered", "order lines entered with matching headers"),
            "round_each_payment": ("Round each payment to cents", "Do not round each payment to cents"),
        }
        for name, (positive, negative) in pairs.items():
            with self.subTest(rule=name):
                self.assertTrue(registry.RULES[name](positive, TODAY))
                self.assertFalse(registry.RULES[name](negative, TODAY))

    def test_question_flags_match_the_registered_boolean_flags(self):
        from oms_rag import business_scope as scope

        self.assertTrue(callable(getattr(scope, "question_flags", None)), "question_flags is missing.")
        flags = scope.question_flags("W2 按货号合并，在途有多少种；空币种；最近一次调整，没有则返回零")
        self.assertEqual(FLAG_NAMES, set(flags))
        self.assertTrue(all(type(v) is bool for v in flags.values()))
        self.assertTrue(flags["preserve_currency"])
        self.assertTrue(flags["zero_empty"])
        self.assertFalse(scope.question_flags("空币种，要大写")["preserve_currency"])

    def test_removed_empty_key_repairs_do_not_remain_hidden_flags(self):
        from oms_rag import business_scope as scope
        self.assertNotIn("preserve_empty_key", scope.question_flags("对应当前订单头，保留空客户"))
        self.assertFalse(hasattr(scope, "line_header_match_wording"))
        self.assertFalse(hasattr(scope, "anonymous_invoice_match"))
        self.assertTrue(scope.native_invoice_wording("常规销售发票"))
        self.assertFalse(scope.native_invoice_wording("常规销售发票核对，同客户去空"))
        self.assertFalse(scope.native_invoice_identity("常规销售发票", dict(base="dbo.orders", joins=[])))
        self.assertTrue(scope.native_invoice_identity("常规销售发票", dict(
            base="dbo.invoice", joins=[dict(table="dbo.ins_data")])))

    def test_all_independent_wording_helpers_normalize_at_their_own_boundary(self):
        registry = self.registry()
        from oms_rag import business_scope as scope
        from oms_rag.wording import rule_text

        questions = ["常归销售发票", "W2 库纯可用量", "Round each payment to cents; missng amounts as zero",
                     "当前销售定单有多少", "州码组和不一样，客户编号"]
        for name in registry.WORDING_FUNCTIONS:
            helper = getattr(scope, name)
            for question in questions:
                with self.subTest(helper=name, question=question):
                    self.assertEqual(bool(helper(rule_text(question))), bool(helper(question)))

    def test_registry_kinds_and_factories_distinguish_table_hints(self):
        registry = self.registry()
        self.assertEqual(set(registry.RULES), set(registry.RULE_KINDS))
        self.assertEqual(set(registry.RULES), set(registry.RULE_SOURCES))
        self.assertEqual({"fixed_plan", "table_hint", "flag"}, set(registry.RULE_KINDS.values()))
        self.assertEqual("table_hint", registry.RULE_KINDS["reporting_tables"])
        self.assertEqual({n for n, k in registry.RULE_KINDS.items() if k == "fixed_plan"},
                         set(registry.FIXED_FACTORIES))
        for rule in registry.RULES.values():
            self.assertIs(type(rule("No matching business request", TODAY)), bool)

    def test_audit_returns_each_rule_and_stable_public_ids_trace_to_the_original(self):
        audit = self.audit_tool()
        from oms_rag.rule_registry import RULES

        hits = audit.audit([dict(id="P00001", question="常规发票")], TODAY)
        self.assertEqual(set(RULES), set(hits))
        self.assertEqual(["P00001"], hits["regular_invoices"])
        public = [dict(of="P00001", question="常规发票"), dict(of="P00002", question="other")]
        rows = audit.public_cases(public)
        self.assertEqual({c["question"]: c["id"] for c in rows},
                         {c["question"]: c["id"] for c in audit.public_cases(list(reversed(public)))})
        self.assertTrue(rows[0]["id"].startswith("public:P00001:"))

    def test_execute_attempts_every_matching_fixed_rule_and_counts_factory_and_sql_errors(self):
        audit = self.audit_tool()
        factories = {"one": lambda q, d: {"base": "one"}, "two": lambda q, d: {"base": "two"},
                     "broken": lambda q, d: 1 / 0, "miss": lambda q, d: None}
        original = dict(id="P1", question="original", expect="answer", fields={"n": "number"},
                        ordered=False, sql_a="a", sql_b="b", params=[])
        case = dict(id="public:P1:test", of="P1", question="variant")
        result = dict(status="answered", rows=[dict(n=1)], truncated=False)
        with (patch.object(audit, "FIXED_FACTORIES", factories),
              patch.object(audit, "prepare_reader") as reader,
              patch.object(audit, "execute_plan", side_effect=[result, ValueError("compile rejected")]) as execute,
              patch.object(audit, "run_reference", return_value=[dict(n=1)]) as reference):
            report = audit.execute_fixed([case], {"P1": original}, TODAY)
        reader.assert_called_once_with()
        self.assertEqual(2, execute.call_count)
        self.assertEqual(1, reference.call_count)
        self.assertEqual((3, 1), (report["attempted"], report["matched"]))
        self.assertAlmostEqual(100 / 3, report["precision"])
        self.assertEqual({"match", "execution_error", "factory_error"},
                         {a["outcome"] for a in report["attempts"]})

    def test_execute_zero_attempts_are_not_perfect_precision(self):
        audit = self.audit_tool()
        with (patch.object(audit, "FIXED_FACTORIES", {"none": lambda q, d: None}),
              patch.object(audit, "prepare_reader"), patch.object(audit, "run_reference") as reference):
            report = audit.execute_fixed([dict(id="P1", question="none")], {}, TODAY)
        self.assertEqual("N/A", report["precision"])
        self.assertEqual(0, report["attempted"])
        reference.assert_not_called()

    def test_references_use_source_question_timeout_fallback_cache_and_real_grade(self):
        audit = self.audit_tool()
        from oms_rag.sqlserver import ReadQueryTimeout

        original = dict(id="P1", question="source", expect="answer", fields={"n": "number"},
                        ordered=True, sql_a="a", sql_b="b", params=["today"])
        cases = [dict(id=f"public:P1:{i}", of="P1", question="variant") for i in range(2)]
        result = dict(status="answered", rows=[dict(value=2), dict(value=1)], truncated=False)
        with (patch.object(audit, "FIXED_FACTORIES", {"fixed": lambda q, d: {"base": "x"}}),
              patch.object(audit, "prepare_reader"), patch.object(audit, "execute_plan", return_value=result),
              patch.object(audit, "run_reference", side_effect=[ReadQueryTimeout("slow"), [dict(n=1), dict(n=2)]]) as ref):
            report = audit.execute_fixed(cases, {"P1": original}, TODAY)
        self.assertEqual(2, ref.call_count)
        self.assertEqual(("b", ["today"], TODAY), ref.call_args.args)
        self.assertEqual(["wrong_order", "wrong_order"], [a["outcome"] for a in report["attempts"]])

    def test_a_failed_reference_is_cached_but_each_matching_plan_still_fails(self):
        audit = self.audit_tool()
        original = dict(id="P1", question="source", expect="answer", fields={"n": "number"},
                        ordered=False, sql_a="a", sql_b="b", params=[])
        cases = [dict(id=f"public:P1:{i}", of="P1", question="variant") for i in range(2)]
        with (patch.object(audit, "FIXED_FACTORIES", {"fixed": lambda q, d: {"base": "x"}}),
              patch.object(audit, "prepare_reader"), patch.object(audit, "execute_plan", return_value={}),
              patch.object(audit, "run_reference", side_effect=ValueError("reference failed")) as ref):
            report = audit.execute_fixed(cases, {"P1": original}, TODAY)
        self.assertEqual(1, ref.call_count)
        self.assertEqual(2, report["attempted"])
        self.assertEqual({"reference_error": 2}, report["failures"])

    def test_truncated_output_is_graded_using_complete_rows(self):
        audit = self.audit_tool()
        original = dict(id="P1", question="source", expect="answer", fields={"n": "number"},
                        ordered=False, sql_a="a", sql_b="b", params=[])
        result = dict(status="answered", rows=[dict(n=1)], truncated=True)
        with (patch.object(audit, "FIXED_FACTORIES", {"fixed": lambda q, d: {"base": "x"}}),
              patch.object(audit, "prepare_reader"), patch.object(audit, "execute_plan", return_value=result),
              patch.object(audit, "run_reference", return_value=[dict(n=1), dict(n=2)]),
              patch.object(audit, "_complete_rows", return_value=[dict(n=1), dict(n=2)]) as complete):
            report = audit.execute_fixed([dict(id="P1", question="source")], {"P1": original}, TODAY)
        complete.assert_called_once()
        self.assertEqual(1, report["matched"])

    def test_factories_use_their_actual_production_execution_path(self):
        audit = self.audit_tool()
        plan = dict(base="dbo.plog", stages=[], joins=[], message="test")
        with (patch.object(audit, "load_catalog", return_value={"dbo.plog": object()}) as catalog,
              patch.object(audit, "prepare_physical_plan") as prepare,
              patch.object(audit, "execute_relational", return_value={}),
              patch.object(audit, "planning_period", return_value=(TODAY, TODAY))):
            audit.execute_plan("transaction_count", plan, "question", TODAY)
            catalog.assert_called_with("sqlserver", ["dbo.plog"])
            prepare.assert_called_once()
            self.assertEqual([TODAY.isoformat(), TODAY.isoformat()], prepare.call_args.args[3])

    def test_metadata_visibility_is_checked_before_execution(self):
        from oms_rag.explore import analyze
        with patch("oms_rag.explore.model_plan") as model:
            result = analyze("Is dbo.private.column declared nullable?", "demo")
        self.assertEqual("unsupported", result["status"])
        model.assert_not_called()

    def test_sealed_cases_cannot_enter_fixed_plan_execution(self):
        audit = self.audit_tool()
        with patch.object(audit, "prepare_reader") as reader:
            with self.assertRaisesRegex(ValueError, "public"):
                audit.execute_fixed([dict(id="private", split="holdout", question="secret")], {}, TODAY)
        reader.assert_not_called()

    def test_sealed_audit_is_counts_only_even_when_a_rule_raises(self):
        audit = self.audit_tool()
        secret = dict(id="SECRET_ID", question="SECRET_QUESTION", sql_a="SECRET_SQL")
        with (patch.object(audit, "load", return_value=[secret]),
              patch.object(audit, "RULES", {"yes": lambda q, d: True, "error": lambda q, d: 1 / 0})):
            result = audit.sealed_counts(Path("private-pool"), TODAY)
        rendered = json.dumps(result)
        for marker in ("SECRET_ID", "SECRET_QUESTION", "SECRET_SQL", "ZeroDivisionError"):
            self.assertNotIn(marker, rendered)
        self.assertEqual(dict(cases=1, hits={"yes": 1, "error": 0}, errors={"yes": 0, "error": 1}), result)

    def test_tune_only_does_not_open_public_or_sealed_inputs(self):
        audit = self.audit_tool()
        with (patch.object(audit, "load", return_value=[dict(id="P1", question="none")]) as read,
              patch.object(audit, "sealed_counts") as sealed, redirect_stdout(StringIO()) as output):
            self.assertEqual(0, audit.main(["--tune-only"]))
        read.assert_called_once_with(audit.DEFAULT_TUNE)
        sealed.assert_not_called()
        self.assertEqual({"today", "kinds", "tune"}, set(json.loads(output.getvalue())))

    def test_cli_still_scores_a_factory_failure_instead_of_aborting_during_coverage(self):
        audit = self.audit_tool()
        tune = [dict(id="P1", question="public", expect="answer", fields={})]
        def broken(q, day):
            raise ValueError("factory rejected")
        with (patch.object(audit, "load", side_effect=[tune, []]),
              patch.object(audit, "RULES", {"broken": broken}),
              patch.object(audit, "FIXED_FACTORIES", {"broken": broken}),
              patch.object(audit, "prepare_reader", return_value={}),
              patch.object(audit, "sealed_paths", return_value={}), redirect_stdout(StringIO()) as output):
            try:
                result = audit.main(["--execute"])
            except ValueError as error:
                self.fail(f"The CLI aborted before recording its failed factory attempt: {error}")
            self.assertEqual(0, result)
        report = json.loads(output.getvalue())
        self.assertEqual(1, report["execution"]["attempted"])
        self.assertEqual({"factory_error": 1}, report["execution"]["failures"])
        self.assertEqual("P1", report["coverage_errors"]["tune"][0]["id"])


if __name__ == "__main__":
    unittest.main()
