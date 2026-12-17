from decimal import Decimal
import os
import sys
import unittest
from unittest.mock import Mock, call, patch

from oms_rag.__main__ import json_scalar
from oms_rag.answer import answer
from oms_rag.knowledge import Document
from oms_rag.planner import Plan
from oms_rag.queries import ROW_LIMIT, compile_query
from oms_rag.sqlserver import (CHECK_SCOPED_USER, LOCK_OMS_READER, READ_ONLY_CHECK, OperationalReadError,
                               ReadQueryTimeout, require_readonly_website, run_read_query, run_sqlserver)


class DriverError(Exception):
    pass


class SqlServerTests(unittest.TestCase):
    def setUp(self):
        self.plan = Plan("po.open_lines", "00001234")
        self.driver = Mock()
        self.driver.Error = DriverError
        self.connection = self.driver.connect.return_value
        self.cursor = self.connection.cursor.return_value
        self.cursor.description = [("quantity",)]
        self.cursor.fetchmany.return_value = [(Decimal("123456789012345.123456"),)]
        self.enterContext(patch.dict(sys.modules, {"pyodbc": self.driver}))
        self.enterContext(patch.dict(os.environ, {"OMS_RAG_READ_DSN": "DSN=synthetic-readonly",
                                                  "OMS_RAG_SCOPED_DSN": ""}))

    def test_only_compiled_query_and_bound_values_reach_driver(self):
        rows, truncated = run_sqlserver(self.plan)
        self.driver.connect.assert_called_once_with("DSN=synthetic-readonly", readonly=True, autocommit=True, timeout=5)
        self.assertEqual(15, self.connection.timeout)
        sql, params = compile_query(self.plan)
        self.assertEqual([call(READ_ONLY_CHECK), call("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"), call("SET LOCK_TIMEOUT 3000"),
                          call(sql, params)], self.cursor.execute.call_args_list)
        self.cursor.fetchmany.assert_called_once_with(ROW_LIMIT + 1)
        self.assertFalse(truncated)
        self.assertEqual("123456789012345.123456", json_scalar(rows[0]["quantity"]))
        self.cursor.close.assert_called_once()
        self.connection.close.assert_called_once()

    def test_reference_guards_dedicated_dsn_in_the_same_batch_and_reads_up_to_200(self):
        sql = "SELECT n AS result FROM digits"
        self.cursor.fetchmany.return_value = [(i,) for i in range(201)]
        rows, truncated = run_read_query(sql, [], row_limit=200, require_oms_reader=True)
        self.assertEqual((200, True), (len(rows), truncated))
        self.cursor.fetchmany.assert_called_once_with(201)
        self.assertEqual(call(CHECK_SCOPED_USER), self.cursor.execute.call_args_list[0])
        self.assertEqual(call(CHECK_SCOPED_USER + "\n" + sql, []), self.cursor.execute.call_args_list[-1])
        with self.assertRaises(ValueError):
            run_read_query(sql, [], row_limit=201)

    def test_linked_identity_must_have_only_read_grants(self):
        self.cursor.fetchall.return_value = [("GRANT SELECT ON shop.* TO reader",)]
        require_readonly_website(self.cursor)
        self.cursor.fetchall.return_value += [("GRANT INSERT ON shop.* TO reader",)]
        with self.assertRaisesRegex(ValueError, "只读映射"):
            require_readonly_website(self.cursor)

    def test_odbc_notice_before_read_result(self):
        self.cursor.description = None
        def move_to_rows():
            self.cursor.description = [("quantity",)]
            return True
        self.cursor.nextset.side_effect = move_to_rows
        self.assertEqual(1, len(run_sqlserver(self.plan)[0]))
        self.cursor.nextset.assert_called_once()

    def test_permission_check_failure_blocks_business_sql(self):
        self.cursor.execute.side_effect = DriverError("42000")
        with self.assertRaisesRegex(RuntimeError, "验证只读身份"):
            run_sqlserver(self.plan)
        self.cursor.execute.assert_called_once_with(READ_ONLY_CHECK)
        self.cursor.fetchmany.assert_not_called()

    def test_dataset_probe_distinguishes_driver_access_and_query_errors_with_the_same_state(self):
        from datetime import date
        from oms_rag.probes import dataset_tool

        tool = dataset_tool("q", "sqlserver", {"current_orders": ["", ["order_no"], []]}, date(2025, 1, 11))
        args = dict(dataset="current_orders", groups=["order_no"], metrics=[], filters=[], sort=[], limit=1)
        for successful_steps, native_code in ((0, 102), (1, 102), (3, 229), (3, 230), (3, 51002)):
            with self.subTest(successful_steps=successful_steps, native_code=native_code):
                detail = f"[42000] [SQL Server]private detail ({native_code}) (SQLExecDirectW)"
                self.cursor.execute.side_effect = [None] * successful_steps + [DriverError("42000", detail)]
                with self.assertRaisesRegex(RuntimeError, "SQLSTATE 42000") as caught:
                    tool.run(args)
                self.assertNotIn("private", str(caught.exception))

        self.cursor.execute.side_effect = [None, None, None, DriverError("42000", "private syntax (102) (SQLExecDirectW)")]
        self.assertEqual({"error": "SQL Server rejected this probe. Recheck the field types and grouping."},
                         tool.run(args))

    def test_physical_planner_propagates_permission_denial_without_retrying(self):
        from oms_rag.catalog import load_catalog
        from oms_rag.explore import database_answer
        from tests.test_natural_database import output, plan

        names = ["dbo.orders"]
        physical = plan(names[0], [output("dbo.orders.ORD_NUM", "order_no")])
        catalog = load_catalog("demo", names)

        def deny_business_query(sql, *params):
            if params:
                raise DriverError("42000", "private detail (229) (SQLExecDirectW); [42000] Could not prepare (8180)")

        self.cursor.execute.side_effect = deny_business_query
        with patch("oms_rag.explore.model_plan", return_value=(physical, "test")) as planner:
            with self.assertRaisesRegex(RuntimeError, "SQLSTATE 42000"):
                database_answer("q", "sqlserver", None, catalog, names, {})
            planner.assert_called_once()

    def test_scoped_session_drops_bootstrap_rights_before_business_query(self):
        with patch.dict(os.environ, {"OMS_RAG_READ_DSN": "", "OMS_RAG_SCOPED_DSN": "DSN=scoped"}):
            run_sqlserver(self.plan)
        sql, params = compile_query(self.plan)
        calls = self.cursor.execute.call_args_list
        self.assertEqual([call(LOCK_OMS_READER), call(CHECK_SCOPED_USER), call(READ_ONLY_CHECK)], calls[:3])
        self.assertEqual(call(CHECK_SCOPED_USER + "\n" + sql, params), calls[-1])

    def test_failed_scope_switch_never_uses_bootstrap_identity(self):
        with patch.dict(os.environ, {"OMS_RAG_READ_DSN": "", "OMS_RAG_SCOPED_DSN": "DSN=scoped"}):
            self.cursor.execute.side_effect = DriverError("42000")
            with self.assertRaisesRegex(RuntimeError, "验证只读身份"):
                run_sqlserver(self.plan)
        self.cursor.execute.assert_called_once_with(LOCK_OMS_READER)
        self.connection.close.assert_called_once()

    def test_conflicting_connections_fail_before_opening(self):
        with patch.dict(os.environ, {"OMS_RAG_SCOPED_DSN": "DSN=scoped"}), self.assertRaises(ValueError):
            run_sqlserver(self.plan)
        self.driver.connect.assert_not_called()

    def test_failure_closes_resources_and_omits_driver_detail(self):
        self.cursor.fetchmany.side_effect = DriverError("HYT00", "private host and login details")
        with self.assertRaisesRegex(ReadQueryTimeout, "HYT00") as caught:
            run_sqlserver(self.plan)
        self.assertNotIn("private", str(caught.exception))
        self.cursor.close.assert_called_once()
        self.connection.close.assert_called_once()

    def test_connection_timeout_remains_an_operational_failure(self):
        self.driver.connect.side_effect = DriverError("HYT00", "private connection detail")
        with self.assertRaisesRegex(OperationalReadError, "HYT00"):
            run_sqlserver(self.plan)
        self.cursor.execute.assert_not_called()

    def test_sku_and_warehouse_are_bound_as_separate_odbc_parameters(self):
        plan = Plan("inventory.warehouse", "000012", "09")
        run_sqlserver(plan)
        sql, _ = compile_query(plan)
        self.assertEqual(call(sql, ("000012", "09")), self.cursor.execute.call_args)

    def test_missing_configuration_does_not_use_other_app_credentials(self):
        with patch.dict(os.environ, {"OMS_RAG_READ_DSN": "", "ORDER_READ_DB_CONNECTION": "other app"}):
            with self.assertRaisesRegex(ValueError, "OMS_RAG_READ_DSN"):
                run_sqlserver(self.plan)
        self.driver.connect.assert_not_called()

    def test_only_explicit_supported_question_opens_sql_server(self):
        index = Mock()
        index.execute.return_value.fetchone.return_value = ['{"source_sha256":"test","topics_sha256":"test"}']
        card = Document("inventory.all", "product_explorer", "topic", "全仓", "合计可用量", ["source#/rule"])
        with patch("oms_rag.answer.search", return_value=[card]):
            query = "货号 DEMO-01 的全仓可用库存"
            self.assertEqual("ready", answer(index, query)["status"])
            self.assertEqual("answered", answer(index, query, "demo")["status"])
            self.assertEqual("clarify", answer(index, "货号 DEMO-01 的可用库存", "sqlserver")["status"])
            self.driver.connect.assert_not_called()
            self.assertEqual("answered", answer(index, query, "sqlserver")["status"])
            self.driver.connect.assert_called_once()
