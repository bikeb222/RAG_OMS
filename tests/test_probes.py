from datetime import date, time
from decimal import Decimal
import os
import sqlite3
import unittest
from unittest.mock import patch
from uuid import UUID

from oms_rag.catalog import load_catalog
from oms_rag.explore import SCHEMA, dataset_options
from oms_rag.probes import PROBE_ROWS, bounded, dataset_tool, enabled, table_tool
from oms_rag.relational import SCHEMA as RELATIONAL_SCHEMA
from oms_rag.sqlserver import MissingReadConnection
from tests.test_natural_database import output, plan as relational_plan


TODAY = date(2025, 1, 11)
CATALOG = load_catalog("demo")
DATASETS = dataset_options(CATALOG, False)
COUNT = [{"field": "*", "op": "count"}]
QUERY_ERROR = "SQL Server rejected this probe. Recheck the field types and grouping."


class DatasetProbeTests(unittest.TestCase):
    def run_probe(self, datasets=DATASETS, **changes):
        args = dict(dataset="current_orders", groups=["order_no"], metrics=[], filters=[], sort=[], limit=20)
        return dataset_tool("q", "demo", datasets, TODAY).run(args | changes)

    def test_warehouse_rank_reports_an_array_equality_filter_as_a_tool_error(self):
        preview = self.run_probe(dataset="warehouse_on_hand_rank", groups=["warehouse", "product"],
                                 metrics=[{"field": "on_hand", "op": "sum"}],
                                 sort=[{"by": "sum_on_hand", "direction": "desc"}],
                                 filters=[{"field": "warehouse", "op": "eq", "value": ["1", "2"]}])
        self.assertIn("error", preview)

    def test_rank_probe_caps_the_sql_page_across_warehouses_and_ties(self):
        plan = dict(dataset="warehouse_on_hand_rank", groups=["warehouse", "product"],
                    metrics=[{"field": "on_hand", "op": "sum"}], filters=[],
                    sort=[{"by": "sum_on_hand", "direction": "desc"}], limit=20)
        with patch("oms_rag.explore.run_read_query", return_value=([], False)) as read:
            dataset_tool("q", "sqlserver", DATASETS, TODAY).run(plan)
        self.assertEqual([20, 0, PROBE_ROWS], read.call_args.args[1])

    def test_switch_accepts_only_exact_values(self):
        with patch.dict(os.environ):
            os.environ.pop("OMS_RAG_PROBES", None)
            self.assertFalse(enabled())
            for value, expected in (("on", True), ("off", False)):
                os.environ["OMS_RAG_PROBES"] = value
                self.assertIs(enabled(), expected)
            for value in ("", " ON ", "On", "on ", "yes", "1"):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    os.environ["OMS_RAG_PROBES"] = value
                    enabled()

    def test_schema_offers_only_supplied_datasets_and_reviewed_parameters(self):
        tool = dataset_tool("q", "demo", {"current_orders": DATASETS["current_orders"]}, TODAY)
        self.assertEqual("probe_dataset", tool.name)
        schema = tool.parameters
        self.assertEqual("object", schema["type"])
        self.assertIs(False, schema["additionalProperties"])
        fields = schema["properties"]
        self.assertEqual({"dataset", "groups", "metrics", "filters", "sort", "limit"}, set(fields))
        self.assertEqual(set(fields), set(schema["required"]))
        self.assertEqual({"type": "string", "enum": ["current_orders"]}, fields["dataset"])
        for name in ("groups", "metrics", "filters", "sort", "limit"):
            self.assertEqual(SCHEMA["properties"][name], fields[name])

    def test_demo_returns_stored_statuses_and_counts_including_blanks(self):
        out = self.run_probe(groups=["status"], metrics=COUNT, sort=[{"by": "row_count", "direction": "desc"}])
        self.assertEqual(["status", "row_count"], out["columns"])
        self.assertIn({"status": "OPEN", "row_count": 1}, out["rows"])
        self.assertIsNone(out["rows"][0]["status"])
        self.assertGreater(out["rows"][0]["row_count"], 1)
        self.assertEqual(len(out["rows"]), out["row_count"])
        self.assertFalse(out["truncated"])

    def test_only_one_reviewed_page_executes_with_clamped_limit_and_business_date(self):
        result = dict(rows=[], truncated=False, tsql="private query", parameters=["private parameter"])
        for limit, expected in ((5000, 20), (8, 8), (0, 1), (-4, 1)):
            with self.subTest(limit=limit), patch("oms_rag.probes.execute_analysis", return_value=result) as run:
                out = self.run_probe(limit=limit)
                run.assert_called_once_with(dict(dataset="current_orders", groups=["order_no"], metrics=[],
                                                 filters=[], sort=[], limit=expected), "q", "demo", None,
                                            page_only=True, today=TODAY, page_size=PROBE_ROWS)
                self.assertEqual(dict(columns=[], rows=[], row_count=0, truncated=False), out)

    def test_unavailable_fields_datasets_and_invalid_parameters_stop_before_execution(self):
        limited = {"current_orders": ["reviewed", ["order_no"], []]}
        with patch("oms_rag.probes.execute_analysis") as run:
            for changes in (dict(groups=["status"]), dict(filters=[dict(field="status", op="eq", value="OPEN")]),
                            dict(metrics=[dict(field="order_amount", op="sum")]), dict(dataset="invoice_amounts"),
                            dict(limit=True), dict(limit=2.5), dict(limit="1"), dict(extra="outside schema")):
                with self.subTest(changes=changes):
                    self.assertIn("error", self.run_probe(datasets=limited, **changes))
            self.assertIn("error", self.run_probe(datasets={}))
            run.assert_not_called()

    def test_output_bounds_apply_before_conversion_and_keep_column_order(self):
        columns = [f"c{i}" for i in range(12)]
        wide = dict.fromkeys(columns, "字" * 121) | {"private": object()}
        with patch("oms_rag.probes.execute_analysis", return_value=dict(rows=[wide] * 20 + [{"c0": object()}] * 30,
                                                                       truncated=False)):
            out = self.run_probe()
        self.assertEqual(columns, out["columns"])
        self.assertEqual(20, PROBE_ROWS)
        self.assertEqual((20, 50, True), (len(out["rows"]), out["row_count"], out["truncated"]))
        for row in out["rows"]:
            self.assertEqual(columns, list(row))
            self.assertEqual("字" * 120 + "…", row["c0"])

    def test_json_scalars_are_preserved_and_sql_types_converted_before_truncation(self):
        uid = UUID(int=1)
        row = dict(null=None, truth=True, count=4, rate=2.5, exact="a" * 120, amount=Decimal("231.300"),
                   day=TODAY, clock=time(8, 34), uid=uid, binary=b"\xff" * 70)
        out = bounded([row], True)
        self.assertEqual([dict(row, amount="231.300", day="2025-01-11", clock="08:34:00", uid=str(uid),
                               binary="0x" + "ff" * 59 + "…")], out["rows"])
        self.assertIs(out["rows"][0]["truth"], True)
        self.assertTrue(out["truncated"])
        self.assertEqual(1, out["row_count"])

    def test_recoverable_validation_and_query_errors_are_bounded(self):
        for error in (ValueError("x" * 500), KeyError("field"), TypeError("limit"), ArithmeticError("bad number"),
                      sqlite3.OperationalError("unknown column")):
            with self.subTest(error=error), patch("oms_rag.probes.execute_analysis", side_effect=error):
                self.assertEqual({"error": str(error)[:220]}, self.run_probe())
        for state in ("42S22", "42S02", "42000", "22018", "22003", "07006"):
            error = RuntimeError(f"SQL Server 查询失败（SQLSTATE {state}）。")
            with self.subTest(state=state), patch("oms_rag.probes.execute_analysis", side_effect=error):
                self.assertEqual({"error": QUERY_ERROR}, self.run_probe())

    def test_operational_failures_propagate(self):
        for error in (RuntimeError("SQL Server 连接失败（SQLSTATE 08001）。"), RuntimeError("SQLSTATE HYT00"),
                      RuntimeError("SQLSTATE 420001"), RuntimeError("driver unavailable"), MissingReadConnection()):
            with self.subTest(error=error), patch("oms_rag.probes.execute_analysis", side_effect=error):
                with self.assertRaises(type(error)) as raised:
                    self.run_probe()
                self.assertIs(error, raised.exception)


class TableProbeTests(unittest.TestCase):
    def setUp(self):
        self.tool = table_tool("q", "demo", CATALOG, ["dbo.orders"])
        self.args = relational_plan("dbo.orders", [output("dbo.orders.STATUS", "status"),
                                                   output("dbo.orders.ORD_NUM", "orders", "count")])
        self.args.pop("status")
        self.args.pop("message")

    def test_schema_offers_only_relational_query_fields(self):
        self.assertEqual("probe_tables", self.tool.name)
        fields = self.tool.parameters["properties"]
        self.assertEqual(set(RELATIONAL_SCHEMA["properties"]) - {"status", "message", "document_identity"}, set(fields))
        self.assertFalse(self.tool.parameters["additionalProperties"])
        self.assertEqual(set(fields), set(self.tool.parameters["required"]))
        self.assertNotIn("document_identity", fields["stages"]["items"]["properties"])

    def test_counts_by_stored_order_status(self):
        preview = self.tool.run(self.args)
        self.assertEqual(["status", "orders"], preview["columns"])
        self.assertIn({"status": "OPEN", "orders": 1}, preview["rows"])
        self.assertIn({"status": "", "orders": 5}, preview["rows"])
        self.assertIn({"status": None, "orders": 1}, preview["rows"])
        self.assertEqual(len(preview["rows"]), preview["row_count"])
        self.assertFalse(preview["truncated"])

    def test_output_label_length_checked_before_querying(self):
        label = "列" * 120
        preview = self.tool.run(dict(self.args, outputs=[output("*", label, "count")]))
        self.assertEqual([label], preview["columns"])
        self.assertGreater(preview["rows"][0][label], 0)

        expected = {"error": "Probe output labels must be at most 120 characters."}
        with patch("oms_rag.probes.execute_relational", return_value=dict(rows=[], truncated=False)) as run:
            for length in (121, 5000):
                outputs = [output("*", "列" * length, "count")]
                stage = {k: v for k, v in dict(self.args, outputs=outputs).items() if k != "stages"}
                for args in (dict(self.args, outputs=outputs),
                             dict(self.args, stages=[stage], base="step1", outputs=[output("step1.*", "all")])):
                    with self.subTest(length=length, staged=bool(args["stages"])):
                        self.assertEqual(expected, self.tool.run(args))
            self.assertEqual(0, run.call_count)

    def test_clamps_only_final_limit_and_executes_with_selected_catalog(self):
        first = {k: v for k, v in self.args.items() if k != "stages"}
        second = dict(first, base="step1", outputs=[output("step1.*", "all")], limit=3)
        result = dict(rows=[], truncated=False, tsql="query", parameters=["parameter"])
        for limit, expected in ((5000, 20), (8, 8), (0, 1), (-4, 1)):
            with self.subTest(limit=limit), patch("oms_rag.probes.execute_relational", return_value=result) as run:
                args = dict(self.args, base="step2", outputs=[output("step2.*", "all")], stages=[first, second], limit=limit)
                self.assertEqual(dict(columns=[], rows=[], row_count=0, truncated=False), self.tool.run(args))
                run.assert_called_once_with(dict(args, status="ready", message="probe", limit=expected),
                                            {"dbo.orders": CATALOG["dbo.orders"]}, "demo", None)
                self.assertEqual([101, 3], [s["limit"] for s in run.call_args.args[0]["stages"]])
                self.assertEqual(limit, args["limit"])

    def test_outside_tables_and_columns_rejected_before_querying(self):
        customer = dict(base="dbo.customer", outputs=[output("dbo.customer.CUS_ID", "customer")])
        join = dict(table="dbo.customer", kind="inner", keys=[dict(left="dbo.orders.CUS_ID", right="dbo.customer.CUS_ID")])
        stage = {k: v for k, v in (self.args | customer).items() if k != "stages"}
        with patch("oms_rag.relational.demo_connection") as connect:
            for changes in (customer, dict(joins=[join]), dict(outputs=[output("dbo.customer.CUS_ID", "customer")]),
                            dict(outputs=[output("dbo.orders.NO_SUCH_COLUMN", "unknown")]), dict(stages=[stage])):
                with self.subTest(changes=changes):
                    self.assertIn("error", self.tool.run(self.args | changes))
            connect.assert_not_called()

    def test_unknown_top_level_arguments_rejected_before_execution(self):
        with patch("oms_rag.probes.execute_relational") as run:
            for field in ("status", "message", "product_source", "sql"):
                with self.subTest(field=field):
                    self.assertIn("error", self.tool.run(self.args | {field: "extra"}))
            run.assert_not_called()

    def test_operational_error_propagates(self):
        error = RuntimeError("SQL Server 连接失败（SQLSTATE 08001）。")
        with patch("oms_rag.probes.execute_relational", side_effect=error), self.assertRaises(RuntimeError) as raised:
            self.tool.run(self.args)
        self.assertIs(error, raised.exception)
