"""Small read-only previews for the planning model."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date
from itertools import islice
import os
import sqlite3
from time import monotonic

from .__main__ import json_scalar
from .chatgpt import PROBE_SECONDS, Tool
from .explore import SCHEMA, execute_analysis, validate_dataset_fields
from .relational import SCHEMA as RELATIONAL_SCHEMA
from .relational import QUERY_FIELDS, array, enum, execute_relational, obj
from .sqlserver import MissingReadConnection, is_query_rejection


PROBE_ROWS = 20
PROBE_COLUMNS = 12
TEXT_CHARS = 120
_question_budget = ContextVar("question_probe_budget", default=None)


def enabled() -> bool:
    value = os.environ.get("OMS_RAG_PROBES", "off")
    if value not in ("off", "on"):
        raise ValueError("OMS_RAG_PROBES must be off or on.")
    return value == "on"


def question_budget():
    return _question_budget.get() or ([], monotonic() + PROBE_SECONDS)


@contextmanager
def question_scope(target):
    """Share one trace and deadline across all planning rounds for a question."""
    if not enabled() or target == "preview":
        yield None
        return
    budget = question_budget()
    token = _question_budget.set(budget)
    try:
        yield budget
    finally:
        _question_budget.reset(token)


def _cell(value):
    if value is not None and not isinstance(value, (str, int, float)):
        value = json_scalar(value)
    if isinstance(value, str) and len(value) > TEXT_CHARS:
        return value[:TEXT_CHARS] + "…"
    return value


def bounded(rows: list[dict], truncated: bool) -> dict:
    columns = list(islice(rows[0], PROBE_COLUMNS)) if rows else []
    preview = [{col: _cell(row.get(col)) for col in columns} for row in rows[:PROBE_ROWS]]
    return dict(columns=columns, rows=preview, row_count=len(rows), truncated=truncated or len(rows) > PROBE_ROWS)


def _probe_tool(name, description, parameters, execute):
    def run(arguments):
        try:
            if arguments.keys() != parameters["properties"].keys():
                raise ValueError("Supply exactly the listed probe parameters.")
            limit = arguments["limit"]
            if type(limit) is not int:
                raise ValueError("Probe limit must be an integer.")
            result = execute(dict(arguments, limit=max(1, min(PROBE_ROWS, limit))))
            return bounded(result["rows"], result["truncated"])
        except MissingReadConnection:
            raise
        except (ValueError, KeyError, TypeError, ArithmeticError, sqlite3.Error) as error:
            return {"error": str(error)[:220]}
        except RuntimeError as error:
            if not is_query_rejection(error):
                raise
            return {"error": "SQL Server rejected this probe. Recheck the field types and grouping."}

    return Tool(name, description, parameters, run)


def dataset_tool(question: str, target: str, datasets: dict, today: date) -> Tool:
    fields = {name: SCHEMA["properties"][name] for name in ("groups", "metrics", "filters", "sort", "limit")}
    parameters = obj(dataset=enum(*datasets), **fields)

    def execute(plan):
        validate_dataset_fields(plan, datasets)
        return execute_analysis(plan, question, target, None, page_only=True, today=today, page_size=PROBE_ROWS)

    return _probe_tool("probe_dataset", "Preview up to 20 rows from a reviewed dataset. "
                       "Use the listed dimensions and measures to inspect stored values or counts.", parameters, execute)


def table_tool(question: str, target: str, catalog: dict, names: list[str]) -> Tool:
    # A probe previews the explicit fields as written. Workflow identity policy belongs
    # to the final business plan, whose preparation applies that policy before execution.
    fields = {k: v for k, v in RELATIONAL_SCHEMA["properties"].items()
              if k not in {"status", "message", "document_identity"}}
    fields["stages"] = array(obj(**{k: v for k, v in QUERY_FIELDS.items() if k != "document_identity"}))

    def execute(plan):
        for step in [*plan["stages"], plan]:
            if any(len(item["label"]) > TEXT_CHARS for item in step["outputs"]):
                raise ValueError(f"Probe output labels must be at most {TEXT_CHARS} characters.")
        selected = {name: catalog[name] for name in names}
        return execute_relational(dict(plan, status="ready", message="probe"), selected, target, None)

    return _probe_tool("probe_tables", "Preview up to 20 rows from the selected tables. "
                       "Use their listed columns to inspect stored values, joins or counts.", obj(**fields), execute)
