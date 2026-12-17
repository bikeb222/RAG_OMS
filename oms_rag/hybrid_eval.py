"""Re-run the frozen Step 08 topic retrieval comparison entirely offline."""

import argparse
import hashlib
from importlib.metadata import version
import json
from math import ceil
from pathlib import Path
import platform
from statistics import median
import sys
from time import perf_counter

from .hybrid import FILES, REVISION, LocalE5, TopicVectors, build_vectors
from .knowledge import DEFAULT_INDEX, ROOT, read_index, search
from .retrieval_eval import DEFAULT_RETRIEVAL_CASES, RIVALS


METHODS = ("bm25", "vector", "rrf")


def rank(ids, card):
    return ids.index(card) + 1 if card in ids else None


def summary(rows, method):
    ranks = [r[method]["target_rank"] for r in rows]
    hits = sum(p is not None for p in ranks)
    ahead = sum(r[method]["rival_rank"] is not None and
                (p is None or r[method]["rival_rank"] < p) for r, p in zip(rows, ranks, strict=True))
    return {"hits": hits, "total": len(rows), "recall_at_5": hits / len(rows),
            "top1": ranks.count(1), "rival_ahead": ahead}


def compare(index_path, model_dir, vector_path):
    baseline = json.loads((ROOT / "eval/step08-bm25.json").read_text(encoding="utf-8"))
    source = DEFAULT_RETRIEVAL_CASES.read_text(encoding="utf-8")
    digest = hashlib.sha256(source.encode()).hexdigest()
    if digest != baseline["cases_sha256_lf"]:
        raise ValueError("题集与第 08 步基线不一致。")
    cases = json.loads(source)["cases"]
    start = perf_counter()
    encoder = LocalE5(model_dir)
    load_ms = (perf_counter() - start) * 1000
    with read_index(index_path) as db:
        stats = json.loads(db.execute("SELECT stats FROM meta").fetchone()[0])
        if stats != baseline["index"]:
            raise ValueError("SQLite 知识索引与冻结基线不一致。")
        start = perf_counter()
        build_vectors(encoder, vector_path, stats["topics_sha256"])
        build_ms = (perf_counter() - start) * 1000
        vector = TopicVectors(encoder, vector_path, db)

        def lexical(question):
            return [c.id for c in search(db, question, kind="topic", limit=5)]

        methods = {"bm25": lexical, "vector": vector.search,
                   "rrf": lambda q: [c.id for c in vector.hybrid_search(db, q)]}
        rows = []
        for case, old in zip(cases, baseline["observations"], strict=True):
            row = {k: case[k] for k in ("id", "topic", "group")}
            for method, retrieve in methods.items():
                ranked = retrieve(case["question"])
                row[method] = {"top5": ranked, "target_rank": rank(ranked, case["topic"]),
                               "rival_rank": rank(ranked, RIVALS[case["topic"]])}
            if row["id"] != old["id"] or row["bm25"]["top5"] != old["topic_top5"]:
                raise ValueError(f"{case['id']} BM25 候选与基线不一致。")
            rows.append(row)

        times = {m: [] for m in METHODS}
        for cycle in range(20):
            for i, (case, row) in enumerate(zip(cases, rows, strict=True)):
                shift = (cycle + i) % len(METHODS)
                for method in METHODS[shift:] + METHODS[:shift]:
                    start = perf_counter()
                    result = methods[method](case["question"])
                    times[method].append((perf_counter() - start) * 1000)
                    if result != row[method]["top5"]:
                        raise ValueError(f"{case['id']} 重复检索的名次不一致。")
    latency = {m: {"n": len(t), "median_ms": median(t), "p95_ms": sorted(t)[ceil(.95 * len(t)) - 1]}
               for m, t in times.items()}
    changes = {"recovered": [], "lost": [], "rank_down_within_top5": [], "still_missing": []}
    for r in rows:
        old, new = r["bm25"]["target_rank"], r["rrf"]["target_rank"]
        if old is None:
            changes["still_missing" if new is None else "recovered"].append(r["id"])
        elif new is None:
            changes["lost"].append(r["id"])
        elif new > old:
            changes["rank_down_within_top5"].append(r["id"])
    return {
        "cases_sha256_lf": digest, "index": stats, "model_revision": REVISION, "model_files_sha256": FILES,
        "runtime": {k: version(k) for k in ("numpy", "onnxruntime", "tokenizers")},
        "platform": platform.platform(), "methods": {m: summary(rows, m) for m in METHODS},
        "by_topic": {t: {m: summary([r for r in rows if r["topic"] == t], m) for m in METHODS}
                     for t in sorted({r["topic"] for r in rows})},
        "changes": changes, "latency": latency, "model_init_ms": load_ms, "build_vectors_ms": build_ms,
        "bytes": {"sqlite": index_path.stat().st_size, "vector_index": vector_path.stat().st_size,
                  **{k: (model_dir / k).stat().st_size for k in FILES}}, "observations": rows,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", type=Path, default=DEFAULT_INDEX)
    parser.add_argument("--model-dir", type=Path, default=ROOT / "var/e5-small")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(compare(args.index, args.model_dir, ROOT / "var/step08-vectors.npz"), ensure_ascii=False, indent=2))
