"""Match independent reference fields to one consistent set of software output columns."""
from collections import Counter

from tools.benchmark_live_business import cell, propose_mapping


def _mapping(fields, expected, got, *, ordered=False):
    if len(expected) != len(got) or len(fields) > 8:
        return None
    if not expected:
        return {}
    columns = [c for c in got[0] if all(c in row for row in got)]
    if len(columns) < len(fields):
        return None
    match = tuple if ordered else Counter
    expected_values = {f: tuple(cell(r[f], kind) for r in expected) for f, kind in fields.items()}
    values, options = {}, {}
    for field, kind in fields.items():
        target = match(expected_values[field])
        options[field] = []
        for col in columns:
            if (col, kind) not in values:
                try:
                    values[col, kind] = tuple(cell(r[col], kind) for r in got)
                except (ValueError, ArithmeticError):
                    values[col, kind] = None
            actual = values[col, kind]
            if actual is not None and match(actual) == target:
                options[field].append(col)
        if not options[field]:
            return None
    # Checking each partial row also prunes columns with identical marginal counts
    # but incorrect associations (e.g. right sales amounts attached to wrong dates).
    order = sorted(fields, key=lambda f: len(options[f]))
    expected_prefix = [match(zip(*(expected_values[f] for f in order[:i]))) for i in range(1, len(order) + 1)]

    def search(mapping, chosen_values):
        index = len(mapping)
        if index == len(order):
            return {f: mapping[f] for f in fields}
        field = order[index]
        for col in options[field]:
            if col in mapping.values():
                continue
            candidate = [*chosen_values, values[col, fields[field]]]
            if match(zip(*candidate)) == expected_prefix[index]:
                result = search({**mapping, field: col}, candidate)
                if result is not None:
                    return result
        return None

    return search({}, [])


def auto_mapping(fields, expected, got):
    return _mapping(fields, expected, got)


def grade(case, result, expected, full_rows):
    if case["expect"] != "answer":
        return ("match" if result.get("status") == case["expect"] else "wrong_status"), None
    if result.get("status") != "answered" or "rows" not in result:
        return "no_answer", None
    rows = result["rows"]
    if result.get("truncated"):
        if full_rows is None or len(full_rows) <= len(rows):
            return "wrong_rows", None
        rows = full_rows
    if len(rows) != len(expected):
        return "wrong_rows", None
    fields = case["fields"]
    if case["ordered"]:
        ordered = _mapping(fields, expected, rows, ordered=True)
        if ordered is not None:
            return "match", ordered
    mapping = auto_mapping(fields, expected, rows)
    if mapping is not None:
        return ("wrong_order" if case["ordered"] else "match"), mapping
    # Known labels identify incorrect values without inventing a match. When
    # separate column marginals match but complete rows do not, values are wrong too.
    columns = [c for c in rows[0] if all(c in row for row in rows)]
    labels, _ = propose_mapping(case, {"columns": columns})
    if len(labels) == len(fields) or (
        len(columns) >= len(fields) and all(any(auto_mapping({f: kind}, expected, [{c: r[c]} for r in rows])
                                             is not None for c in columns) for f, kind in fields.items())
    ):
        return "wrong_values", None
    return "wrong_fields", None


def score(case, result, expected, full_rows=None):
    return grade(case, result, expected, full_rows)[0]
