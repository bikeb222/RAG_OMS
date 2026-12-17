"""Score topic ranking and exact schema evidence on the same held-out questions."""

import hashlib
import json
from pathlib import Path
import sqlite3

from .knowledge import ROOT, search


DEFAULT_RETRIEVAL_CASES = ROOT / "eval" / "step08.json"
RIVALS = {
    "inventory.all": "inventory.detail", "inventory.detail": "inventory.all",
    "po.open_lines": "receiving.batch", "receiving.batch": "po.open_lines",
    "sales.product_rank": "sales.orders", "sales.product_orders": "sales.product_rank",
    "inventory.slow": "catalog.cleanup", "inventory.cover": "inventory.all",
    "catalog.cleanup": "inventory.slow", "product.activity": "sales.product_rank",
    "inventory.warehouse": "inventory.all",
}


def schema_columns(document_id: str, body: str) -> set[str]:
    # schema_documents emits one column per line after the primary-key header.
    _, table, _ = document_id.split(":")
    return {f"{table}.{line.split()[0]}" for line in body.splitlines()[1:]}


def summarize(rows: list[dict]) -> dict:
    hits = sum(r["topic_rank"] is not None for r in rows)
    required = sum(r["required_column_count"] for r in rows)
    found = required - sum(len(r["missing_columns"]) for r in rows)
    return {
        "questions": len(rows), "topic_hits": hits, "topic_recall_at_5": hits / len(rows),
        "topic_first": sum(r["topic_rank"] == 1 for r in rows),
        "rival_ahead": sum(r["rival_rank"] is not None and
                           (r["topic_rank"] is None or r["rival_rank"] < r["topic_rank"]) for r in rows),
        "rival_only": sum(r["rival_rank"] is not None and r["topic_rank"] is None for r in rows),
        "both_absent": sum(r["rival_rank"] is None and r["topic_rank"] is None for r in rows),
        "column_hits": found, "required_columns": required, "column_recall_at_5": found / required,
        "schema_complete": sum(not r["missing_columns"] for r in rows),
    }


def evaluate_retrieval(db: sqlite3.Connection, path: Path, *, split: str | None = None, topic_vectors=None) -> dict:
    source = path.read_text(encoding="utf-8-sig")
    gold = json.loads(source)
    cases = [c for c in gold["cases"] if split is None or c.get("split") == split]
    if (not cases or len({c["id"] for c in cases}) != len(cases)
            or len({c["question"].strip() for c in cases}) != len(cases)):
        raise ValueError("检索题集须非空，每题编号和问句须唯一。")

    indexed = set()
    for doc_id, body in db.execute("SELECT id, body FROM docs WHERE kind='schema'"):
        indexed.update(schema_columns(doc_id, body))
    topics = {row[0] for row in db.execute("SELECT id FROM docs WHERE kind='topic'")}
    observations = []
    for case in cases:
        topic = case["topic"]
        rival = RIVALS[topic]
        expected = {f"{table}.{column}" for table, columns in gold["column_sets"][topic].items()
                    for column in columns}
        if not {topic, rival} <= topics or not expected or expected - indexed:
            raise ValueError(f"{case['id']} 的目标卡、对照卡或表列标签与索引不符。")
        question = case["question"]
        ranked = topic_vectors.hybrid_search(db, question) if topic_vectors else search(db, question, kind="topic", limit=5)
        cards = [d.id for d in ranked]
        chunks = search(db, question, kind="schema", limit=5)
        retrieved = set()
        for chunk in chunks:
            retrieved.update(schema_columns(chunk.id, chunk.body))
        observations.append({
            "id": case["id"], "topic": topic, "group": case["group"], "rival": rival,
            "topic_top5": cards, "topic_rank": cards.index(topic) + 1 if topic in cards else None,
            "rival_rank": cards.index(rival) + 1 if rival in cards else None,
            "schema_top5": [chunk.id for chunk in chunks], "required_column_count": len(expected),
            "missing_columns": sorted(expected - retrieved),
        })
    result = {
        "cases_sha256_lf": hashlib.sha256(source.encode("utf-8")).hexdigest(),
        "index": json.loads(db.execute("SELECT stats FROM meta").fetchone()[0]),
        "sqlite_version": sqlite3.sqlite_version, "k": 5, "overall": summarize(observations),
    }
    for field in ("topic", "group"):
        result[f"by_{field}"] = {name: summarize([r for r in observations if r[field] == name])
                                 for name in sorted({r[field] for r in observations})}
    return {**result, "observations": observations}
