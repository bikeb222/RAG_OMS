"""Inventory of deterministic question wording, with explicit rule kinds and owners.

Callbacks only inspect wording or construct a fixed plan. They never query a database
or call a model. Plan-dependent business guards retain their plan checks in their owner.
"""
import ast
from collections.abc import Callable
from datetime import date
from pathlib import Path

from . import business_scope as scope
from .catalog import metadata_intent
from .checks import date_breakdown_requested
from .transaction_reports import transaction_count


FLAG_NAMES = ("stored", "exact_names", "blank_status", "zero_empty",
              "preserve_currency")

# The owners, rather than explore's re-exports, are authoritative for these factories.
FIXED_FACTORIES = {"transaction_count": transaction_count}

_WORDING = {name: getattr(scope, name) for name in (
    "regular_invoices", "stock_locations", "other_activity_warehouse", "deletion_intent",
    "unqualified_slow_intent", "native_invoice_wording", "snapshot_value_profile",
    "preserve_payment_nulls", "sales_unit_grain",
    "document_regular_invoices", "positive_invoice_lines",
    "same_vendor_match", "warehouse_ledger_population",
    "received_purchase_lines", "cancelled_purchase_lines",
    "exclude_blank_order_skus",
    "nonblank_categories", "supplier_id_only", "round_payment_zero",
    "unrestricted_current_orders", "regular_invoice_type", "valid_transaction_date",
    "preserve_currency_spelling", "available_quantity_wording", "blank_invoice_currency_as_usd",
)}
_WORDING.update(keep_order_line_grain=scope.keep_order_line_wording,
                round_each_payment=scope.round_each_payment_wording)
WORDING_FUNCTIONS = tuple(dict.fromkeys(fn.__name__ for fn in _WORDING.values()))

RULES: dict[str, Callable[[str, date], bool]] = {
    name: (lambda q, today, fn=fn: bool(fn(q, today))) for name, fn in FIXED_FACTORIES.items()}
RULES["reporting_tables"] = lambda q, today: bool(scope.reporting_tables(q))
RULES.update({name: (lambda q, today, key=name: scope.question_flags(q)[key]) for name in FLAG_NAMES})
RULES.update({name: (lambda q, today, fn=fn: bool(fn(q))) for name, fn in _WORDING.items()})
RULES["metadata_intent"] = lambda q, today: metadata_intent(q)
RULES["date_breakdown_requested"] = lambda q, today: date_breakdown_requested(q)
RULE_KINDS = {name: ("fixed_plan" if name in FIXED_FACTORIES else
                     "table_hint" if name == "reporting_tables" else "flag") for name in RULES}

# One source function can provide several independently audited flags.
RULE_SOURCES = {name: "business_scope.question_flags" for name in FLAG_NAMES}
RULE_SOURCES.update({name: f"business_scope.{fn.__name__}" for name, fn in _WORDING.items()})
RULE_SOURCES["metadata_intent"] = "catalog.metadata_intent"
RULE_SOURCES["date_breakdown_requested"] = "checks.date_breakdown_requested"
RULE_SOURCES.update(transaction_count="transaction_reports.transaction_count",
                    reporting_tables="business_scope.reporting_tables")

REGEX_EXEMPTIONS = {
    "business_scope.positive_transaction_bound": {
        "reason": "Matches an ISO date in a plan condition value, after checking TRS_DT and the bound operator; no question input.",
        "covered_by": (),
    },
    "transaction_reports.receipt_request": {
        "reason": "Parses every required slot and unsupported dimension of the receipt record family; only transaction_count consumes it.",
        "covered_by": ("transaction_reports.transaction_count",),
    },
}


def _imports(tree):
    names = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            prefix = node.module or ""
            if prefix.startswith("oms_rag."):
                prefix = prefix[len("oms_rag."):]
            for alias in node.names:
                if alias.name == "*":
                    # Resolve known exempt helpers conservatively; __all__ may also
                    # export private names. A star import must not conceal a caller.
                    for qualified in REGEX_EXEMPTIONS:
                        owner, symbol = qualified.rsplit(".", 1)
                        if owner == prefix:
                            names[symbol] = qualified
                else:
                    names[alias.asname or alias.name] = f"{prefix}.{alias.name}".strip(".")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                key = alias.asname or alias.name.split(".")[0]
                names[key] = alias.name if alias.asname else key
    return names


def _call_name(node, module, imported):
    if isinstance(node, ast.Name):
        return imported.get(node.id, f"{module}.{node.id}")
    if isinstance(node, ast.Attribute):
        parent = _call_name(node.value, module, imported)
        return f"{parent}.{node.attr}" if parent else None
    return None


def _direct_call_in_body(node, top, parents):
    """A first-class or nested-scope reference is not covered by the parent's route."""
    parent = parents.get(node)
    if not isinstance(parent, ast.Call) or parent.func is not node:
        return False
    branch = parent
    while parents.get(branch) is not top:
        branch = parents.get(branch)
        if branch is None or isinstance(branch, (ast.FunctionDef, ast.AsyncFunctionDef,
                                                ast.Lambda, ast.ClassDef, ast.GeneratorExp)):
            return False
    return isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)) and branch in top.body


def unregistered_regex_functions(sources=None):
    """Scan the two audited rule modules, including compiled-pattern methods.

    Exempt builders must only be direct callees in their registered parent's body.
    Escaping references and other callers revoke that exemption. ``sources`` permits
    small source-only regression tests.
    """
    if sources is None:
        sources = {p.stem: p.read_text(encoding="utf-8-sig") for p in Path(__file__).parent.glob("*.py")}
    trees = {name: ast.parse(source) for name, source in sources.items()}
    callers = {}
    escaped = set()
    candidates = set()
    for module, tree in trees.items():
        imported = _imports(tree)
        for top in tree.body:
            function = isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef))
            owner = f"{module}.{top.name}" if function else f"{module}.<module>"
            local_imported = dict(imported)
            local_imported.update(_imports(ast.Module(body=[n for n in ast.walk(top)
                if isinstance(n, (ast.Import, ast.ImportFrom))], type_ignores=[])))
            parents = {child: parent for parent in ast.walk(top) for child in ast.iter_child_nodes(parent)}
            for node in ast.walk(top):
                if isinstance(node, (ast.Name, ast.Attribute)):
                    name = _call_name(node, module, local_imported)
                    name = name.removeprefix("oms_rag.") if name else None
                    if name in REGEX_EXEMPTIONS:
                        callers.setdefault(name, set()).add(owner)
                        if not _direct_call_in_body(node, top, parents):
                            escaped.add(name)
            for call in (node for node in ast.walk(top) if isinstance(node, ast.Call)):
                name = _call_name(call.func, module, local_imported)
                name = name.removeprefix("oms_rag.") if name else None
                callers.setdefault(name, set()).add(owner)
                regex_call = ((isinstance(call.func, ast.Attribute)
                               and call.func.attr in {"search", "match", "fullmatch"})
                              or name in {"re.search", "re.match", "re.fullmatch"})
                if function and module in {"transaction_reports", "business_scope"} and regex_call:
                    candidates.add(owner)
    registered = {source for name, source in RULE_SOURCES.items() if name in RULES}
    missing = []
    for name in sorted(candidates - registered):
        exemption = REGEX_EXEMPTIONS.get(name)
        if not exemption or not exemption.get("reason"):
            missing.append(name)
        elif exemption["covered_by"]:
            parents = set(exemption["covered_by"])
            if name in escaped or not parents <= registered or callers.get(name, set()) != parents:
                missing.append(name)
    return missing
