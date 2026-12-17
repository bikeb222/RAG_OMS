"""Retrieve executed, verified tune plans for the OMS planner."""
import json
import os
from pathlib import Path
import sqlite3
from threading import Lock

from .knowledge import ROOT, terms


LIBRARY = ROOT / "eval/pool/examples.jsonl"
TUNE = ROOT / "eval/pool/tune.jsonl"
_lock = Lock()
_index = None
_version = None


def enabled() -> bool:
    setting = os.environ.get("OMS_RAG_EXAMPLES", "off")
    if setting not in ("on", "off"):
        raise ValueError("OMS_RAG_EXAMPLES must be off or on.")
    return setting == "on"


def _records(path):
    with Path(path).open(encoding="utf-8-sig") as stream:
        for line in stream:
            if line.strip():
                yield json.loads(line)


def load(path=None) -> list[dict]:
    tune = {r["id"]: r["question"] for r in _records(TUNE)
            if r["split"] == "tune" and r["status"] == "verified" and r["expect"] == "answer"}
    rows = list(_records(LIBRARY if path is None else path))
    seen = set()
    for row in rows:
        cid = row.get("case_id")
        if (cid not in tune or row.get("split", "tune") != "tune"
                or tune[cid] != row.get("question") or cid in seen):
            raise ValueError("Each example must identify one current, verified tune question.")
        if (row.get("source") not in ("author", "software") or not row.get("verified_at")
                or not isinstance(row.get("plan"), dict) or not isinstance(row.get("intent"), str)):
            raise ValueError("Example is missing a verified plan or its provenance.")
        seen.add(cid)
    return rows


def _build_index():
    rows = load()
    db = sqlite3.connect(":memory:", check_same_thread=False)
    try:
        db.execute("""CREATE VIRTUAL TABLE examples USING fts5(
            tokens, entry UNINDEXED, tokenize="unicode61 tokenchars '_'")""")
        seen = set()
        for row in rows:
            question = row["question"]
            if question in seen:
                continue
            seen.add(question)
            entry = {key: row[key] for key in ("question", "intent", "plan")}
            db.execute("INSERT INTO examples(tokens,entry) VALUES (?,?)",
                       (" ".join(terms(question)), json.dumps(entry, ensure_ascii=False)))
        db.commit()
    except BaseException:
        db.close()
        raise
    return db


def similar(question: str, k: int = 3) -> list[dict]:
    if type(k) is not int or k < 0:
        raise ValueError("k must be a nonnegative integer.")
    words = dict.fromkeys(terms(question))
    if not words or not k:
        return []
    query = " OR ".join(f'"{word}"' for word in words)
    global _index, _version
    with _lock:
        # An adjudication can invalidate a plan even when the library itself is unchanged.
        version = []
        for path in (TUNE, LIBRARY):
            stat = path.stat()
            version.append((path, stat.st_ino, stat.st_mtime_ns, stat.st_size))
        if version != _version:
            db = _build_index()
            if _index is not None:
                _index.close()
            _index, _version = db, version
        rows = _index.execute("SELECT entry FROM examples WHERE examples MATCH ? "
                              "ORDER BY bm25(examples), rowid LIMIT ?", (query, k))
        return [json.loads(entry) for entry, in rows]
