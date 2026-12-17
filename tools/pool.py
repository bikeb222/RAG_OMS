"""Validate, verify and partition OMS business questions without calling a model."""
import argparse
from collections import Counter
from contextlib import contextmanager, ExitStack, redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta
from decimal import Decimal, DecimalException
import hashlib
from html import escape
import json
import logging
import math
import os
from pathlib import Path
import random
import re
import sys
import time
import unicodedata
from tempfile import NamedTemporaryFile

ROOT = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from oms_rag import catalog
from oms_rag.sales import EPOCH, business_today
from oms_rag.sqlserver import REFERENCE_ROW_LIMIT, run_read_query
from tools.benchmark_live_business import tuples, utc

POOL_DIR = ROOT / "eval" / "pool"
DEFAULT_TUNE = POOL_DIR / "tune.jsonl"
TAXONOMY = json.loads((POOL_DIR / "taxonomy.json").read_text(encoding="utf-8"))
FIELD_TYPES = {"number", "cents", "date", "month", "text", "text-blank"}
REQUIRED = set("id split domain kind time lang style expect question definition fields ordered "
               "sql_a sql_b difference params source status verified_at result_sha256".split())
FORBIDDEN = re.compile(r";|\b(?:insert|update|delete|merge|exec(?:ute)?|create|alter|drop|into)\b", re.I)
# The tokenizer keeps quoted strings/identifiers intact, including their escapes. Only
# top-level tokens can end a projected column; AS inside a CAST, CTE or subquery cannot.
TOKENS = re.compile(r"--[^\r\n]*|/\*.*?\*/|'(?:''|[^'])*'|\[(?:\]\]|[^\]])*\]|"
                    r'"(?:""|[^"])*"|\w+|[^\s]', re.S)
END_PROJECTION = {"from", "where", "group", "having", "order", "union", "intersect",
                  "except", "option", "for"}
ALIASES = re.compile(r'^(?:[^\W\d]\w*|\[(?:\]\]|[^\]])+\]|"(?:""|[^"])+")$')


def load(path):
    cases = []
    with Path(path).open(encoding="utf-8-sig") as stream:
        for number, line in enumerate(stream, 1):
            if line.strip():
                try:
                    cases.append(json.loads(line))
                except ValueError as error:
                    raise ValueError(f"{path}, line {number}: invalid JSON") from error
    return cases


def holdout_path():
    base = os.getenv("LOCALAPPDATA") or os.getenv("XDG_DATA_HOME") or Path.home() / ".local/share"
    return Path(base) / "OMS-RAG-Public" / "pool" / "holdout.jsonl"


def sealed_paths():
    private = holdout_path()
    return {"holdout": private, "paraphrases": private.with_name("paraphrases.jsonl")}


def _same_path(left, right):
    left, right = Path(left).resolve(), Path(right).resolve()
    return left == right or (left.exists() and right.exists() and left.samefile(right))


def is_sealed(path):
    return any(_same_path(path, private) for private in sealed_paths().values())


def is_holdout(path):
    """Compatibility alias: every configured sealed corpus is private."""
    return is_sealed(path)


def sealed_name(path):
    """Accept configured locations, rejecting hardlink aliases used as alternative inputs."""
    candidate = Path(path).resolve()
    for name, private in sealed_paths().items():
        if candidate == private.resolve():
            return name
    raise ValueError("Use a configured private sealed pool path.")


def sealed_manifest_path(name):
    if name not in sealed_paths():
        raise ValueError("Unknown sealed pool.")
    return POOL_DIR / f"{name}.manifest.json"


def _sealed_output(path):
    return is_sealed(path) or any(_same_path(path, sealed_manifest_path(name)) for name in sealed_paths())


def _jsonl_bytes(cases):
    return "".join(json.dumps(c, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n"
                   for c in cases).encode()


def _replace_bytes(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.pool-write.",
                                suffix=".tmp", delete=False) as stream:
            temp = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        # Windows can briefly deny replacement while another process is reading the last checkpoint.
        for attempt in range(7):
            try:
                temp.replace(path)
                break
            except PermissionError as error:
                if getattr(error, "winerror", None) not in (5, 32, 33) or attempt == 6:
                    raise
                time.sleep(min(0.04 * 2**attempt, 0.4))
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def atomic_write(path, data):
    """Atomically replace a public output, reserving sealed files and their manifests."""
    if _sealed_output(path):
        raise ValueError("use a sealed publishing operation for the private pool and its manifest")
    _replace_bytes(path, data)


def write_jsonl(path, cases):
    cases = list(cases)
    if any(case.get("split") == "holdout" for case in cases):
        raise ValueError("use split to publish a holdout")
    if not Path(path).resolve().is_relative_to(holdout_path().resolve().parent):
        cases = [_public_answer(c) for c in cases]
    atomic_write(path, _jsonl_bytes(cases))


@contextmanager
def pool_lock(path):
    """Lock a read/modify/write operation across processes without dirtying the checkout."""
    key = os.path.normcase(str(Path(path).resolve())).encode()
    lockfile = holdout_path().parent / "locks" / (hashlib.sha256(key).hexdigest() + ".lock")
    lockfile.parent.mkdir(parents=True, exist_ok=True)
    with lockfile.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        # Closing the file releases the lock on both platforms, including on process exit.
        yield


@contextmanager
def _locked_paths(*paths):
    with ExitStack() as stack:
        for path in sorted({Path(path).resolve() for path in paths}):
            stack.enter_context(pool_lock(path))
        yield


def _sql_shape(sql):
    if not isinstance(sql, str) or not sql.strip() or FORBIDDEN.search(sql):
        raise ValueError("expected a read-only SELECT without forbidden keywords or ';'")
    tokens = [token for token in TOKENS.findall(sql) if not token.startswith(("--", "/*"))]
    if not tokens or tokens[0].casefold() not in {"select", "with"}:
        raise ValueError("expected SELECT or WITH ... SELECT")
    outer = []
    depth = 0
    for token in tokens:
        if token == ")":
            depth -= 1
            if depth < 0:
                raise ValueError("unbalanced SQL parentheses")
        if depth == 0:
            outer.append(token)
        if token == "(":
            depth += 1
    if depth:
        raise ValueError("unbalanced SQL parentheses")
    words = [token.casefold() for token in outer]
    # T-SQL also accepts successive statements with no semicolon.
    if set(words) & {"set", "use", "begin", "declare", "grant", "revoke",
                     "deny", "truncate", "backup", "restore", "waitfor", "dbcc", "print",
                     "commit", "rollback", "save", "kill", "reconfigure", "shutdown"}:
        raise ValueError("expected a single read-only query")
    if "select" not in words:
        raise ValueError("missing outer SELECT")
    start = words.index("select")
    for i in range(start + 1, len(words)):
        if words[i] == "select" and words[i - 1] not in {"union", "intersect", "except"} and not (
                words[i - 2:i] == ["union", "all"]):
            raise ValueError("multiple statements")
    aliases = []
    expr = []
    for token in [*outer[start + 1:], "from"]:
        if token == "," or token.casefold() in END_PROJECTION:
            if len(expr) < 3 or expr[-2].casefold() != "as" or not ALIASES.fullmatch(expr[-1]):
                raise ValueError("each outer SELECT expression needs an explicit AS alias")
            name = expr[-1]
            if name.startswith("["):
                name = name[1:-1].replace("]]", "]")
            elif name.startswith('"'):
                name = name[1:-1].replace('""', '"')
            aliases.append(name)
            if token != ",":
                break
            expr = []
        else:
            expr.append(token)
    return aliases, tokens.count("?"), tuple(t.casefold() for t in tokens)


def bind(params, today):
    if not isinstance(params, list):
        raise ValueError("params must be a list")
    values = []
    for item in params:
        if isinstance(item, dict) and item.keys() == {"value"}:
            value = item["value"]
            if type(value) not in (str, int, float) or (type(value) is float and not math.isfinite(value)):
                raise ValueError("a bound value must be a finite number or a string")
            values.append(value)
            continue
        if not isinstance(item, str):
            raise ValueError("expected a date, today[-N] or a value object")
        relative = re.fullmatch(r"today(?:-([0-9]+))?", item)
        if relative:
            day = today - timedelta(days=int(relative.group(1) or 0))
        elif re.fullmatch(r"\d{4}-\d{2}-\d{2}", item):
            day = date.fromisoformat(item)
        else:
            raise ValueError("expected YYYY-MM-DD or today[-N]")
        values.append((day - EPOCH).days)
    return values


def validate(cases, taxonomy):
    cases = list(cases)
    errors = []
    seen = set()
    rewrites = any(isinstance(c, dict) and ("of" in c or str(c.get("id", "")).startswith("R")) for c in cases)
    originals = {}
    if rewrites:
        if DEFAULT_TUNE.is_file():
            originals.update({c.get("id"): c for c in load(DEFAULT_TUNE)
                              if isinstance(c, dict) and c.get("split") == "tune" and "of" not in c})
        originals.update({c.get("id"): c for c in cases
                          if isinstance(c, dict) and c.get("split") == "tune" and "of" not in c})
    enums = {"split": ("tune", "holdout"), "domain": taxonomy["domains"], "kind": taxonomy["kinds"],
             "time": taxonomy["times"], "lang": taxonomy["languages"], "style": taxonomy["styles"],
             "expect": ("answer", "clarify", "unsupported"),
             "status": ("draft", "verified", "disagree", "error", "too_large", "retired")}
    for n, case in enumerate(cases, 1):
        if not isinstance(case, dict) or (missing := REQUIRED.difference(case)):
            detail = ", ".join(sorted(missing)) if isinstance(case, dict) else "expected an object"
            errors.append(f"line {n}: missing fields ({detail})")
            continue
        case_id = case["id"]
        prefix = f"line {n}" if not isinstance(case_id, str) else case_id
        def issue(message):
            errors.append(f"{prefix}: {message}")
        for field in ("id", "question", "definition"):
            if not isinstance(case[field], str) or not case[field].strip():
                issue(f"invalid {field}")
        if isinstance(case_id, str):
            if case_id in seen:
                issue("duplicate id")
            seen.add(case_id)
        if "of" in case or (isinstance(case_id, str) and case_id.startswith("R")):
            if not isinstance(case_id, str) or not re.fullmatch(r"R[0-9]{5}", case_id):
                issue("a paraphrase requires an R00001-style id")
            source_id = case.get("of")
            original = originals.get(source_id) if isinstance(source_id, str) else None
            if (not isinstance(source_id, str) or not re.fullmatch(r"P[0-9]{5}", source_id)
                    or original is None or original.get("status") != "verified"):
                issue("of must identify an existing verified tune question")
            else:
                # Only wording, language/style, provenance and verification metadata may vary.
                mutable = {"id", "of", "split", "question", "lang", "style", "source", "status",
                           "verified_at", "result_sha256", "rows", "detail", "answer_snapshot"}
                contract = {key: value for key, value in case.items() if key not in mutable}
                expected = {key: value for key, value in original.items() if key not in mutable}
                if contract != expected:
                    issue("paraphrase answer contract differs from its tune source")
        for field, options in enums.items():
            if not isinstance(case[field], str) or case[field] not in options:
                issue(f"invalid {field}")
        domain = case["domain"]
        if isinstance(domain, str) and domain in taxonomy["domains"]:
            if case["kind"] not in taxonomy["domains"][domain]["kinds"]:
                issue("kind is not supported in this domain")
        if type(case["ordered"]) is not bool:
            issue("ordered must be true or false")
        if not isinstance(case["source"], str) or not re.fullmatch(r"generated|seeded:\S+", case["source"]):
            issue("expected generated or seeded:<request_id>")
        if case["result_sha256"] is not None and (not isinstance(case["result_sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", case["result_sha256"])):
            issue("invalid result_sha256")
        if case["verified_at"] is not None:
            try:
                datetime.fromisoformat(case["verified_at"])
            except (TypeError, ValueError):
                issue("invalid verified_at")
        try:
            bind(case["params"], date.today())
        except (ValueError, OverflowError) as error:
            issue(f"invalid params: {error}")
        fields = case["fields"]
        if case["expect"] != "answer":
            if fields != {} or case["params"] != [] or case["sql_a"] != "" or case["sql_b"] != "":
                issue("clarify and unsupported cases require empty fields, SQL and params")
            continue
        if not isinstance(fields, dict) or not 1 <= len(fields) <= 8 or any(
                not isinstance(name, str) or not name.strip() or not isinstance(kind, str) or kind not in FIELD_TYPES
                for name, kind in fields.items()):
            issue("expected 1–8 named fields with supported types")
        if not isinstance(case["difference"], str) or not case["difference"].strip():
            issue("describe the difference between the queries")
        shapes = []
        for key in ("sql_a", "sql_b"):
            try:
                aliases, count, shape = _sql_shape(case[key])
                shapes.append(shape)
                if not isinstance(fields, dict) or Counter(aliases) != Counter(fields.keys()):
                    issue(f"{key}: outer SELECT aliases must match fields")
                if not isinstance(case["params"], list) or count != len(case["params"]):
                    issue(f"{key}: parameter count mismatch")
            except ValueError as error:
                issue(f"{key}: {error}")
        if len(shapes) == 2 and shapes[0] == shapes[1]:
            issue("the two queries are identical")
    return errors


def _digest(data):
    return None if data is None else hashlib.sha256(data).hexdigest()


def _current_bytes(path):
    return path.read_bytes() if path.exists() else None


def holdout_manifest(rows, data, *, name=None):
    rows = list(rows)
    active = [c for c in rows if c.get("status") != "retired"]
    manifest = dict(sha256=_digest(data), count=len(active), by_domain=dict(Counter(c["domain"] for c in active)),
                    by_kind=dict(Counter(c["kind"] for c in active)))
    if name == "paraphrases" or (name is None and any("of" in c for c in rows)):
        manifest["of_count"] = len({c["of"] for c in active if "of" in c})
    return manifest


def near_duplicates(tune, sealed, *, prefix=300):
    """Return active SQL twins for internal use; callers must mask sealed IDs before display."""
    if type(prefix) is not int or prefix < 1:
        raise ValueError("prefix must be a positive integer")
    def keys(case):
        return {re.sub(r"\s+", "", case[key]).lower()[:prefix] for key in ("sql_a", "sql_b")
                if isinstance(case.get(key), str) and case[key].strip()}
    by_sql = {}
    for case in sealed:
        if case.get("status") != "retired":
            for sql in keys(case):
                by_sql.setdefault(sql, set()).add(case["id"])
    pairs = set()
    for case in tune:
        if case.get("status") != "retired":
            for sql in keys(case):
                pairs.update((case["id"], private_id) for private_id in by_sql.get(sql, ()))
    return sorted(pairs)


def _recover_retire(paths, journal, backup):
    """Complete or roll back a sealed rewrite using a private backup, never a public question copy."""
    if not journal.exists():
        backup.unlink(missing_ok=True)
        return
    txn = json.loads(journal.read_bytes())
    if txn["paths"] != [str(p) for p in paths]:
        raise ValueError("pending retirement uses different destinations")
    contents = [_current_bytes(p) for p in paths]
    digests = [_digest(data) for data in contents]
    if digests != txn["after"]:
        if any(actual not in (old, new) for actual, old, new in zip(
                digests, txn["before"], txn["after"], strict=True)):
            raise ValueError("a retirement destination changed during recovery")
        originals = [backup.read_bytes(), bytes.fromhex(txn["old_manifest"])]
        if [_digest(data) for data in originals] != txn["before"]:
            raise ValueError("previous sealed data could not be recovered")
        for path, actual, old, data in zip(paths, digests, txn["before"], originals, strict=True):
            if actual != old:
                _replace_bytes(path, data)
    journal.unlink()
    backup.unlink(missing_ok=True)
    for path in paths:
        for temp in path.parent.glob(f".{path.name}.pool-write.*.tmp"):
            temp.unlink()


def retire(sealed_path, masked_ids):
    """Retain audit rows while retiring only questions selected by pool_run's hash masks."""
    from tools.pool_run import _mask
    name = sealed_name(sealed_path)
    path, manifest = Path(sealed_path).resolve(), sealed_manifest_path(name).resolve()
    masks = set(masked_ids)
    if not masks or any(not isinstance(mask, str) or not re.fullmatch(r"[0-9a-f]{8}", mask) for mask in masks):
        raise ValueError("Choose sealed question hash masks.")
    paths = path, manifest
    journal = path.with_name(f"retire.{name}.pending.json")
    backup = path.with_name(f".{name}.retire-backup")
    with _locked_paths(*paths):
        if path.with_name("split.pending.json").exists():
            raise ValueError("Finish the pending split before retiring sealed questions.")
        if path.with_name(f"seal.{name}.pending.json").exists():
            raise ValueError("Finish the pending sealed publication before retiring questions.")
        _recover_retire(paths, journal, backup)
        before = [p.read_bytes() for p in paths]
        rows = load(path)
        if json.loads(before[1]) != holdout_manifest(rows, before[0], name=name):
            raise ValueError("Sealed pool differs from its frozen manifest.")
        by_mask = {}
        for row in rows:
            by_mask.setdefault(_mask(row["id"]), []).append(row)
        if any(len(by_mask.get(mask, ())) != 1 for mask in masks):
            raise ValueError("Choose unambiguous hash masks from this sealed pool.")
        changed = 0
        for mask in masks:
            row = by_mask[mask][0]
            if row.get("status") != "retired":
                row["status"] = "retired"
                changed += 1
        if not changed:
            return 0
        data = _jsonl_bytes(rows)
        after = [data, (json.dumps(holdout_manifest(rows, data, name=name), indent=2, sort_keys=True) + "\n").encode()]
        _replace_bytes(backup, before[0])
        pending = dict(paths=[str(p) for p in paths], before=[_digest(b) for b in before],
                       after=[_digest(b) for b in after], old_manifest=before[1].hex())
        _replace_bytes(journal, json.dumps(pending).encode())
        try:
            for destination, new in zip(paths, after, strict=True):
                _replace_bytes(destination, new)
        except BaseException:
            _recover_retire(paths, journal, backup)
            raise
        _recover_retire(paths, journal, backup)
        return changed


def _append_jsonl(original, entries):
    data = original or b""
    if entries and data and not data.endswith(b"\n"):
        data += b"\n"
    return data + _jsonl_bytes(entries)


def _recover_append(paths, journal):
    """After interruption, keep a fully published batch or restore its previous exact bytes."""
    if not journal.exists():
        return
    txn = json.loads(journal.read_bytes())
    if txn["paths"] != [str(p) for p in paths]:
        raise ValueError("pending split uses different destinations")
    # A hard stop can leave an unpublished temporary copy in its destination directory.
    for path in paths:
        for temp in path.parent.glob(f".{path.name}.pool-write.*.tmp"):
            temp.unlink()
    contents = [_current_bytes(p) for p in paths]
    digests = [_digest(data) for data in contents]
    if digests != txn["after"]:
        # Tune and holdout are append-only during this transaction. Rolling back needs
        # only their original lengths, never a journal copy of the private questions.
        for actual, old, new in zip(digests, txn["before"], txn["after"], strict=True):
            if actual not in (old, new):
                raise ValueError("a split destination changed during recovery")
        for i, path in enumerate(paths):
            if digests[i] == txn["before"][i]:
                continue
            if txn["before"][i] is None:
                path.unlink()
                continue
            original = (bytes.fromhex(txn["old_manifest"]) if i == len(paths) - 1
                        else contents[i][:txn["sizes"][i]])
            if _digest(original) != txn["before"][i]:
                raise ValueError("previous split data could not be recovered")
            _replace_bytes(path, original)
    journal.unlink()


def _recover_split(paths, journal):
    _recover_append(paths, journal)


def split(cases, tune, holdout, manifest):
    paths = tune, holdout, manifest = tuple(Path(p).resolve() for p in (tune, holdout, manifest))
    if holdout != holdout_path().resolve() or holdout.is_relative_to(ROOT):
        raise ValueError("holdout must use the private OMS-RAG-Public/pool/holdout.jsonl outside the checkout")
    journal = holdout.parent / "split.pending.json"
    if len(set((*paths, journal))) != 4:
        raise ValueError("split destinations must be distinct")
    if _sealed_output(tune) or is_sealed(manifest) or _same_path(manifest, sealed_manifest_path("paraphrases")):
        raise ValueError("only --holdout may name the private pool")
    if any(isinstance(c, dict) and c.get("split") == "holdout" for c in cases):
        raise ValueError("use a sealed run for the holdout")
    errors = validate(cases, TAXONOMY)
    if errors:
        raise ValueError("\n".join(errors))
    if any(case["status"] != "verified" for case in cases):
        raise ValueError("only verified cases can be split")
    with _locked_paths(*paths):
        if holdout.with_name("retire.holdout.pending.json").exists():
            raise ValueError("Finish pending retirement recovery before splitting questions.")
        _recover_split(paths, journal)
        before = [_current_bytes(p) for p in paths]
        existing = [load(p) if p.exists() else [] for p in (tune, holdout)]
        old_manifest = holdout_manifest(existing[1], before[1] or b"", name="holdout")
        if before[2] is not None:
            if json.loads(before[2]) != old_manifest:
                raise ValueError("private holdout does not match its manifest")
        elif before[1]:
            raise ValueError("existing private holdout is missing its manifest")
        for rows, label in zip(existing, ("tune", "holdout"), strict=True):
            if any(c.get("split") != label for c in rows):
                raise ValueError("a destination has an invalid split")
        ids = [c["id"] for rows in (*existing, cases) for c in rows]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate case id in batch or existing pools")
        public, private = [], []
        for case in cases:
            if random.Random(case["id"]).random() < 0.3:
                private.append(dict(case, split="holdout"))
            else:
                public.append(_public_answer(dict(case, split="tune")))
        tune_data = _append_jsonl(before[0], public)
        holdout_data = _append_jsonl(before[1], private)
        summary = holdout_manifest(existing[1] + private, holdout_data, name="holdout")
        after = [tune_data, holdout_data, (json.dumps(summary, indent=2, sort_keys=True) + "\n").encode()]
        pending = dict(paths=[str(p) for p in paths], before=[_digest(b) for b in before],
                       sizes=[len(b or b"") for b in before], after=[_digest(b) for b in after],
                       old_manifest=(before[2] or b"").hex())
        _replace_bytes(journal, json.dumps(pending).encode())
        try:
            for path, old, new in zip(paths, before, after, strict=True):
                if old != new:
                    _replace_bytes(path, new)
        except BaseException:
            _recover_split(paths, journal)
            raise
        journal.unlink()
    return {"tune_added": len(public), "holdout_added": len(private)}


def _question_key(question):
    normalized = unicodedata.normalize("NFKC", question).lower()
    return "".join(char for char in normalized if not char.isspace()
                   and not unicodedata.category(char).startswith("P"))


class ParaphraseVerificationError(ValueError):
    def __init__(self, counts):
        # Keep only aggregate statuses; SQL errors and private case IDs stay in memory.
        super().__init__("Paraphrase verification failed: " + json.dumps(dict(sorted(counts.items()))))


def seal_paraphrases(draft):
    """Verify every draft key before appending to the private, frozen paraphrase pool."""
    level = logging.root.manager.disable
    handler = logging.NullHandler()
    logging.root.addHandler(handler)  # Prevent basicConfig from retaining the temporary private sink.
    try:
        logging.disable(logging.CRITICAL)
        with open(os.devnull, "w", encoding="utf-8") as sink, redirect_stdout(sink), redirect_stderr(sink):
            return _seal_paraphrases(draft)
    except ParaphraseVerificationError:
        raise
    except OSError:
        raise OSError("Sealed pool operation failed.") from None
    except (ValueError, RuntimeError, KeyError, TypeError, ArithmeticError):
        raise ValueError("Sealed pool operation failed.") from None
    finally:
        logging.root.removeHandler(handler)
        logging.disable(level)


def _seal_paraphrases(draft):
    draft = Path(draft).resolve()
    private_paths = {name: path.resolve() for name, path in sealed_paths().items()}
    path = private_paths["paraphrases"]
    manifest = sealed_manifest_path("paraphrases").resolve()
    directory = holdout_path().parent.resolve()
    if (path != directory / "paraphrases.jsonl" or path.is_relative_to(ROOT.resolve())
            or manifest != POOL_DIR.resolve() / "paraphrases.manifest.json"):
        raise ValueError("Use the configured private paraphrase destination and its manifest.")
    public = POOL_DIR / "route_paraphrases.jsonl"
    manifests = {name: sealed_manifest_path(name).resolve() for name in private_paths}
    if _sealed_output(draft) or any(_same_path(draft, p) for p in (DEFAULT_TUNE, public)):
        raise ValueError("Use a separate unsealed paraphrase draft.")
    paths = path, manifest
    journal = path.with_name("seal.paraphrases.pending.json")
    with _locked_paths(draft, DEFAULT_TUNE, public, *private_paths.values(), *manifests.values()):
        if (directory / "split.pending.json").exists() or any(
                p.with_name(f"retire.{name}.pending.json").exists() for name, p in private_paths.items()):
            raise ValueError("Finish pending pool recovery before sealing paraphrases.")
        _recover_append(paths, journal)
        cases = load(draft)
        if not cases or any(not isinstance(c, dict) or c.get("split") != "tune"
                            or not re.fullmatch(r"R[0-9]{5}", str(c.get("id"))) or "of" not in c
                            or c.get("status") == "retired" for c in cases):
            raise ValueError("Expected an unsealed batch of paraphrase drafts.")
        errors = validate(cases, TAXONOMY)
        if errors:
            raise ValueError(f"Invalid paraphrase draft ({len(errors)} errors).")
        existing = {}
        for name, private in private_paths.items():
            data = _current_bytes(private)
            rows = load(private) if data is not None else []
            frozen = _current_bytes(manifests[name])
            if frozen is not None:
                if json.loads(frozen) != holdout_manifest(rows, data or b"", name=name):
                    raise ValueError("A sealed pool differs from its frozen manifest.")
            elif data is not None:
                raise ValueError("An existing sealed pool is missing its manifest.")
            existing[name] = rows
        public_keys = {_question_key(c["question"]) for c in load(public)}
        ids = {c["id"] for rows in existing.values() for c in rows}
        questions = {_question_key(c["question"]) for rows in existing.values() for c in rows}
        for case in cases:
            key = _question_key(case["question"])
            if not key or key in public_keys or key in questions or case["id"] in ids:
                raise ValueError("Duplicate paraphrase IDs or normalized wording.")
            ids.add(case["id"])
            questions.add(key)
        if any(c["expect"] == "answer" for c in cases):
            prepare_reader()
        today = business_today()
        for case in cases:
            case.pop("answer_snapshot", None)
            result = verify_case(case, today)
            case.update(result, verified_at=utc() if result["status"] == "verified" else None)
        counts = Counter(c["status"] for c in cases)
        if set(counts) != {"verified"}:
            raise ParaphraseVerificationError(counts)
        before = [_current_bytes(p) for p in paths]
        entries = [dict(c, split="holdout") for c in cases]
        data = _append_jsonl(before[0], entries)
        summary = holdout_manifest(existing["paraphrases"] + entries, data, name="paraphrases")
        after = [data, (json.dumps(summary, indent=2, sort_keys=True) + "\n").encode()]
        pending = dict(paths=[str(p) for p in paths], before=[_digest(b) for b in before],
                       sizes=[len(b or b"") for b in before], after=[_digest(b) for b in after],
                       old_manifest=(before[1] or b"").hex())
        _replace_bytes(journal, json.dumps(pending).encode())
        try:
            for destination, new in zip(paths, after, strict=True):
                _replace_bytes(destination, new)
        except BaseException:
            _recover_append(paths, journal)
            raise
        _recover_append(paths, journal)
    return dict(added=len(entries), verification=dict(counts), **summary)


def coverage(cases, taxonomy):
    cells = {f"{domain}/{kind}": 0 for domain, spec in taxonomy["domains"].items() for kind in spec["kinds"]}
    for case in cases:
        if case["status"] == "verified":
            cells[f"{case['domain']}/{case['kind']}"] += 1
    return {"cells": cells, "missing": [key for key, count in cells.items() if count < 3]}


def prepare_reader():
    if os.name == "nt" and not any(os.getenv(key) for key in ("OMS_RAG_READ_DSN", "OMS_RAG_SCOPED_DSN")):
        from tools.windows_service import configure_dsns
        configure_dsns()
    rows, _ = run_read_query("SELECT @@SERVERNAME AS server_name, DB_NAME() AS db_name, USER_NAME() AS reader",
                             [], require_oms_reader=True)
    if not rows or (rows[0]["db_name"], rows[0]["reader"]) != ("omsdata", "oms_rag_reader"):
        raise ValueError("expected omsdata with the oms_rag_reader identity")
    return rows[0]


def run_reference(sql, params, today):
    _, count, _ = _sql_shape(sql)
    values = bind(params, today)
    if count != len(values):
        raise ValueError("parameter count mismatch")
    rows, truncated = run_read_query(sql, values, row_limit=REFERENCE_ROW_LIMIT, require_oms_reader=True)
    if truncated or len(rows) > REFERENCE_ROW_LIMIT:
        raise ValueError("too_large")
    return rows


def _decimal_text(value):
    if not isinstance(value, Decimal):
        raise TypeError("unexpected cell type")
    if not value:
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _result_digest(rows, ordered):
    encoded = [json.dumps(row, ensure_ascii=False, default=_decimal_text, separators=(",", ":")) for row in rows]
    if not ordered:
        encoded.sort()
    return hashlib.sha256(("[" + ",".join(encoded) + "]").encode()).hexdigest()


def _snapshot_digest(rows, fields, ordered):
    normalized = tuples(rows, fields, {f: f for f in fields})
    return _result_digest(normalized, ordered)


def _private_answer_path(case):
    key = [case["id"], list(case["fields"].items()), case["result_sha256"], case["answer_snapshot"]["business_date"]]
    digest = hashlib.sha256(json.dumps(key, ensure_ascii=False).encode()).hexdigest()
    directory = holdout_path().resolve().parent / "answers"
    if directory.resolve().is_relative_to(ROOT):
        raise ValueError("The private answer store must be outside the checkout.")
    return directory / (digest + ".json")


def _public_answer(case):
    hidden = set(case.get("private_answer_fields", []))
    snapshot = case.get("answer_snapshot")
    if not hidden or not snapshot:
        return case
    if not hidden.issubset(case["fields"]):
        raise ValueError("Private answer fields must be declared output columns.")
    if "hidden_fields" in snapshot:
        if set(snapshot["hidden_fields"]) != hidden or any(hidden.intersection(row) for row in snapshot["rows"]):
            raise ValueError("Inconsistent private fields in the public answer.")
        return case
    if _snapshot_digest(snapshot["rows"], case["fields"], case["ordered"]) != case["result_sha256"]:
        raise ValueError("Private answer snapshot differs from the verified result.")
    # Archive the full verified answer before publishing any reference to it. The
    # archive is content-addressed and never contains a holdout case.
    _replace_bytes(_private_answer_path(case), (json.dumps(snapshot, ensure_ascii=False) + "\n").encode())
    visible = {k: v for k, v in case["fields"].items() if k not in hidden}
    rows = [{k: row[k] for k in visible} for row in snapshot["rows"]]
    return dict(case, answer_snapshot=dict(snapshot, rows=rows, hidden_fields=sorted(hidden),
                visible_sha256=_snapshot_digest(rows, visible, case["ordered"])))


def _answer_value(value, kind):
    if not isinstance(value, Decimal):
        return value
    if kind == "cents":
        return format(value, ".2f")
    return int(value) if value == value.to_integral_value() else _decimal_text(value)


def verify_case(case, today, *, with_answers=False):
    result = dict(status="error", rows=0, result_sha256=None, detail="")
    errors = validate([case], TAXONOMY)
    if errors:
        return dict(result, detail=errors[0][:300])
    try:
        left = []
        if case["expect"] == "answer":
            fields = case["fields"]
            mapping = {name: name for name in fields}
            def read(key):
                rows = run_reference(case[key], case["params"], today)
                if any(set(row) != fields.keys() for row in rows):
                    raise ValueError("result columns differ from fields")
                return tuples(rows, fields, mapping)
            left, right = read("sql_a"), read("sql_b")
            result["rows"] = len(left)
            match = left == right if case["ordered"] else Counter(left) == Counter(right)
            if not match:
                return dict(result, status="disagree", detail=f"A: {len(left)} rows, B: {len(right)} rows")
        if with_answers and case["expect"] == "answer":
            snapshot = []
            for row in left:
                snapshot.append({k: _answer_value(v, case["fields"][k]) for k, v in zip(case["fields"], row, strict=True)})
            result["answer_snapshot"] = dict(business_date=today.isoformat(), rows=snapshot)
        elif with_answers and (not isinstance(case.get("reference_reply"), str) or not case["reference_reply"].strip()):
            raise ValueError("Supply the actual clarification or unsupported reply.")
        digest = _result_digest(left, case["ordered"])
        detail = "empty" if case["expect"] == "answer" and not left else ""
        return dict(result, status="verified", result_sha256=digest, detail=detail)
    except (ValueError, RuntimeError, TypeError, KeyError, OverflowError, DecimalException) as error:
        return dict(result, status="too_large" if str(error) == "too_large" else "error", detail=str(error)[:300])


def _unsealed_cases(path):
    if is_sealed(path):
        raise ValueError("use a sealed run for the holdout")
    cases = load(path)
    if any(isinstance(case, dict) and case.get("split") == "holdout" for case in cases):
        raise ValueError("use a sealed run for the holdout")
    errors = validate(cases, TAXONOMY)
    if errors:
        raise ValueError("\n".join(errors))
    return cases


def verify_keys(path, out, only_draft=False, *, with_answers=False):
    if _sealed_output(out):
        raise ValueError("use split to publish the holdout and its manifest")
    if Path(out).resolve() == DEFAULT_TUNE.resolve() and Path(path).resolve() != DEFAULT_TUNE.resolve():
        raise ValueError("verify the batch separately and use split to add tune cases")
    with _locked_paths(path, out):
        cases = _unsealed_cases(path)
        selected = [case for case in cases if not only_draft or case["status"] == "draft"]
        if any(c["expect"] == "answer" for c in selected):
            prepare_reader()
        today = business_today()
        for case in selected:
            refresh_snapshot = case.pop("answer_snapshot", None) is not None
            result = verify_case(case, today, with_answers=with_answers or refresh_snapshot)
            case.update(result, verified_at=utc() if result["status"] == "verified" else None)
        write_jsonl(out, cases)
    return Counter(case["status"] for case in cases)


def _markdown(value):
    if value is None:
        return "NULL"
    if value == "":
        return "（空白）"
    text = re.sub(r"([\\|*_\[\]\x60~])", r"\\\1", escape(str(value), quote=False))
    return "<br>".join(text.splitlines())


def answer_book(out, *, private=False):
    """Render the frozen tune answers. The sealed corpus is never a report input."""
    if Path(out).suffix.lower() != ".md":
        raise ValueError("The answer book must be a Markdown file.")
    if private and (not Path(out).resolve().is_relative_to(holdout_path().resolve().parent)
                    or Path(out).resolve().is_relative_to(ROOT)):
        raise ValueError("Save the full answer book in the private OMS-RAG-Public/pool directory.")
    with _locked_paths(DEFAULT_TUNE, out):
        cases = [c for c in _unsealed_cases(DEFAULT_TUNE) if c["status"] == "verified"]
        dates = sorted({c["answer_snapshot"]["business_date"] for c in cases if c.get("answer_snapshot")})
        as_of = f"取数营业日为 {dates[0]}（纽约）。" if len(dates) == 1 else ""
        lines = ["# OMS 调优题答案", "", f"共 {len(cases)} 道已验证调优题。{as_of}数值与清单取自答题时的只读实库，"
                 "评测时重新读取标准答案。", ""]
        for domain, spec in TAXONOMY["domains"].items():
            group = [c for c in cases if c["domain"] == domain]
            if not group:
                continue
            lines.extend(["## " + spec["label"], ""])
            for c in sorted(group, key=lambda item: item["id"]):
                lines.extend([f"### {c['id']} · {_markdown(c['question'])}", ""])
                if c["expect"] != "answer":
                    reply = c.get("reference_reply")
                    if not isinstance(reply, str) or not reply.strip():
                        raise ValueError(f"{c['id']} has no reviewed reply.")
                    lines.extend([_markdown(reply), ""])
                    continue
                if not c.get("answer_snapshot"):
                    raise ValueError(f"{c['id']} has no answer snapshot. Run verify-keys with --with-answers.")
                snapshot = _public_answer(c)["answer_snapshot"]
                if private and snapshot.get("hidden_fields"):
                    snapshot = json.loads(_private_answer_path(c).read_text(encoding="utf-8"))
                rows = snapshot["rows"]
                fields = c["fields"]
                hidden = set(snapshot.get("hidden_fields", []))
                visible = {k: v for k, v in fields.items() if k not in hidden}
                digest = snapshot["visible_sha256"] if hidden else c["result_sha256"]
                if len(rows) != c["rows"] or _snapshot_digest(rows, visible, c["ordered"]) != digest:
                    raise ValueError(f"{c['id']} has a stale answer snapshot.")
                stamp = f"纽约营业日 {snapshot['business_date']}。" if len(dates) != 1 else ""
                lines.extend([stamp + _markdown(c["definition"]), ""])
                if c.get("answer_note") and c["answer_note"] != c["definition"]:
                    lines.extend(["> " + _markdown(c["answer_note"]), ""])
                if not rows:
                    lines.append("No matching records." if c["lang"] == "en" else "该范围内没有符合条件的记录。")
                elif len(rows) == 1 and len(fields) == 1 and not hidden:
                    lines.append("**" + _markdown(rows[0][next(iter(fields))]) + "**")
                else:
                    lines.append("| " + " | ".join(_markdown(f) for f in fields) + " |")
                    lines.append("| " + " | ".join("---" for _ in fields) + " |")
                    for row in rows:
                        lines.append("| " + " | ".join("（见本机私有答卷）" if f in hidden else _markdown(row[f])
                                                       for f in fields) + " |")
                lines.append("")
        atomic_write(out, ("\n".join(lines).rstrip("\n") + "\n").encode("utf8"))
    return len(cases)


def schema(names):
    prepare_reader()
    tables = catalog.load_catalog("sqlserver", names)
    purposes = catalog.application_tables()
    for name in names:
        match = next((key for key in tables if key.casefold() == name.casefold()), None)
        if not match:
            raise ValueError(f"table unavailable: {name}")
        print(match, purposes.get(match, {}).get("purpose", ""))
        for column, kind in tables[match].columns.items():
            print(f"  {column:<24} {kind}")


def _report(cases):
    report = coverage(cases, TAXONOMY)
    print("domain/kind                         verified   missing")
    for cell, count in report["cells"].items():
        print(f"{cell:<35} {count:>8}   {max(3 - count, 0)}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("validate", "coverage"):
        commands.add_parser(name).add_argument("path", type=Path)
    commands.add_parser("schema").add_argument("names", nargs="+")
    verify = commands.add_parser("verify-keys")
    verify.add_argument("path", type=Path)
    verify.add_argument("--out", type=Path, required=True)
    verify.add_argument("--only-draft", action="store_true")
    verify.add_argument("--with-answers", action="store_true", help="Keep the agreed result rows for the answer book")
    report = commands.add_parser("answers", help="Render the verified, frozen tune answers")
    report.add_argument("--out", type=Path, required=True)
    report.add_argument("--private", action="store_true", help="Include protected tune fields in a private local book")
    partition = commands.add_parser("split")
    partition.add_argument("path", type=Path)
    for option in ("--tune", "--holdout", "--manifest"):
        partition.add_argument(option, type=Path, required=True)
    twins = commands.add_parser("near-duplicates", help="List tune IDs paired with sealed question hash masks")
    twins.add_argument("name", choices=tuple(sealed_paths()), nargs="?", default="holdout")
    retiring = commands.add_parser("retire", help="Retain audit rows while retiring sealed question hash masks")
    retiring.add_argument("name", choices=tuple(sealed_paths()))
    retiring.add_argument("masked_ids", nargs="+")
    commands.add_parser("seal-paraphrases", help="Verify and privately seal paraphrases of tune questions").add_argument(
        "path", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "near-duplicates":
            from tools.pool_run import _mask
            private = sealed_paths()[args.name]
            manifest = sealed_manifest_path(args.name)
            with _locked_paths(DEFAULT_TUNE, private, manifest):
                public, sealed = _unsealed_cases(DEFAULT_TUNE), load(private)
                if json.loads(manifest.read_bytes()) != holdout_manifest(sealed, private.read_bytes(), name=args.name):
                    raise ValueError("Sealed pool differs from its frozen manifest.")
                pairs = near_duplicates(public, sealed)
            print(json.dumps({"pairs": [{"tune_id": tid, "sealed_mask": _mask(sid)} for tid, sid in pairs],
                              "count": len(pairs)}))
            return 0
        if args.command == "retire":
            print(json.dumps({"retired": retire(sealed_paths()[args.name], args.masked_ids)}))
            return 0
        if args.command == "seal-paraphrases":
            print(json.dumps(seal_paraphrases(args.path)))
            return 0
        if args.command == "schema":
            schema(args.names)
            return 0
        if args.command == "verify-keys":
            counts = verify_keys(args.path, args.out, args.only_draft, with_answers=args.with_answers)
            for status, n in sorted(counts.items()):
                print(status, n)
            return 0 if set(counts) <= {"verified", "draft"} else 1
        if args.command == "answers":
            print(f"{answer_book(args.out, private=args.private)} tune answers")
            return 0
        cases = _unsealed_cases(args.path)
        if args.command == "split":
            print(json.dumps(split(cases, args.tune, args.holdout, args.manifest)))
        elif args.command == "coverage":
            _report(cases)
        else:
            print(f"{len(cases)} cases, 0 errors")
        return 0
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, ArithmeticError) as error:
        private = args.command in {"near-duplicates", "retire", "seal-paraphrases"}
        message = "Sealed pool operation failed." if private and not isinstance(error, ParaphraseVerificationError) else str(error)
        parser.exit(1, f"{message}\n")


if __name__ == "__main__":
    if os.name == "nt":
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
