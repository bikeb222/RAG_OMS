"""Submit the frozen business questions in real Edge sessions and reconcile the displayed rows.

The oracle is hand-written SQL in the case file. Freeze questions, SQL, types and requested
ordering before the first web answer. A pass requires the requested measures/filters and
all expected rows including duplicates. Compare amounts exactly except designated cents.
Read the oracle before and after each browser submission. A change is indeterminate.
A semantic review can reject a coincidental numeric match. Never retry to improve the score.
"""
import argparse
import asyncio
from collections import Counter
from contextlib import closing, contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from fractions import Fraction
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import sys
from time import monotonic
from zipfile import BadZipFile

ROOT = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))
from oms_rag.chatgpt import WEB_MODELS
from oms_rag.sales import business_today
from oms_rag.sqlserver import run_read_query

MANIFEST = ROOT / "eval/live-business-2026-11-25.json"
URL = os.environ.get("OMS_RAG_BENCHMARK_URL", "http://127.0.0.1:8113")
EPOCH = date(1800, 12, 28)


def manifest_fingerprint(split=None, case_ids=None):
    # The same frozen text can be checked out with CRLF on Windows or LF on Linux.
    source = MANIFEST.read_text(encoding="utf-8") if split is None and case_ids is None else json.dumps(
        selected_cases(split, case_ids), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def utc():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_reference(case):
    if case.get("expect"):
        return []
    days = [((business_today() if d == "today" else date.fromisoformat(d)) - EPOCH).days for d in case["params"]]
    if case.get("paged"):
        prefix, sql = case["sql"].split("-- result\n")
        rows = json_rows(prefix, sql, days)
        if "decline_percent" in case:
            return reference_case_declines(rows, case["decline_percent"], case["fields"])
        return rows
    rows, truncated = run_read_query(case["sql"], days)
    if truncated or len(rows) > 50 or any(set(r) != set(case["fields"]) for r in rows):
        raise ValueError(f"Check the reference column aliases or result size for {case['id']}.")
    return rows


def json_rows(prefix, sql, params):
    # Return a single JSON scalar over the reader so a full-set check never
    # silently compares only the first 100 keys from a larger population.
    rows, _ = run_read_query(f"{prefix} SELECT ({sql} FOR JSON PATH, INCLUDE_NULL_VALUES) AS payload OPTION (RECOMPILE)", params)
    return json.loads(rows[0]["payload"] or "[]", parse_float=Decimal)


def reference_case_declines(rows, percent, fields):
    """Independent oracle: exact fractions of raw quantities by selling pack and period."""
    totals = {}
    for row in rows:
        quantities, missing = totals.setdefault(row["product"], ([Fraction(), Fraction()], [0, 0]))
        half = int(row["period"])
        if row["pack"] is None:
            missing[half] += row["lines"]
        else:
            quantities[half] += Fraction(row["qty"]) / Fraction(row["pack"])
    remaining = (100 - Fraction(str(percent))) / 100
    result = []
    for product, ((previous, recent), missing) in sorted(totals.items()):
        if previous > 0 and recent <= previous * remaining:
            row = dict(product=product, previous_cases=Decimal(previous.numerator) / Decimal(previous.denominator),
                       recent_cases=Decimal(recent.numerator) / Decimal(recent.denominator), unknown_pack_lines=sum(missing))
            result.append({key: row[key] for key in fields})
    return result


class PageLimitExceeded(ValueError):
    """A compiled page established that the requested row bound was exceeded."""


def full_page_plan(data, *, max_rows=None):
    """Reconcile the set behind a server-issued cursor, optionally stopping at a proven row bound."""
    if max_rows is not None:
        from oms_rag.collect import read_page
        if type(max_rows) is not int or max_rows < 0:
            raise ValueError("Expected a nonnegative row bound.")
        rows = list(data["rows"])
        more = data["truncated"]
        plan = dict(data["query_plan"], message=data.get("definition", ""))
        while len(rows) <= max_rows:
            if not more:
                return rows
            if len(rows) == max_rows:  # the cursor proves at least one additional row
                break
            page = read_page(data["intent"], "", plan, data["sources"], "sqlserver", len(rows))
            more = page["truncated"]
            if more and not page["rows"]:
                raise ValueError("The compiled cursor did not advance.")
            rows.extend(page["rows"])
        raise PageLimitExceeded("The software returned more rows than the reference.")
    from oms_rag.catalog import load_catalog
    from oms_rag.explore import compile_analysis
    from oms_rag.relational import display_value, relational_parts
    plan = data["query_plan"]
    if plan["limit"] != 101:
        return []
    day_keys = set()
    if data["intent"] == "database.query":
        prefix, sql, params, outputs, _ = relational_parts(plan, load_catalog("sqlserver", data["sources"]), True)
        suffix = " OFFSET ? ROWS FETCH NEXT ? ROWS ONLY"
        if not sql.endswith(suffix):
            return []
        sql, params = sql[:-len(suffix)], params[:-2]
        return [{label: display_value(row[key], is_day) for label, (key, _, is_day) in outputs.items()}
                for row in json_rows(prefix, sql, params)]
    else:
        as_of = date.fromisoformat(plan["as_of"]) if "as_of" in plan else None
        sql, params = compile_analysis(plan, True, today=as_of)
        if not sql.startswith("SELECT TOP (101) "):
            return []
        sql = "SELECT " + sql.removeprefix("SELECT TOP (101) ")
        day_keys.update(k for k in plan["groups"] if k.endswith("_day"))
    rows = json_rows("", sql, params)
    for row in rows:
        for key in day_keys:
            row[key] = display_value(row[key], True)
    return rows


def atomic_json(path, value):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    temp.replace(path)


def cell(value, kind):
    if kind == "text-blank" and str(value or "").strip().casefold() in {
        "", "—", "(blank)", "blank", "(empty)", "empty", "未填", "未填写", "空白", "空", "未指定"
    }:
        return ""
    if value is None or value == "—":
        return None
    text = str(value).strip()
    if kind in {"number", "cents"}:
        number = Decimal(text.replace(",", ""))
        if not number.is_finite():
            raise ValueError("Invalid numeric cell")
        return number.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if kind == "cents" else number
    if kind in {"date", "month"}:
        parts = re.fullmatch(r"(\d{4})[-年/](\d{1,2})(?:[-月/](\d{1,2})日?)?月?", text)
        if parts:
            year, month, day = parts.groups()
            if kind == "month" and not day:
                return f"{int(year):04}-{int(month):02}"
            if kind == "date" and day:
                return date(int(year), int(month), int(day)).isoformat()
    return text


def tuples(rows, fields, mapping):
    return [tuple(cell(row[mapping[f]], kind) for f, kind in fields.items()) for row in rows]


def compare(case, observation, mapping):
    if observation.get("harness_error"):
        return "unverified"
    expected_status = case.get("expect")
    if (fallback_status := case.get("allowed_fallback")) and fallback_status == observation.get("status"):
        expected_status = fallback_status
    if expected_status:
        return ("match" if observation["http"] == 200 and observation["render_ok"]
                and observation["target"] == "sqlserver" and not observation["web_row_count"]
                and observation["status"] == expected_status else "wrong_status")
    fields = case["fields"]
    identity = {f: f for f in fields}
    before = tuples(observation["before"], fields, identity)
    after = tuples(observation["after"], fields, identity)
    if Counter(before) != Counter(after) or (case.get("ordered") and before != after):
        return "changed_data"
    if observation["http"] != 200 or observation["status"] != "answered":
        return "no_answer"
    if not observation["render_ok"] or observation["target"] != "sqlserver":
        return "unverified_ui"
    paged = case.get("paged") and len(before) > 100
    if bool(observation["truncated"]) != bool(paged) or observation["web_row_count"] != (100 if paged else len(before)):
        return "wrong_rows"
    if case.get("download"):
        file = observation.get("download") or {}
        if file.get("format") != case["download"] or file.get("row_count") != len(before):
            return "wrong_file"
    if not before:
        if observation.get("display_rows"):
            return "wrong_rows"
        if case.get("download") and file.get("rows"):
            return "wrong_file"
        return "match"
    if set(mapping) != set(fields) or len(set(mapping.values())) != len(fields):
        return "wrong_fields"
    try:
        actual = tuples(observation["display_rows"], fields, mapping)
        if case.get("download") and tuples(file["rows"], fields, mapping) != actual:
            return "wrong_file"
    except (KeyError, ArithmeticError, ValueError):
        return "wrong_fields"
    if paged:
        if not observation.get("has_cursor"):
            return "wrong_rows"
        try:
            full_rows = observation["full_rows"]
            # Early saved physical-query observations kept the compiler's c0/c1
            # aliases. Their original displayed column order supplies the labels.
            if (observation.get("intent") == "database.query" and full_rows and "c0" in full_rows[0]
                    and not set(mapping.values()) <= full_rows[0].keys()):
                from oms_rag.relational import display_value
                labels = observation["columns"]
                days = {mapping[k] for k, kind in fields.items() if kind == "date"}
                full_rows = [{label: display_value(row[f"c{i}"], label in days) for i, label in enumerate(labels)}
                             for row in full_rows]
            full = tuples(full_rows, fields, mapping)
        except (KeyError, ArithmeticError, ValueError):
            return "wrong_fields"
        if actual != full[:len(actual)]:
            return "wrong_page"
        actual = full
    if Counter(actual) != Counter(before):
        return "wrong_values"
    if case.get("ordered") and actual != before:
        return "wrong_order"
    return "match"


def grade_product_run(evidence, folder):
    """Score the same public UI fields and checked business routes on either Step 12 split."""
    split = evidence["split"]
    gold = json.loads((ROOT / "eval/step12-product-questions.json").read_text(encoding="utf-8"))
    expected = {c["id"]: c["expect"] for c in (*gold["cases"], *gold["extra_cases"]) if c["split"] == split}
    aliases = {"customers": ("count_distinct_customer", "customer_count", "distinct_customers"),
               "invoices": ("count_distinct_invoice_no", "invoice_count", "distinct_invoices"),
               "row_count": ("count_distinct_product", "product_count", "count"),
               "product": ("item", "item_code", "product_code", "prod_cd"),
               "available": ("available_qty", "available_quantity"), "blocking_reason": ("reason",),
               "invoice_month": ("month",), "log_day": ("receipt_date", "receipt_day"),
               "previous_cases": ("prior_cases", "earlier_cases", "previous_period_cases", "prior_period_cases"),
               "recent_cases": ("current_cases", "current_period_cases", "recent_period_cases")}
    reviews = []
    for case in selected_cases(split, evidence.get("case_ids")):
        observed = evidence["results"][case["id"]]
        mapping = {}
        for field in case.get("fields", {}):
            names = {field, *aliases.get(field, ()), *(op + "_" + field for op in ("sum", "min", "max", "avg"))}
            normalized = {re.sub(r"[\s_-]+", "", n.casefold()) for n in names}
            for key in observed.get("columns", []):
                if re.sub(r"[\s_-]+", "", key.casefold()) in normalized:
                    mapping[field] = key
                    break
        comparison = compare(case, observed, mapping)
        contract = expected[case["id"]]
        finding = ""
        fallback = bool(case.get("allowed_fallback")) and observed.get("status") == case["allowed_fallback"]
        if comparison == "match" and "dataset" in contract and not fallback:
            route = contract["dataset"]
            intent = "database.query" if route == "relational" else "analysis." + route
            if observed.get("intent") != intent:
                finding = f"Expected {intent}, observed {observed.get('intent')}."
            for check in case.get("filter_checks", []):
                filters = (observed.get("plan") or {}).get("filters", [])
                if not any(f["field"] == check["field"] and f["op"] in check["ops"] and
                           cell(f["value"], "number") == Decimal(check["value"]) for f in filters):
                    finding = f"The required {check['field']} filter was missing or used a different bound."
                    break
            for predicate, notes in (("slow_candidate eq Y", ("人工确认", "for review")),
                                     ("deletion_candidate eq Y", ("人工确认", "Review before deleting"))):
                if predicate in contract.get("filters", []) and not any(n in observed["message"] for n in notes):
                    finding = "The candidate review note is missing."
            if case["id"] == "A02" and not all(n in observed["message"] for n in ("90", "20")):
                finding = "The default period or number of ranks is missing."
        if comparison == "match" and case.get("required_note_terms"):
            message = re.sub(r"[_-]+", " ", observed.get("message", "").casefold())
            if not all(t.casefold() in message for t in case["required_note_terms"]):
                finding = "The answer omitted the business report specified by the question bank."
        verdict = ("semantic_error" if finding else "correct") if comparison == "match" else comparison
        reviews.append(dict(id=case["id"], request_id=observed.get("request_id"), comparison=comparison,
                            verdict=verdict, finding=finding, mapping=mapping, accepted_fallback=fallback and not finding))
    atomic_json(folder / "review.json", dict(manifest_sha256=evidence["manifest_sha256"], results=reviews))
    print(f"{split}: {sum(r['verdict'] == 'correct' for r in reviews)}/{len(reviews)}", flush=True)


async def display_rows(turn):
    return await turn.evaluate("""article => {
        const table = article.querySelector('.assistant-message table');
        if (table) return Array.from(table.tBodies[0].rows, r => Array.from(r.cells, c => c.textContent));
        const list = article.querySelector('.assistant-message .answers');
        if (!list) return [];
        return Array.from(list.children, li => list.classList.contains('numbers')
            ? [li.textContent] : Array.from(li.querySelectorAll('strong'), node => node.textContent));
    }""")


def read_workbook(path: Path, *, row_limit=None) -> dict:
    """Read the downloaded business table and hash the same workbook bytes used to parse it."""
    from openpyxl import load_workbook
    from openpyxl.utils.exceptions import InvalidFileException

    try:
        payload = path.read_bytes()
        with BytesIO(payload) as stream, closing(load_workbook(stream, read_only=True, data_only=True)) as workbook:
            titles = [name for name in ("Results", "结果") if name in workbook.sheetnames]
            if len(titles) != 1:
                raise ValueError("Missing or ambiguous result sheet")
            values = workbook[titles[0]].values
            headers = next(values)
            if (not headers or any(not isinstance(h, str) or not h.strip() for h in headers)
                    or len(set(headers)) != len(headers)):
                raise ValueError("Invalid result headers")
            rows = []
            count = 0
            for count, row in enumerate(values, 1):
                if row_limit is None or count <= row_limit:
                    rows.append(dict(zip(headers, row, strict=True)))
            if row_limit is not None and count > row_limit:
                rows = []
            return dict(format="xlsx", row_count=count, rows=rows, sha256=hashlib.sha256(payload).hexdigest())
    except (OSError, BadZipFile, InvalidFileException, KeyError, StopIteration, ValueError, SyntaxError, EOFError):
        return {"error": "unreadable_workbook"}


def observation_for_review(case: dict, observed: dict, folder: Path, *, expected_sha256=None) -> dict:
    """Recover a completed export that the old sheet reader rejected, without changing its captured observation."""
    checked = observed.copy()
    captured = observed.get("download") or {}
    recover = captured.get("error") == "unreadable_workbook"
    captured_digest = captured.get("sha256")
    success = "error" not in captured and captured.get("format") == "xlsx"
    recorded_file = case.get("download") == "xlsx" and (recover or success)
    if not recorded_file and (expected_sha256 is not None or captured_digest is not None):
        raise ValueError(f"No recorded XLSX download for the attested workbook for {case['id']}.")
    if not recorded_file or (not recover and captured_digest is None and expected_sha256 is None):
        return checked
    actual = read_workbook(folder / (case["id"] + ".xlsx"))
    digest = actual.get("sha256")
    if any(value is not None and digest != value for value in (captured_digest, expected_sha256)):
        raise ValueError(f"Missing, unreadable or changed XLSX evidence for {case['id']}. Check the saved SHA-256.")
    if digest:
        checked["download"] = actual
    return checked


async def inspect_download(event, case, data, folder):
    if data.get("download") != case["download"] or not data.get("export_id"):
        return {"error": "no_file_offered"}
    try:
        download = await asyncio.wait_for(event, timeout=60)
    except TimeoutError:
        return {"error": "download_not_received"}
    fmt = Path(download.suggested_filename).suffix.lower().lstrip(".")
    if fmt != "xlsx" or fmt != case["download"] or await download.failure():
        return {"error": "unexpected_download"}
    if folder is None:
        path = await download.path()
    else:
        path = folder / (case["id"] + ".xlsx")
        await download.save_as(path)
    result = read_workbook(path, row_limit=50)
    if folder is None:
        result.pop("sha256", None)  # The temporary browser file is not retained for offline review.
    return result


async def ask(page, case, folder=None, model_profile=None):
    from playwright.async_api import expect

    before = await asyncio.to_thread(read_reference, case)
    began = utc()
    timer = monotonic()
    await page.locator("#question").fill(case["question"])
    download_event = asyncio.get_running_loop().create_future()
    if case.get("download"):
        def received(download):
            if not download_event.done():
                download_event.set_result(download)
        page.once("download", received)
    async with page.expect_response(lambda r: r.url == URL + "/api/ask" and r.request.method == "POST",
                                    timeout=720_000) as event:
        await page.locator("#submit").click()
    response = await event.value
    data = await response.json()
    posted = response.request.post_data_json
    if model_profile is not None and posted.get("model_profile") != model_profile:
        raise ValueError("The submitted model profile differs from the benchmark profile.")
    if posted["question"] != case["question"] or bool(posted.get("previous_question")) != bool(case.get("followup_to") or case.get("setup")):
        raise ValueError(f"Wrong conversation context for {case['id']}")
    turn = page.locator("#messages article.turn").last
    await expect(turn.locator(".bubble")).to_have_text(case["question"])
    await turn.locator(".answer-text").wait_for(timeout=15_000)
    message = await turn.locator(".answer-text").inner_text()
    shown = await display_rows(turn)
    answer_seconds = round(monotonic() - timer, 3)
    file = await inspect_download(download_event, case, data, folder) if case.get("download") else None
    after = await asyncio.to_thread(read_reference, case)
    rows = data.get("rows", [])
    keys = list(rows[0]) if rows else []
    description = await turn.locator("details dd").all_text_contents()
    rid = response.headers.get("x-request-id")
    seen_id = bool(rid) and (rid in description or rid in await turn.inner_text())
    if case.get("paged") and len(rows) > 50 and shown:
        next_page = turn.locator(".pagination button").last
        if await next_page.count():
            await next_page.click()
            shown.extend(await display_rows(turn))
    visible = rows[:len(shown)]
    formatted = await page.evaluate("""async ({data, rows, keys}) => {
        const {resultFormatter} = await import('/results.js');
        const format = resultFormatter(data);
        return rows.map(r => keys.map(k => String(format(k, r[k]))));
    }""", dict(data={k: data.get(k) for k in ("query_plan", "column_types")}, rows=visible, keys=keys))
    render_ok = (seen_id and (response.status != 200 or message == data.get("message"))
                 and len(shown) == min(len(rows), 100 if case.get("paged") else 50) and shown == formatted)
    # The frozen references all fit on a single UI page. Overlong or wide outputs already
    # fail on shape; keep their dimensions and plan without retaining accidental detail rows.
    safe_shape = (len(rows) <= (100 if case.get("paged") else 50)
                  and (case.get("origin") == case["id"] or len(keys) <= len(case.get("fields", {})) + 2))
    display = [dict(zip(keys, values, strict=True)) for values in shown] if safe_shape and render_ok else []
    full = []
    if case.get("paged") and data.get("next_cursor") and safe_shape and render_ok:
        full = await asyncio.to_thread(full_page_plan, data)
    return dict(id=case["id"], group=case["group"], question=case["question"], time=began,
                seconds=round(monotonic() - timer, 2), request_id=rid, http=response.status,
                status=data.get("status", "error"), target=data.get("target"), source=data.get("data_source"),
                render_ok=render_ok, message=message, columns=keys, web_row_count=len(rows),
                truncated=data.get("truncated", False), before=before, after=after, display_rows=display,
                full_rows=full, has_cursor=bool(data.get("next_cursor")),
                effective_question=data.get("effective_question"), previous_question=posted.get("previous_question"),
                intent=data.get("intent"), sources=data.get("sources"), parameters=data.get("parameters"),
                plan=data.get("query_plan"), definition=data.get("definition"),
                answer_seconds=answer_seconds, verification=data.get("verification"), download=file)


def selected_cases(split=None, case_ids=None):
    cases = [c for c in json.loads(MANIFEST.read_text(encoding="utf-8")) if split is None or c.get("split") == split]
    available = {c["id"] for c in cases}
    if not cases or len(available) != len(cases):
        raise ValueError("Empty question set or duplicate manifest IDs.")
    if case_ids is None:
        return cases
    if isinstance(case_ids, str):
        case_ids = [i.strip() for i in case_ids.split(",")]
    if not case_ids or not all(isinstance(i, str) and i for i in case_ids):
        raise ValueError("Provide a nonempty list of question IDs.")
    requested = set(case_ids)
    if len(requested) != len(case_ids) or not requested <= available:
        raise ValueError(f"Repeated or unknown question IDs in the selected manifest: {case_ids}")
    return [c for c in cases if c["id"] in requested]


def require_health(health, expected):
    if not isinstance(health, dict) or health.get("service") != "oms-rag":
        raise RuntimeError("8113 is unavailable")
    for key, value in expected.items():
        if value is not None and health.get(key) != value:
            raise RuntimeError(f"Unexpected {key} on 8113: expected {value}, observed {health.get(key)}.")


@contextmanager
def checkpoint_writer(out):
    # OS-owned locks release on process exit, including an interrupted collector.
    with (out / "observations.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise ValueError("Cannot acquire the exclusive benchmark checkpoint lock.") from error
        yield


async def run(out, model_profile=None, expect_agent=None, resume=False, split=None, *, expect_probes=None,
              expect_model=None, case_ids=None):
    if split is None and MANIFEST.name == "step12-product-live.json":
        split = "tune"
    cases = selected_cases(split, case_ids)
    expected_health = dict(agent=expect_agent, probes=expect_probes, model=expect_model)
    chains = {}
    for case in cases:
        if prior := case.get("followup_to"):
            if prior not in chains:
                raise ValueError(f"Include preceding case {prior} for follow-up {case['id']}.")
            chains[prior].append(case)
        else:
            chains[case["id"]] = [case]
    if os.name == "nt":
        from tools.windows_service import configure_dsns
        configure_dsns()
    identity = run_read_query("SELECT CAST(SERVERPROPERTY('ServerName') AS nvarchar(128)) server_name,"
                              "DB_NAME() db_name,USER_NAME() reader", [])[0][0]
    if (identity["server_name"].upper(), identity["db_name"], identity["reader"]) != (
            os.environ.get("OMS_RAG_EXPECTED_SERVER", "OMS-DEMO").upper(), "omsdata", "oms_rag_reader"):
        raise ValueError("Unexpected reference database or effective reader")
    out.mkdir(parents=True, exist_ok=resume)
    evidence = dict(started=utc(), url=URL, database=identity, manifest_sha256=manifest_fingerprint(split, case_ids),
                    results={}, in_flight={}, model_profile=model_profile, split=split)
    if case_ids is not None:
        evidence["case_ids"] = [c["id"] for c in cases]
    with checkpoint_writer(out):
        await _collect(out, cases, chains, evidence, expected_health, resume)


async def _collect(out, cases, chains, evidence, expected_health, resume):
    from playwright.async_api import async_playwright, expect

    checkpoint = out / "observations.json"
    print(f"Private evidence: {checkpoint}", flush=True)
    selected = [c["id"] for c in cases]
    split, model_profile = evidence["split"], evidence["model_profile"]
    prior_health = {}
    if resume:
        prior = json.loads(checkpoint.read_text(encoding="utf-8"))
        prior_health = prior.get("health", {})
        if ("finished" in prior or any(prior.get(k) != evidence.get(k) for k in
                ("url", "database", "manifest_sha256", "model_profile", "split", "case_ids"))
                or any(v is not None and prior_health.get(k) != v for k, v in expected_health.items())
                or not set(prior["results"]) <= set(selected)):
            raise ValueError("Cannot resume this benchmark checkpoint.")
        saved_ids = set(prior["results"])
        if "in_flight" in prior and not isinstance(prior["in_flight"], dict):
            raise ValueError("Invalid in-flight case journal in the checkpoint.")
        if prior.get("in_flight"):
            raise ValueError(f"Cannot replay unresolved in-flight cases. Reconcile their ask requests: {list(prior['in_flight'])}")
        if "in_flight" not in prior and saved_ids != set(selected):
            raise ValueError("Cannot resume a legacy partial checkpoint without its in-flight request history.")
        prior.setdefault("in_flight", {})
        for chain in chains.values():
            ids = {c["id"] for c in chain}
            if ids & saved_ids and not ids <= saved_ids:
                raise ValueError("Cannot resume a partially observed follow-up conversation.")
        evidence = prior
    if split or "case_ids" in evidence:
        atomic_json(out / "manifest.json", cases)
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(channel="msedge", headless=True)
        evidence["browser"] = f"Edge {browser.version}"
        probe = await browser.new_page()
        try:
            health = await probe.request.get(URL + "/health")
            if not health.ok:
                raise RuntimeError("8113 is unavailable")
            current_health = await health.json()
            require_health(current_health, expected_health)
            require_health(current_health, {k: prior_health[k] for k in expected_health if k in prior_health})
            evidence["health"] = current_health
        finally:
            await probe.close()
        atomic_json(checkpoint, evidence)
        # Avoid timing an interactive product query against another case's full-ledger oracle.
        limit = asyncio.Semaphore(1 if split else 2)
        async def run_chain(chain):
            if chain[0]["id"] in evidence["results"]:
                return
            async with limit:
                context = await browser.new_context(locale="zh-CN", timezone_id="America/New_York")
                try:
                    page = await context.new_page()
                    await page.goto(URL, wait_until="domcontentloaded")
                    if model_profile:
                        await page.select_option("#model-profile", model_profile)
                    for case in chain:
                        # Persist before the first possible setup or question POST. An
                        # interrupted browser cannot prove the server did not receive it.
                        evidence["in_flight"][case["id"]] = chain[0]["id"]
                        atomic_json(checkpoint, evidence)
                        try:
                            setup_ids = []
                            for setup in case.get("setup", []):
                                await page.locator("#question").fill(setup)
                                async with page.expect_response(lambda r: r.url == URL + "/api/ask" and r.request.method == "POST",
                                                                timeout=720_000) as event:
                                    await page.locator("#submit").click()
                                setup_response = await event.value
                                if (not setup_response.ok or (await setup_response.json()).get("status") != "answered"
                                        or (model_profile and setup_response.request.post_data_json.get("model_profile") != model_profile)):
                                    raise ValueError("The preceding turn did not return an answer on the selected model.")
                                setup_ids.append(setup_response.headers.get("x-request-id"))
                                await expect(page.locator("article.turn").last.locator(".answer-text")).to_be_visible()
                            row = await ask(page, case, out, model_profile)
                            if setup_ids:
                                row["setup_request_ids"] = setup_ids
                        except (ValueError, RuntimeError, TimeoutError) as error:
                            if not split:
                                raise
                            row = dict(id=case["id"], group=case["group"], harness_error=str(error)[:240],
                                       request_id=None, http=None, status="unverified", web_row_count=0, render_ok=False,
                                       seconds=None)
                        evidence["results"][case["id"]] = row
                        del evidence["in_flight"][case["id"]]
                        atomic_json(checkpoint, evidence)
                        print(f"{len(evidence['results'])}/{len(cases)} {case['id']} HTTP {row['http']} "
                              f"{row['status']} rows={row['web_row_count']} ui={row['render_ok']} {row['seconds']}s", flush=True)
                finally:
                    await context.close()
        try:
            await asyncio.gather(*(run_chain(chain) for chain in chains.values()))
        finally:
            await browser.close()
    evidence["finished"] = utc()
    atomic_json(out / "observations.json", evidence)
    if split and MANIFEST.name == "step12-product-live.json":
        grade_product_run(evidence, out)


# These names identify columns from the public UI, independently of the reference values.
# Several datasets use row_count for different business counts, so it stays ambiguous.
COLUMN_ALIASES = {
    "day": ("date", "order_day", "invoice_day", "payment_day", "order_date", "invoice_date", "payment_date", "日期", "下单日"),
    "method": ("ship_desc", "ship_method", "shipping_method", "发货方式"),
    "orders": ("order_count", "distinct_orders", "count_distinct_order_no", "订单数", "订单张数"),
    "customers": ("customer_count", "distinct_customers", "count_distinct_customer", "不同客户编号数", "客户数"),
    "headers": ("header_count", "order_header_count", "表头数", "采购单头数"),
    "amount": ("total_amount", "sum_order_amount", "订单金额合计"),
    "currency": ("original_currency", "币种", "原币"),
    "items": ("item_count", "product_count", "count_distinct_product", "distinct_items", "货号数", "不同货号数"),
    "lines": ("line_count", "receipt_lines", "流水行数", "行数"),
    "dozens": ("sum_logged_qty", "total_dozens", "实收打数"),
    "purchases": ("purchase_count", "po_count", "distinct_pos", "采购单数"),
    "type": ("item_type", "product_type", "商品类型", "货品类型"),
    "vendors": ("vendor_count", "count_distinct_vendor", "distinct_vendors", "供应商数"),
    "bank": ("bank_id", "bank_no", "银行号", "银行编号"),
    "deposits": ("deposit_count", "distinct_deposits", "存款单数"),
    "checks": ("check_count", "支票笔数"),
    "payments": ("payment_count", "付款笔数"),
    "class_code": ("product_class", "商品类别", "类别代码"),
    "warehouse": ("warehouse_id", "warehouse_no", "whs_num", "仓号", "仓库"),
    "batches": ("batch_count", "distinct_batches", "批次数"),
    "invoices": ("invoice_count", "count_distinct_invoice_no", "发票数"),
    "balance": ("sum_invoice_balance", "total_balance", "余额合计"),
    "unit": ("unit_name", "单位", "单位名称"),
    "received": ("sum_logged_qty", "received_qty", "实收量"),
    "status": ("order_status", "状态"),
    "state": ("state_code", "州"),
    "records": ("record_count", "记录数"),
    "location": ("inventory_location", "库位"),
    "item": ("product", "item_code", "product_code", "prod_cd", "货号"),
    "codes": ("barcode_count", "不同条码数"),
    "freight": ("sum_freight", "运费合计"),
    "vendor": ("vendor_id", "供应商", "供应商编号"),
    "days": ("day_count", "distinct_days", "日期数"),
    "highest": ("max_order_amount", "highest_amount", "最高金额"),
    "lowest": ("min_order_amount", "lowest_amount", "最低金额"),
}


def column_key(name):
    return re.sub(r"[\s_-]+", "", name.casefold())


def projected_deposit_measure(plan, source, aggregate):
    """Follow one bank column and its required aggregate through raw stage projections."""
    table = "dbo.bnk_dpst"
    fields = {table: {source.upper(): "none"}}
    for index, step in enumerate([*plan.get("stages", []), plan], 1):
        projected = {}
        outputs = step.get("outputs", [])
        for out in outputs:
            field = out.get("field", "")
            operation = out.get("aggregate")
            if (not isinstance(field, str) or out.get("math", "none") != "none" or out.get("text_mode", "raw") != "raw"
                    or out.get("calendar", "none") != "none"):
                continue
            if field == "*" or field.endswith(".*"):
                origin = step.get("base") if field == "*" else field[:-2]
                if operation == "none":
                    # compile_select qualifies expanded names only for mixed projections.
                    for name, prior in fields.get(origin, {}).items():
                        projected[name if len(outputs) == 1 else f"{origin}.{name}"] = prior
                continue
            label = out.get("label")
            if not isinstance(label, str) or not label:
                continue
            if field.casefold() == f"{table}.{source}":
                prior = "none"
            else:
                stage, _, name = field.partition(".")
                prior = fields.get(stage, {}).get(name)
            if prior is not None and operation == "none":
                projected[label] = prior
            elif prior == "none" and operation == aggregate:
                projected[label] = aggregate
        fields[f"step{index}"] = projected
    return {name for name, operation in projected.items() if operation == aggregate}


def deposit_count_labels(case, observed):
    # The frozen bank queries share the reference alias "checks" for different
    # measures. E16 references cash in a filter as well as checks in its projection.
    measure = re.search(r"\b(sum|max)\(\s*(?:\w+\.)?(num_cash|num_chk)\s*\)\s+(?:as\s+)?checks\b",
                        case.get("sql", ""), re.I)
    if not measure:
        return None
    aggregate, source = (part.lower() for part in measure.groups())
    names = {("num_cash", "sum"): ("现金笔数", "现金笔数合计", "现金总笔数", "cash_count", "total_cash_count"),
             ("num_chk", "sum"): ("支票笔数", "支票笔数合计", "支票总笔数", "check_count", "total_checks", "checks"),
             ("num_chk", "max"): ("支票笔数", "最高支票笔数", "最大支票笔数", "max_check_count", "max_checks", "checks")}
    known = {column_key(n) for n in names.get((source, aggregate), ())}
    opposite = ("支票", "check", "cheque", "numchk") if source == "num_cash" else ("现金", "cash")
    wrong_aggregate = ("最高", "最大", "max") if aggregate == "sum" else ("合计", "总", "total", "sum")
    plan = observed.get("plan") or {}
    proven = projected_deposit_measure(plan, source, aggregate) if plan.get("outputs") else None
    matches = []
    for col in observed.get("columns", []):
        key = column_key(col)
        compatible = col in proven if proven is not None else key in known
        if not compatible:
            continue
        # The reference alias "checks" is reused for D15 cash. Accept that
        # literal only when the physical plan establishes the requested measure.
        reference_alias = proven is not None and col.rsplit(".", 1)[-1].casefold() == "checks"
        if (not reference_alias and any(term in key for term in opposite)) or any(term in key for term in wrong_aggregate):
            continue
        matches.append(col)
    return matches


def propose_mapping(case, observed):
    fields = case.get("fields", {})
    columns = observed.get("columns", [])
    mapping = {}
    bank_labels = deposit_count_labels(case, observed) if "checks" in fields else None
    scoped = {"checks"} if bank_labels is not None else set()
    if bank_labels and len(bank_labels) == 1:
        mapping["checks"] = bank_labels[0]
    for aliases in (False, True):
        candidates = {}
        for field in fields.keys() - mapping.keys() - scoped:
            names = COLUMN_ALIASES.get(field, ()) if aliases else (field,)
            keys = {column_key(n) for n in names}
            candidates[field] = [c for c in columns if c not in mapping.values() and column_key(c) in keys]
        frequency = Counter(c for matches in candidates.values() for c in matches)
        mapping.update({field: cols[0] for field, cols in candidates.items() if len(cols) == 1 and frequency[cols[0]] == 1})
    missing = [f for f in fields if f not in mapping]
    spare = [c for c in columns if c not in mapping.values()]
    positional = []
    if len(missing) == len(spare) == 1 and missing[0] not in scoped:
        # One unlabelled column is unambiguous by position after named columns
        # are assigned. Never permute unknown columns to reproduce gold values.
        field, col = missing[0], spare[0]
        other_names = {column_key(n) for f, aliases in COLUMN_ALIASES.items() if f != field for n in (f, *aliases)}
        if column_key(col) not in other_names:
            mapping[field] = col
            positional.append(field)
    return {f: mapping[f] for f in fields if f in mapping}, positional


def audit_counts(paths, request_ids):
    counts = {}
    files = set()
    for path in map(Path, paths):
        # The Windows service uses RotatingFileHandler (requests.jsonl.1, .2, ...).
        family = [p for p in path.parent.glob(path.name + ".*") if p.name[len(path.name) + 1:].isdecimal()]
        if path.is_file():
            family.append(path)
        if not family:
            raise ValueError(f"Audit log not found: {path}")
        files.update(p.resolve() for p in family)
    for path in sorted(files):
        with path.open(encoding="utf-8-sig") as stream:
            for num, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                except ValueError as error:
                    raise ValueError(f"Invalid audit JSON at {path}:{num}") from error
                if not isinstance(event, dict):
                    raise ValueError(f"Invalid audit record at {path}:{num}")
                rid = event.get("id")
                if event.get("operation") != "ask" or rid not in request_ids:
                    continue
                values = (event.get("model_calls"), event.get("probes", 0))
                if any(type(v) is not int or v < 0 for v in values):
                    raise ValueError(f"Missing or invalid audit counts for ask {rid} at {path}:{num}")
                if rid in counts and counts[rid] != values:
                    raise ValueError(f"Conflicting audit counts for ask {rid}")
                counts[rid] = values
    missing = request_ids - counts.keys()
    if missing:
        raise ValueError(f"No ask audit entry for: {', '.join(sorted(missing))}")
    return counts


def verify(observations, review, audits=(), *, case_ids=None, expected_health=None):
    raw = json.loads(observations.read_text(encoding="utf-8"))
    split, sampled = raw.get("split"), raw.get("case_ids")
    cases = selected_cases(split, sampled)
    selected = [c["id"] for c in cases]
    if case_ids is not None and [c["id"] for c in selected_cases(split, case_ids)] != selected:
        raise ValueError("Requested question IDs differ from the saved observation set.")
    if expected_health:
        require_health(raw.get("health"), expected_health)
    fingerprint = manifest_fingerprint(split, sampled)
    if raw["manifest_sha256"] != fingerprint:
        raise ValueError("Evidence and review must refer to the frozen question set.")
    if set(raw["results"]) != set(selected):
        raise ValueError("Missing or duplicate case evidence")
    existing = review.is_file()
    reviewed = json.loads(review.read_text(encoding="utf-8")) if existing else {"manifest_sha256": fingerprint, "results": []}
    if reviewed["manifest_sha256"] != fingerprint:
        raise ValueError("Evidence and review must refer to the frozen question set.")
    verdicts = {r["id"]: r for r in reviewed["results"]}
    if existing and (set(verdicts) != set(selected) or len(verdicts) != len(reviewed["results"])):
        raise ValueError("Missing or duplicate case review")
    if isinstance(audits, (str, Path)):
        audits = [audits]
    usage = {}
    if audits:
        requests = [raw["results"][i].get("request_id") for i in selected]
        if any(not isinstance(rid, str) or not rid.strip() for rid in requests) or len(set(requests)) != len(requests):
            raise ValueError("Missing or reused ask request ID in the observations.")
        usage = audit_counts(audits, set(requests))
    counts = Counter()
    added_attestation = False
    for case in cases:
        expected_digest = verdicts[case["id"]].get("download_sha256") if existing else None
        observed = observation_for_review(case, raw["results"][case["id"]], observations.parent, expected_sha256=expected_digest)
        if observed.get("id", case["id"]) != case["id"]:
            raise ValueError(f"Observation ID mismatch for {case['id']}")
        if existing:
            saved = verdicts[case["id"]]
            comparison = compare(case, observed, saved["mapping"])
        else:
            mapping, positional = propose_mapping(case, observed)
            comparison = compare(case, observed, mapping)
            saved = dict(id=case["id"], request_id=observed.get("request_id"), mapping=mapping, comparison=comparison,
                         verdict="correct" if comparison == "match" else comparison, finding="")
            if positional:
                saved["positional_fields"] = positional
            reviewed["results"].append(saved)
        verdict = saved["verdict"]
        if comparison != saved["comparison"] or saved["request_id"] != observed["request_id"]:
            raise ValueError(f"Evidence mismatch for {case['id']}")
        if ((verdict == "correct" and comparison != "match")
                or (verdict == "semantic_error" and (comparison != "match" or not saved["finding"]))
                or (verdict not in {"correct", "semantic_error"} and verdict != comparison)):
            raise ValueError(f"Invalid verdict for {case['id']}")
        counts[verdict] += 1
        digest = (observed.get("download") or {}).get("sha256")
        if digest and expected_digest is None:
            saved["download_sha256"] = digest
            added_attestation = True
        if not existing or audits:
            saved["seconds"] = observed.get("answer_seconds")
            saved["model_calls"], saved["probes"] = usage.get(saved["request_id"], (None, None))
    if not existing or audits:
        reviewed.update({k: raw[k] for k in ("url", "database", "browser", "health", "model_profile", "split",
                                             "started", "finished") if k in raw})
        profile = raw.get("model_profile")
        effective = (f"{profile}/{reviewed.get('effort') or WEB_MODELS[profile]}" if profile in WEB_MODELS
                     else raw.get("health", {}).get("model"))
        reviewed.update(case_ids=selected, effective_model=effective, correct=counts["correct"], outcomes=dict(counts))
        if audits:
            reviewed["model_calls"] = sum(v[0] for v in usage.values())
            reviewed["probes"] = sum(v[1] for v in usage.values())
    if not existing or audits or added_attestation:
        review.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(review, reviewed)
    return dict(counts)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=MANIFEST, help="Frozen questions and independent SQL")
    parser.add_argument("--model-profile", choices=WEB_MODELS, help="Select this model in each Edge conversation")
    parser.add_argument("--split", choices=("tune", "holdout"))
    parser.add_argument("--cases", metavar="ID,ID", help="Run or verify this sample in frozen manifest order")
    parser.add_argument("--expect-agent", choices=("off", "checks", "full"), help="Require this mode on /health")
    parser.add_argument("--expect-probes", choices=("off", "on"), help="Require this probe setting on /health")
    parser.add_argument("--expect-model", metavar="MODEL/EFFORT", help="Require this service default on /health")
    parser.add_argument("--resume", action="store_true", help="Continue unobserved cases from an unfinished checkpoint")
    parser.add_argument("--verify", type=Path, metavar="OBSERVATIONS", help="Recheck saved UI and SQL results offline")
    parser.add_argument("--audit", action="append", type=Path, default=[], metavar="LOG",
                        help="Match ask IDs in this audit and its rotations when verifying (repeatable)")
    parser.add_argument("--review", type=Path, default=ROOT / "eval/live-business-2026-11-25-results.json")
    parser.add_argument("--output", type=Path, default=Path(os.environ["LOCALAPPDATA"]) / "OMS-RAG" / "benchmarks"
                        / ("business-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")))
    args = parser.parse_args()
    MANIFEST = args.manifest
    if args.verify:
        expected_health = {k: v for k, v in dict(agent=args.expect_agent, probes=args.expect_probes,
                                                  model=args.expect_model).items() if v is not None}
        print(verify(args.verify, args.review, args.audit, case_ids=args.cases, expected_health=expected_health), flush=True)
    else:
        if args.audit:
            parser.error("--audit requires --verify")
        asyncio.run(run(args.output, args.model_profile, args.expect_agent, args.resume, args.split,
                        expect_probes=args.expect_probes, expect_model=args.expect_model, case_ids=args.cases))
