from datetime import date
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import random
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools import pool


GOOD = {
    "id": "P00001", "split": "tune", "domain": "order_header", "kind": "distinct_count",
    "time": "range", "lang": "zh", "style": "formal", "expect": "answer",
    "question": "区间内有多少个非空客户编号？", "definition": "按当前订单的非空客户编号去重。",
    "fields": {"customers": "number"}, "ordered": False,
    "sql_a": "SELECT COUNT_BIG(DISTINCT NULLIF(RTRIM(o.CUS_ID), '')) AS customers "
             "FROM dbo.orders AS o WHERE o.ORD_DT BETWEEN ? AND ?",
    "sql_b": "WITH clients AS (SELECT DISTINCT NULLIF(RTRIM(CUS_ID), '') AS cid FROM dbo.orders "
             "WHERE ORD_DT BETWEEN ? AND ?) SELECT COUNT(cid) AS customers FROM clients",
    "difference": "直接计数与先列出客户再计数。", "params": ["2026-11-01", "2026-11-30"],
    "source": "generated", "status": "verified", "verified_at": None, "result_sha256": None,
}


class PoolFormatTests(unittest.TestCase):
    def test_transient_windows_reader_lock_preserves_and_replaces_checkpoint(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "run.json"
            path.write_bytes(b"prior")
            real_replace = Path.replace
            attempts = []

            def replace(source, destination):
                attempts.append(source)
                self.assertEqual(b"prior", destination.read_bytes())
                if len(attempts) < 3:
                    error = PermissionError("sharing violation")
                    error.winerror = 32
                    raise error
                return real_replace(source, destination)

            with patch.object(Path, "replace", replace), patch.object(pool.time, "sleep") as pause:
                pool.atomic_write(path, b"next")
            self.assertEqual(2, pause.call_count)
            self.assertEqual(b"next", path.read_bytes())
            self.assertEqual([path], list(Path(folder).iterdir()))

    def errors(self, **changes):
        return pool.validate([dict(GOOD, **changes)], pool.TAXONOMY)

    def test_good_case_passes(self):
        self.assertEqual([], self.errors())

    def test_identical_sql_is_rejected(self):
        self.assertTrue(self.errors(sql_b=GOOD["sql_a"].lower()))
        self.assertTrue(self.errors(difference="  "))

    def test_write_statements_are_rejected(self):
        for sql in ("DELETE FROM dbo.orders", "SELECT 1 AS customers; DROP TABLE x",
                    "SELECT 1 AS customers INTO t", "SELECT 1 AS customers EXEC p"):
            with self.subTest(sql=sql):
                self.assertTrue(self.errors(sql_a=sql))

    def test_aliases_must_match_fields(self):
        self.assertTrue(self.errors(fields={"buyers": "number"}))
        self.assertTrue(self.errors(sql_a="SELECT 1 AS customers, 2 FROM dbo.orders"))
        self.assertTrue(self.errors(sql_a="SELECT 1 AS customers, 2 AS customers"))

    def test_only_outer_projection_aliases_count(self):
        sql = ("WITH c AS (SELECT CAST(1 AS int) AS inner_id) "
               "SELECT CAST((SELECT COUNT(*) FROM c) AS int) AS [customers] FROM c AS ignored")
        self.assertEqual([], self.errors(sql_a=sql, sql_b="SELECT 1 AS customers", params=[]))

    def test_clarify_case_has_no_sql(self):
        changes = dict(expect="clarify", kind="clarify_or_refuse", fields={}, sql_a="",
                       sql_b="", difference="", params=[])
        self.assertEqual([], self.errors(**changes))
        changes["sql_a"] = GOOD["sql_a"]
        self.assertTrue(self.errors(**changes))

    def test_coverage_counts_only_verified(self):
        report = pool.coverage([GOOD, dict(GOOD, id="P00002", status="draft")], pool.TAXONOMY)
        self.assertEqual(1, report["cells"]["order_header/distinct_count"])
        self.assertIn("order_header/distinct_count", report["missing"])

    def test_missing_invalid_duplicate_and_disallowed_kind(self):
        self.assertTrue(pool.validate([{"id": "broken"}, GOOD, GOOD], pool.TAXONOMY))
        for changes in ({"domain": []}, {"params": [{"value": True}]}, {"lang": None},
                        {"domain": "schema", "kind": "sum"}, {"ordered": 1},
                        {"params": ["yesterday"]}, {"source": "seeded:"}):
            with self.subTest(changes=changes):
                self.assertTrue(self.errors(**changes))


class SealedPoolTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=str(self.root / "private")))
        self.enterContext(patch.object(pool, "POOL_DIR", self.root / "public"))
        self.tune = self.root / "tune.jsonl"
        self.enterContext(patch.object(pool, "DEFAULT_TUNE", self.tune))
        self.tune.write_bytes(pool._jsonl_bytes([GOOD]))
        self.holdout = pool.holdout_path()
        self.paraphrases = self.holdout.with_name("paraphrases.jsonl")
        self.holdout.parent.mkdir(parents=True)
        pool.POOL_DIR.mkdir()
        (pool.POOL_DIR / "route_paraphrases.jsonl").write_bytes(b"")

    def publish(self, name="holdout", rows=None):
        path = self.holdout if name == "holdout" else self.paraphrases
        rows = rows if rows is not None else [dict(GOOD, id="H00888", split="holdout")]
        data = pool._jsonl_bytes(rows)
        path.write_bytes(data)
        manifest = pool.POOL_DIR / f"{name}.manifest.json"
        manifest.write_text(json.dumps(pool.holdout_manifest(rows, data, name=name)), encoding="utf8")
        return path, manifest

    def test_both_sealed_paths_and_samefile_aliases_are_private(self):
        self.assertTrue(callable(getattr(pool, "sealed_paths", None)), "sealed_paths is required")
        self.assertTrue(callable(getattr(pool, "is_sealed", None)), "is_sealed is required")
        self.assertEqual({"holdout": self.holdout, "paraphrases": self.paraphrases}, pool.sealed_paths())
        for name, path in pool.sealed_paths().items():
            self.publish(name)
            alias = self.root / f"{name}-alias"
            os.link(path, alias)
            for candidate in (path, path.parent / ".." / "pool" / path.name, alias):
                self.assertTrue(pool.is_sealed(candidate))
                self.assertTrue(pool.is_holdout(candidate))
        self.assertFalse(pool.is_sealed(self.tune))

    def test_second_sealed_file_and_manifest_cannot_be_public_outputs_or_inputs(self):
        path, manifest = self.publish("paraphrases", [dict(GOOD)])
        alias = self.root / "paraphrase-alias"
        manifest_alias = self.root / "manifest-alias"
        os.link(path, alias)
        os.link(manifest, manifest_alias)
        before = path.read_bytes()
        for target in (path, alias, manifest, manifest_alias):
            with self.subTest(target=target.name), self.assertRaises(ValueError):
                pool.atomic_write(target, b"overwritten")
        for target in (path, alias):
            with self.assertRaises(ValueError):
                pool._unsealed_cases(target)
            with self.assertRaises(ValueError):
                pool.verify_keys(self.tune, target)
        self.assertEqual(before, path.read_bytes())

    def test_paraphrase_requires_an_existing_tune_source_and_a_rewrite_id(self):
        rewrite = dict(GOOD, id="R00001", of=GOOD["id"], split="holdout", question="How many buyers?")
        self.assertEqual([], pool.validate([rewrite], pool.TAXONOMY))
        for changes in ({"of": "P99999"}, {"of": "R00002"}, {"id": "P00002"}, {"of": None}):
            with self.subTest(changes=changes):
                self.assertTrue(pool.validate([dict(rewrite, **changes)], pool.TAXONOMY))
        rewrite.pop("of")
        self.assertTrue(pool.validate([rewrite], pool.TAXONOMY))

    def test_paraphrase_cannot_change_any_answer_contract_field(self):
        rewrite = dict(GOOD, id="R00001", of=GOOD["id"], split="holdout", question="How many buyers?")
        for key, value in (("fields", {"customers": "text"}), ("ordered", True),
                           ("definition", "Another meaning"), ("params", ["2026-10-01", "2026-10-31"]),
                           ("sql_a", GOOD["sql_a"] + " AND 1=1"),
                           ("sql_b", GOOD["sql_b"] + " WHERE 1=1"), ("expect", "clarify"),
                           ("time", "none"), ("reference_reply", "Changed answer")):
            with self.subTest(field=key):
                self.assertTrue(pool.validate([dict(rewrite, **{key: value})], pool.TAXONOMY))
        self.tune.write_bytes(pool._jsonl_bytes([dict(GOOD, ordered=True)]))
        self.assertTrue(pool.validate([rewrite], pool.TAXONOMY))

    def test_paraphrase_can_resolve_the_source_in_the_supplied_batch(self):
        self.tune.unlink()
        rewrite = dict(GOOD, id="R00001", of=GOOD["id"], question="How many buyers?", status="draft")
        self.assertEqual([], pool.validate([GOOD, rewrite], pool.TAXONOMY))
        self.assertTrue(pool.validate([dict(GOOD, split="holdout"), rewrite], pool.TAXONOMY))

    def test_paraphrase_can_drop_stale_answer_snapshots_before_reverification(self):
        original = dict(GOOD, answer_snapshot={"business_date": "2026-11-28", "rows": [{"customers": 4}]})
        self.tune.write_bytes(pool._jsonl_bytes([original]))
        rewrite = dict(GOOD, id="R00001", of=GOOD["id"], question="How many buyers?", status="draft")
        self.assertEqual([], pool.validate([rewrite], pool.TAXONOMY))

    def test_paraphrase_manifest_counts_only_distinct_active_source_questions(self):
        rows = [dict(GOOD, id="R00001", of="P00001"), dict(GOOD, id="R00002", of="P00001"),
                dict(GOOD, id="R00003", of="P00002", status="retired")]
        manifest = pool.holdout_manifest(rows, pool._jsonl_bytes(rows))
        self.assertEqual(2, manifest["count"])
        self.assertEqual(1, manifest.get("of_count"))
        self.assertEqual(0, pool.holdout_manifest([dict(row, status="retired") for row in rows], b"").get("of_count"))

    def test_split_cannot_overwrite_the_second_sealed_manifest(self):
        manifest = pool.POOL_DIR / "paraphrases.manifest.json"
        with self.subTest(destination="tune"), self.assertRaises(ValueError):
            pool.split([], manifest, self.holdout, self.root / "fresh.manifest.json")
        manifest.unlink(missing_ok=True)
        self.holdout.unlink(missing_ok=True)
        with self.subTest(destination="manifest"), self.assertRaises(ValueError):
            pool.split([], self.tune, self.holdout, manifest)

    def test_near_duplicates_compare_either_sql_normalize_and_exclude_retired(self):
        self.assertTrue(callable(getattr(pool, "near_duplicates", None)), "near_duplicates is required")
        twin = dict(GOOD, id="H00888", split="holdout", sql_a=" SELECT\n 42 AS customers",
                    sql_b=GOOD["sql_a"].upper().replace(" ", "\t"))
        different = dict(twin, id="H00889", sql_b="SELECT 55 AS customers")
        clarify = dict(GOOD, id="P00002", sql_a="", sql_b="")
        self.assertEqual([("P00001", "H00888")], pool.near_duplicates([GOOD, clarify], [twin, different]))
        self.assertEqual([], pool.near_duplicates([GOOD], [dict(twin, status="retired")]))
        self.assertEqual([("P00001", "H00889")], pool.near_duplicates([GOOD], [different], prefix=6))

    def test_near_duplicate_cli_exposes_only_tune_ids_masks_and_count(self):
        from tools.pool_run import _mask
        self.assertTrue(callable(getattr(pool, "near_duplicates", None)), "near_duplicates is required")
        path, _ = self.publish(rows=[dict(GOOD, id="H00888", split="holdout", question="SEALED SENTINEL")])
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(io.StringIO()):
            self.assertEqual(0, pool.main(["near-duplicates"]))
        rendered = output.getvalue()
        self.assertIn("P00001", rendered)
        self.assertIn(_mask("H00888"), rendered)
        report = json.loads(rendered)
        self.assertEqual(1, report["count"])
        for private in ("H00888", "SEALED SENTINEL", GOOD["sql_a"], str(path)):
            self.assertNotIn(private, rendered)

    def test_retire_preserves_audit_rows_and_updates_the_active_manifest(self):
        from tools.pool_run import _mask
        self.assertTrue(callable(getattr(pool, "retire", None)), "retire is required")
        rows = [dict(GOOD, id="H00888", split="holdout"), dict(GOOD, id="H00889", split="holdout")]
        path, manifest = self.publish(rows=rows)
        self.assertEqual(1, pool.retire(path, [_mask("H00888")]))
        retired, active = pool.load(path)
        self.assertEqual(dict(rows[0], status="retired"), retired)
        self.assertEqual(rows[1], active)
        report = json.loads(manifest.read_text(encoding="utf8"))
        self.assertEqual(dict(sha256=hashlib.sha256(path.read_bytes()).hexdigest(), count=1,
                              by_domain={"order_header": 1}, by_kind={"distinct_count": 1}), report)
        self.assertEqual([], pool.validate([retired, active], pool.TAXONOMY))
        self.assertEqual(0, pool.retire(path, [_mask("H00888")]))

    def test_retire_cli_accepts_only_masks_and_configured_paths(self):
        from tools.pool_run import _mask
        self.assertTrue(callable(getattr(pool, "retire", None)), "retire is required")
        for name in ("holdout", "paraphrases"):
            path, manifest = self.publish(name)
            alias = self.root / f"{name}-alias"
            os.link(path, alias)
            before = path.read_bytes(), manifest.read_bytes()
            for candidate, masks in ((path, ["H00888"]), (path, ["ffffffff"]), (alias, [_mask("H00888")])):
                with self.assertRaises(ValueError):
                    pool.retire(candidate, masks)
                self.assertEqual(before, (path.read_bytes(), manifest.read_bytes()))
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(0, pool.main(["retire", name, _mask("H00888")]))
            self.assertNotIn("H00888", output.getvalue())
            self.assertEqual(0, json.loads(manifest.read_text(encoding="utf8"))["count"])

    def test_retire_rolls_back_an_interrupted_manifest_write(self):
        from tools.pool_run import _mask
        self.assertTrue(callable(getattr(pool, "retire", None)), "retire is required")
        path, manifest = self.publish()
        before = path.read_bytes(), manifest.read_bytes()
        real_replace = pool._replace_bytes
        def fail_manifest(destination, data):
            if destination == manifest:
                raise OSError("synthetic manifest failure")
            return real_replace(destination, data)
        with patch.object(pool, "_replace_bytes", side_effect=fail_manifest), self.assertRaises(OSError):
            pool.retire(path, [_mask("H00888")])
        self.assertEqual(before, (path.read_bytes(), manifest.read_bytes()))
        self.assertEqual(1, pool.retire(path, [_mask("H00888")]))

    def test_split_waits_for_pending_retirement_recovery(self):
        path, manifest = self.publish()
        path.with_name("retire.holdout.pending.json").write_text("{}", encoding="utf8")
        before = self.tune.read_bytes(), path.read_bytes(), manifest.read_bytes()
        with self.assertRaisesRegex(ValueError, "retirement"):
            pool.split([], self.tune, path, manifest)
        self.assertEqual(before, (self.tune.read_bytes(), path.read_bytes(), manifest.read_bytes()))

    def paraphrase_draft(self, rows=None):
        rows = rows if rows is not None else [dict(
            GOOD, id="R00001", of="P00001", question="SEALED SENTINEL draft wording",
            status="draft", verified_at=None, result_sha256=None)]
        path = self.root / "draft.jsonl"
        path.write_bytes(pool._jsonl_bytes(rows))
        return path

    def seal(self, draft):
        self.assertTrue(callable(getattr(pool, "seal_paraphrases", None)), "seal_paraphrases is required")
        return pool.seal_paraphrases(draft)

    def test_seal_rejects_normalized_public_wording_without_publishing_or_disclosing(self):
        private, manifest = self.publish("paraphrases", [dict(
            GOOD, id="R00100", of="P00001", split="holdout", question="Existing sealed wording")])
        public = dict(of="P00001", question="ＳＥＡＬＥＤ， sentinel draft wording!", lang="en", style="formal")
        (pool.POOL_DIR / "route_paraphrases.jsonl").write_bytes(pool._jsonl_bytes([public]))
        draft = self.paraphrase_draft()
        before = private.read_bytes(), manifest.read_bytes(), draft.read_bytes()
        self.assertTrue(callable(getattr(pool, "seal_paraphrases", None)), "seal_paraphrases is required")
        output, errors = io.StringIO(), io.StringIO()
        with (patch.object(pool, "prepare_reader") as reader, redirect_stdout(output), redirect_stderr(errors),
              self.assertRaises(SystemExit) as raised):
            pool.main(["seal-paraphrases", str(draft)])
        reader.assert_not_called()
        self.assertNotEqual(0, raised.exception.code)
        self.assertEqual(before, (private.read_bytes(), manifest.read_bytes(), draft.read_bytes()))
        for secret in ("SEALED SENTINEL", "R00001", GOOD["sql_a"], str(draft), "invalid choice"):
            self.assertNotIn(secret, output.getvalue() + errors.getvalue())

    def test_seal_rejects_missing_source_and_answer_contract_drift_before_verification(self):
        base = dict(GOOD, id="R00001", of="P00001", question="SEALED SENTINEL", status="draft")
        invalid = [dict(base, ordered=True), dict(base, definition="Changed meaning"),
                   dict(base, of="P99999"), dict(base, id="P00002"),
                   {key: value for key, value in base.items() if key != "of"}]
        for row in invalid:
            with self.subTest(fields=tuple(sorted(row))), patch.object(pool, "prepare_reader") as reader:
                with self.assertRaises(ValueError):
                    self.seal(self.paraphrase_draft([row]))
                reader.assert_not_called()
                self.assertFalse(self.paraphrases.exists())
                self.assertFalse(pool.sealed_manifest_path("paraphrases").exists())

    def test_seal_rejects_duplicate_ids_and_wording_in_batch_and_either_private_pool(self):
        base = dict(GOOD, id="R00001", of="P00001", question="SEALED SENTINEL", status="draft")
        batches = [[base, dict(base, question="Other wording")],
                   [base, dict(base, id="R00002", question="sealed， SENTINEL!")]]
        for rows in batches:
            with self.subTest(batch=len(rows)), self.assertRaises(ValueError):
                self.seal(self.paraphrase_draft(rows))
        for name in ("holdout", "paraphrases"):
            for row in (dict(base, split="holdout", status="retired", question="Other wording"),
                        dict(base, id="R00999", split="holdout", status="retired", question="sealed sentinel!")):
                private, manifest = self.publish(name, [row])
                before = private.read_bytes(), manifest.read_bytes()
                with self.subTest(name=name), self.assertRaises(ValueError):
                    self.seal(self.paraphrase_draft([base]))
                self.assertEqual(before, (private.read_bytes(), manifest.read_bytes()))
                private.unlink()
                manifest.unlink()

    def test_seal_requires_every_independent_sql_verification_to_succeed(self):
        private, manifest = self.publish("paraphrases", [dict(
            GOOD, id="R00100", of="P00001", split="holdout", question="Earlier sealed wording")])
        draft = self.paraphrase_draft()
        before = private.read_bytes(), manifest.read_bytes(), draft.read_bytes()
        self.assertTrue(callable(getattr(pool, "seal_paraphrases", None)), "seal_paraphrases is required")
        output, errors = io.StringIO(), io.StringIO()
        with (patch.object(pool, "prepare_reader"),
              patch.object(pool, "run_read_query", side_effect=RuntimeError("SEALED SENTINEL private SQL")),
              redirect_stdout(output), redirect_stderr(errors), self.assertRaises(SystemExit)):
            pool.main(["seal-paraphrases", str(draft)])
        self.assertEqual(before, (private.read_bytes(), manifest.read_bytes(), draft.read_bytes()))
        for secret in ("SEALED SENTINEL", "R00001", GOOD["sql_a"], str(draft)):
            self.assertNotIn(secret, output.getvalue() + errors.getvalue())

    def test_seal_suppresses_private_reader_output_and_restores_logging(self):
        draft = self.paraphrase_draft()
        level = logging.root.manager.disable
        def noisy_reader(*args, **kwargs):
            print("SEALED SENTINEL stdout")
            print("SEALED SENTINEL stderr", file=pool.sys.stderr)
            logging.error("SEALED SENTINEL logger")
            raise RuntimeError("SEALED SENTINEL query failure")
        for cli in (False, True):
            output, errors = io.StringIO(), io.StringIO()
            with patch.object(logging.root, "handlers", []):
                with (self.subTest(cli=cli), patch.object(pool, "prepare_reader"),
                      patch.object(pool, "run_read_query", side_effect=noisy_reader),
                      redirect_stdout(output), redirect_stderr(errors),
                      self.assertRaises(SystemExit if cli else ValueError)):
                    pool.main(["seal-paraphrases", str(draft)]) if cli else self.seal(draft)
                self.assertEqual([], logging.root.handlers)
            self.assertNotIn("SEALED SENTINEL", output.getvalue() + errors.getvalue())
            self.assertEqual(level, logging.root.manager.disable)
            self.assertFalse(self.paraphrases.exists())

    def test_seal_requires_the_public_wording_file_before_verifying(self):
        (pool.POOL_DIR / "route_paraphrases.jsonl").unlink()
        with (patch.object(pool, "prepare_reader") as reader,
              patch.object(pool, "run_read_query", return_value=([{"customers": 4}], False)),
              self.assertRaises(OSError)):
            self.seal(self.paraphrase_draft())
        reader.assert_not_called()
        self.assertFalse(self.paraphrases.exists())

    def test_seal_refuses_a_destination_outside_the_configured_private_directory(self):
        other = self.root / "elsewhere" / "paraphrases.jsonl"
        with patch.object(pool, "sealed_paths", return_value={"holdout": self.holdout, "paraphrases": other}):
            with self.assertRaises(ValueError):
                self.seal(self.paraphrase_draft())
        self.assertFalse(other.exists())

    def test_seal_appends_verified_rows_and_recomputes_the_active_manifest(self):
        old = dict(GOOD, id="R00100", of="P00001", split="holdout", question="Earlier sealed wording")
        private, manifest = self.publish("paraphrases", [old])
        prefix = private.read_bytes()
        rows = [dict(GOOD, id=f"R{i:05}", of="P00001", question=f"New sealed wording {i}", status="draft")
                for i in (1, 2)]
        draft = self.paraphrase_draft(rows)
        original_draft = draft.read_bytes()
        with (patch.object(pool, "prepare_reader") as reader,
              patch.object(pool, "run_read_query", return_value=([{"customers": 4}], False)) as query):
            result = self.seal(draft)
        reader.assert_called_once_with()
        self.assertEqual(4, query.call_count)
        self.assertTrue(all(c.kwargs["require_oms_reader"] for c in query.call_args_list))
        self.assertEqual((2, {"verified": 2}), (result["added"], result["verification"]))
        self.assertTrue(private.read_bytes().startswith(prefix))
        self.assertEqual(original_draft, draft.read_bytes())
        sealed = pool.load(private)
        self.assertEqual([old], sealed[:1])
        self.assertTrue(all(c["split"] == "holdout" and c["status"] == "verified" and c["verified_at"]
                            and c["result_sha256"] for c in sealed[1:]))
        frozen = json.loads(manifest.read_bytes())
        self.assertEqual((3, 1), (frozen["count"], frozen["of_count"]))
        self.assertEqual(hashlib.sha256(private.read_bytes()).hexdigest(), frozen["sha256"])
        self.assertEqual({"order_header": 3}, frozen["by_domain"])
        self.assertEqual({"distinct_count": 3}, frozen["by_kind"])

    def test_seal_allows_nonanswer_contracts_without_database_queries(self):
        original = dict(GOOD, expect="clarify", kind="clarify_or_refuse", fields={}, sql_a="", sql_b="",
                        difference="", params=[])
        self.tune.write_bytes(pool._jsonl_bytes([original]))
        draft = self.paraphrase_draft([dict(original, id="R00001", of="P00001", status="draft")])
        with patch.object(pool, "prepare_reader") as reader, patch.object(pool, "run_read_query") as query:
            result = self.seal(draft)
        self.assertEqual({"verified": 1}, result["verification"])
        reader.assert_not_called()
        query.assert_not_called()

    def test_seal_rejects_private_destinations_inside_checkout(self):
        draft = self.paraphrase_draft()
        with patch.object(pool, "ROOT", self.root), self.assertRaises(ValueError):
            self.seal(draft)
        self.assertFalse(self.paraphrases.exists())

    def test_seal_rolls_back_a_failed_manifest_and_retry_succeeds(self):
        old = dict(GOOD, id="R00100", of="P00001", split="holdout", question="Earlier sealed wording")
        private, manifest = self.publish("paraphrases", [old])
        before = private.read_bytes(), manifest.read_bytes()
        draft = self.paraphrase_draft()
        real_replace = pool._replace_bytes
        def fail_manifest(destination, data):
            if destination == manifest:
                raise OSError("synthetic manifest failure")
            return real_replace(destination, data)
        with (patch.object(pool, "prepare_reader"),
              patch.object(pool, "run_read_query", return_value=([{"customers": 4}], False))):
            with patch.object(pool, "_replace_bytes", side_effect=fail_manifest), self.assertRaises(OSError):
                self.seal(draft)
            self.assertEqual(before, (private.read_bytes(), manifest.read_bytes()))
            self.assertEqual(1, self.seal(draft)["added"])
        self.assertFalse(private.with_name("seal.paraphrases.pending.json").exists())

    def test_seal_recovers_a_hard_stop_and_retire_waits_for_the_same_transaction(self):
        from tools.pool_run import _mask
        old = dict(GOOD, id="R00100", of="P00001", split="holdout", question="Earlier sealed wording")
        private, manifest = self.publish("paraphrases", [old])
        before = private.read_bytes(), manifest.read_bytes()
        draft = self.paraphrase_draft()
        self.assertTrue(callable(getattr(pool, "seal_paraphrases", None)), "seal_paraphrases is required")
        real_replace = pool._replace_bytes
        def interrupt(destination, data):
            if destination == manifest:
                raise OSError("simulated process exit")
            return real_replace(destination, data)
        with (patch.object(pool, "prepare_reader"),
              patch.object(pool, "run_read_query", return_value=([{"customers": 4}], False))):
            with (patch.object(pool, "_recover_append"), patch.object(pool, "_replace_bytes", side_effect=interrupt),
                  self.assertRaises(OSError)):
                self.seal(draft)
            self.assertNotEqual(before[0], private.read_bytes())
            with self.assertRaises(ValueError):
                pool.retire(private, [_mask("R00100")])
            self.assertEqual(1, self.seal(draft)["added"])
        self.assertEqual(2, len(pool.load(private)))

    def test_retiring_all_paraphrases_retains_zero_source_count_and_holdout_compatibility(self):
        from tools.pool_run import _mask
        private, manifest = self.publish("paraphrases", [dict(
            GOOD, id="R00001", of="P00001", split="holdout", question="Sealed wording")])
        self.assertEqual(1, pool.retire(private, [_mask("R00001")]))
        result = json.loads(manifest.read_bytes())
        self.assertEqual((0, 0, {}, {}), (result["count"], result["of_count"], result["by_domain"], result["by_kind"]))
        self.assertIn("name", pool.holdout_manifest.__code__.co_varnames, "manifest must retain the named pool contract")
        self.assertEqual(0, pool.holdout_manifest([], b"", name="paraphrases")["of_count"])
        self.assertNotIn("of_count", pool.holdout_manifest([], b"", name="holdout"))


class KeyVerificationTests(unittest.TestCase):
    def test_snapshot_contains_the_actual_verified_answer_including_zero(self):
        from decimal import Decimal
        case = dict(GOOD, fields={"total": "cents"},
                    sql_a="SELECT SUM(x) AS total FROM dbo.orders", sql_b="SELECT MAX(x) AS total FROM dbo.orders",
                    params=[])
        day = date(2026, 11, 28)
        with patch.object(pool, "run_read_query", return_value=([{"total": Decimal("0.000000")}], False)):
            result = pool.verify_case(case, day, with_answers=True)
        self.assertEqual({"business_date": "2026-11-28", "rows": [{"total": "0.00"}]}, result["answer_snapshot"])
        with patch.object(pool, "run_read_query", side_effect=[([{"total": 1}], False), ([{"total": 2}], False)]):
            result = pool.verify_case(case, day, with_answers=True)
        self.assertEqual("disagree", result["status"])
        self.assertNotIn("answer_snapshot", result)

    def test_answer_book_only_uses_frozen_tune_and_preserves_clarification(self):
        answer = dict(GOOD, id="T1", question="Count the orders?", lang="en")
        with patch.object(pool, "run_read_query", return_value=([{"customers": 12}], False)):
            answer.update(pool.verify_case(answer, date(2026, 11, 28), with_answers=True))
        clarify = dict(GOOD, id="T2", expect="clarify", kind="clarify_or_refuse", fields={}, sql_a="", sql_b="",
                       params=[], difference="", reference_reply="请指定下单日期范围。")
        with TemporaryDirectory() as tmp:
            tune, book = Path(tmp) / "tune.jsonl", Path(tmp) / "answers.md"
            with patch.object(pool, "DEFAULT_TUNE", tune):
                pool.write_jsonl(tune, [answer, clarify])
                pool.answer_book(book)
                text = book.read_text(encoding="utf8")
                self.assertIn("Count the orders?", text)
                self.assertIn("12", text)
                self.assertIn(clarify["reference_reply"], text)
                tune.write_text(json.dumps(dict(answer, split="holdout")), encoding="utf8")
                with self.assertRaises(ValueError):
                    pool.answer_book(book)
                self.assertEqual(text, book.read_text(encoding="utf8"))

    def test_contact_valued_identifier_stays_in_private_answer_copy(self):
        day = date(2026, 11, 28)
        case = dict(GOOD, fields={"code": "text", "orders": "number"}, private_answer_fields=["code"],
                    sql_a="SELECT id AS code, cnt AS orders FROM dbo.orders", params=[],
                    sql_b="SELECT x AS code, y AS orders FROM dbo.orders")
        original = [{"code": "CONTACTTESTVALUE", "orders": 12}]
        with patch.object(pool, "run_read_query", return_value=(original, False)):
            case.update(pool.verify_case(case, day, with_answers=True))
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            tune, public, private = root / "tune.jsonl", root / "public.md", root / "private/full.md"
            with (patch.object(pool, "DEFAULT_TUNE", tune),
                  patch.object(pool, "holdout_path", return_value=root / "private/holdout.jsonl")):
                pool.write_jsonl(tune, [case])
                self.assertNotIn("CONTACTTESTVALUE", tune.read_text(encoding="utf8"))
                self.assertNotIn("code", pool.load(tune)[0]["answer_snapshot"]["rows"][0])
                pool.answer_book(public)
                self.assertNotIn("CONTACTTESTVALUE", public.read_text(encoding="utf8"))
                self.assertIn("12", public.read_text(encoding="utf8"))
                pool.answer_book(private, private=True)
                self.assertIn("CONTACTTESTVALUE", private.read_text(encoding="utf8"))
                with self.assertRaises(ValueError):
                    pool.answer_book(public, private=True)
    today = date(2026, 11, 27)

    def test_relative_dates_bind_to_clarion_days(self):
        self.assertEqual([(date(2026, 11, 26) - pool.EPOCH).days, 7],
                         pool.bind(["today-1", {"value": 7}], self.today))

    def test_agreeing_sql_is_verified(self):
        with patch.object(pool, "run_read_query", side_effect=[
            ([{"customers": 4}], False), ([{"customers": "4.0"}], False)
        ]) as run:
            result = pool.verify_case(GOOD, self.today)
        self.assertEqual(("verified", 1), (result["status"], result["rows"]))
        self.assertRegex(result["result_sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(200, run.call_args.kwargs["row_limit"])
        self.assertTrue(run.call_args.kwargs["require_oms_reader"])

    def test_disagreeing_sql_is_flagged(self):
        with patch.object(pool, "run_read_query", side_effect=[
            ([{"customers": 4}], False), ([{"customers": 19}], False)
        ]):
            self.assertEqual("disagree", pool.verify_case(GOOD, self.today)["status"])

    def test_large_results_are_refused(self):
        for data in (([{"customers": n} for n in range(201)], False), ([], True)):
            with self.subTest(data=len(data[0])), patch.object(pool, "run_read_query", return_value=data):
                self.assertEqual("too_large", pool.verify_case(GOOD, self.today)["status"])

    def test_order_matters_only_when_requested(self):
        a, b = [{"customers": 1}, {"customers": 2}], [{"customers": 2}, {"customers": 1}]
        with patch.object(pool, "run_read_query", side_effect=[(a, False), (b, False)] * 2):
            self.assertEqual("verified", pool.verify_case(GOOD, self.today)["status"])
            self.assertEqual("disagree", pool.verify_case(dict(GOOD, ordered=True), self.today)["status"])

    def test_empty_and_normalization_errors_are_visible(self):
        with patch.object(pool, "run_read_query", return_value=([], False)):
            result = pool.verify_case(GOOD, self.today)
            self.assertEqual("verified", result["status"])
            self.assertIn("empty", result["detail"])
        with patch.object(pool, "run_read_query", return_value=([{"customers": "n/a"}], False)):
            self.assertEqual("error", pool.verify_case(GOOD, self.today)["status"])

    def test_cli_rejects_invalid_batch_before_opening_reader(self):
        with TemporaryDirectory() as tmp, patch.object(pool, "run_read_query") as query:
            path, out = Path(tmp) / "input.jsonl", Path(tmp) / "out.jsonl"
            path.write_text(json.dumps(dict(GOOD, sql_a="SELECT 1 AS customers;")) + "\n", encoding="utf-8")
            with self.assertRaises(SystemExit):
                with redirect_stderr(io.StringIO()):
                    pool.main(["verify-keys", str(path), "--out", str(out)])
            self.assertFalse(out.exists())
            query.assert_not_called()

    def test_only_draft_preserves_other_cases_and_never_queries_for_status_cases(self):
        case = dict(GOOD, id="P00002", expect="clarify", fields={}, sql_a="", sql_b="", params=[],
                    difference="", kind="clarify_or_refuse", status="draft")
        with TemporaryDirectory() as tmp, patch.object(pool, "run_read_query") as query:
            path = Path(tmp) / "input.jsonl"
            path.write_text("\n".join(map(json.dumps, (GOOD, case))), encoding="utf-8")
            with redirect_stdout(io.StringIO()):
                pool.main(["verify-keys", str(path), "--out", str(path), "--only-draft"])
            old, new = pool.load(path)
            self.assertEqual(GOOD, old)
            self.assertEqual("verified", new["status"])
            self.assertTrue(new["verified_at"])
            query.assert_not_called()


class SplitTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"LOCALAPPDATA": str(self.folder / "private")}))
        self.tune = self.folder / "tune.jsonl"
        self.holdout = pool.holdout_path()
        self.manifest = self.folder / "manifest.json"
        self.paths = (self.tune, self.holdout, self.manifest)
        self.batch = [dict(GOOD, id=f"P{i:05}") for i in range(1, 21)]

    def test_split_archives_only_tune_contact_fields(self):
        batch = []
        for is_private in (False, True):
            case = next(c for c in self.batch if (random.Random(c["id"]).random() < .3) == is_private)
            case = dict(case, fields={"code": "text"}, private_answer_fields=["code"], params=[],
                        sql_a="SELECT a AS code FROM x", sql_b="SELECT b AS code FROM y")
            value = "SEALEDVALUE" if is_private else "TUNEVALUE"
            with patch.object(pool, "run_read_query", return_value=([{"code": value}], False)):
                case.update(pool.verify_case(case, date(2026,11,28), with_answers=True))
            batch.append(case)
        pool.split(batch, *self.paths)
        self.assertNotIn("TUNEVALUE", self.tune.read_text(encoding="utf8"))
        self.assertNotIn("SEALEDVALUE", self.tune.read_text(encoding="utf8"))
        self.assertIn("SEALEDVALUE", self.holdout.read_text(encoding="utf8"))
        archives = list((self.holdout.parent / "answers").glob("*.json"))
        self.assertEqual(1, len(archives))
        self.assertIn("TUNEVALUE", archives[0].read_text(encoding="utf8"))
        self.assertNotIn("SEALEDVALUE", archives[0].read_text(encoding="utf8"))

    def test_split_is_deterministic_and_never_duplicates(self):
        pool.split(self.batch[:8], *self.paths)
        pool.split(self.batch[8:], *self.paths)
        tune, holdout = pool.load(self.tune), pool.load(self.holdout)
        ids = {c["id"] for c in self.batch if random.Random(c["id"]).random() < 0.3}
        self.assertEqual(ids, {c["id"] for c in holdout})
        self.assertFalse(ids.intersection(c["id"] for c in tune))
        self.assertEqual({"holdout"}, {c["split"] for c in holdout})
        self.assertEqual({"tune"}, {c["split"] for c in tune})
        self.assertEqual({"count": len(ids), "by_domain": {"order_header": len(ids)},
                          "by_kind": {"distinct_count": len(ids)},
                          "sha256": hashlib.sha256(self.holdout.read_bytes()).hexdigest()},
                         json.loads(self.manifest.read_text("utf-8")))
        before = [p.read_bytes() for p in self.paths]
        with self.assertRaisesRegex(ValueError, "duplicate"):
            pool.split([dict(GOOD, id=sorted(ids)[0])], *self.paths)
        self.assertEqual(before, [p.read_bytes() for p in self.paths])

    def test_nonverified_and_misplaced_holdout_rejected_before_write(self):
        with self.assertRaises(ValueError):
            pool.split([dict(GOOD, status="draft")], *self.paths)
        with self.assertRaises(ValueError):
            pool.split([GOOD], self.tune, self.folder / "holdout.jsonl", self.manifest)
        self.assertFalse(any(p.exists() for p in self.paths))

    def test_changed_private_file_rejected_without_rewriting_manifest(self):
        pool.split(self.batch[:8], *self.paths)
        before = self.manifest.read_bytes()
        self.holdout.write_bytes(self.holdout.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValueError, "manifest"):
            pool.split(self.batch[8:], *self.paths)
        self.assertEqual(before, self.manifest.read_bytes())

    def test_write_failure_rolls_back_and_retry_succeeds(self):
        pool.split(self.batch[:8], *self.paths)
        before = [p.read_bytes() for p in self.paths]
        save = pool._replace_bytes
        def fail_manifest(path, data):
            if path == self.manifest:
                raise OSError("cannot publish manifest")
            return save(path, data)
        with patch.object(pool, "_replace_bytes", side_effect=fail_manifest), self.assertRaises(OSError):
            pool.split(self.batch[8:], *self.paths)
        self.assertEqual(before, [p.read_bytes() for p in self.paths])
        pool.split(self.batch[8:], *self.paths)
        self.assertEqual(20, len(pool.load(self.tune)) + len(pool.load(self.holdout)))

    def test_cli_rejects_holdout_before_it_can_be_copied(self):
        pool.split(self.batch, *self.paths)
        with redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit):
            pool.main(["verify-keys", str(self.holdout), "--out", str(self.tune)])
        self.assertNotIn(GOOD["question"], error.getvalue())

    def test_private_path_is_reserved_for_split_including_aliases(self):
        pool.split(self.batch, *self.paths)
        alias = self.folder / "another-name"
        os.link(self.holdout, alias)
        before = self.holdout.read_bytes()
        for path in (alias, self.holdout):
            with self.assertRaises(ValueError):
                pool.atomic_write(path, b"incorrect destination")
            with self.assertRaises(ValueError):
                pool.verify_keys(self.tune, path)
            with self.assertRaises(ValueError):
                pool.split([], path, self.holdout, self.manifest)
            with self.assertRaises(ValueError):
                pool.split([], self.tune, self.holdout, path)
        self.assertEqual(before, self.holdout.read_bytes())
        with self.assertRaises(ValueError):
            pool.write_jsonl(self.tune, [dict(GOOD, split="holdout")])

    def test_next_split_recovers_interrupted_publication(self):
        pool.split(self.batch[:8], *self.paths)
        save = pool._replace_bytes
        def interrupt(path, data):
            if path == self.holdout:
                raise OSError("interrupted")
            return save(path, data)
        # Leave the journal behind just as a process exit between replacements would.
        with patch.object(pool, "_recover_split"), patch.object(pool, "_replace_bytes", side_effect=interrupt):
            with self.assertRaises(OSError):
                pool.split(self.batch[8:], *self.paths)
        pool.split(self.batch[8:], *self.paths)
        rows = pool.load(self.tune) + pool.load(self.holdout)
        self.assertCountEqual([c["id"] for c in rows], [c["id"] for c in self.batch])
