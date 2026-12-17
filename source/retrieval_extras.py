"""Recompute retrieval statistics from the two portable ranking tables."""
import csv
from collections import defaultdict
from fractions import Fraction
from math import sqrt
from pathlib import Path

DATA = Path(__file__).resolve().parent / "data"
CARDS = {"local": 18, "archive": 11}


def read(name):
    with (DATA / f"{name}.csv").open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if not 0 <= k <= n or n <= 0:
        raise ValueError("Expected 0 <= successes <= trials and positive trials.")
    p = k / n
    scale = 1 + z**2 / n
    center = p + z**2 / (2 * n)
    half = z * sqrt((p * (1 - p) + z**2 / (4 * n)) / n)
    return (center - half) / scale, (center + half) / scale


def fuse(bm25: list[str], e5: list[str], k: float, tiebreak: str) -> list[str]:
    if tiebreak not in ("id", "best_rank"):
        raise ValueError("Unknown fusion tie break.")
    # Exact sums keep a mathematical tie independent of floating-point rounding.
    scores = defaultdict(Fraction)
    best = {}
    for ranking in (bm25, e5):
        for pos, card in enumerate(ranking, 1):
            scores[card] += 1 / (Fraction(k) + pos)
            best[card] = min(pos, best.get(card, pos))
    if tiebreak == "best_rank":
        return sorted(scores, key=lambda c: (-scores[c], best[c], c))
    return sorted(scores, key=lambda c: (-scores[c], c))


def metrics(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[row["index"], row["method"]].append(int(row["rank"] or 0))
    results = []
    for (index, method), ranks in groups.items():
        n, cards = len(ranks), CARDS[index]
        hits = [r for r in ranks if 1 <= r <= 5]
        top1, top5 = hits.count(1), len(hits)
        lo, hi = wilson(top1, n)
        mrr = sum(Fraction(1, r) for r in hits) / n
        results.append(dict(index=index, method=method, n=n, cards=cards,
                            top1=top1, top1_lo=lo, top1_hi=hi, top5=top5,
                            top5_lo=wilson(top5, n)[0], mrr5=float(mrr),
                            chance_top1=1 / cards, chance_top5=5 / cards))
    return results


def sensitivity(rows):
    inputs = [(r["bm25"].split(), r["vector"].split(), r["target"]) for r in rows]
    results = []
    for k in (0.5, 1, 2, 5, 10, 20, 60):
        for tie in ("id", "best_rank"):
            counts = {1: 0, 2: 0, 5: 0}
            for bm25, e5, target in inputs:
                order = fuse(bm25, e5, k, tie)
                for depth in counts:
                    counts[depth] += target in order[:depth]
            results.append(dict(k=k, tiebreak=tie, top1=counts[1], top2=counts[2], top5=counts[5]))
    union = sum(target in bm25[:1] + e5[:1] for bm25, e5, target in inputs)
    results.append(dict(k="union", tiebreak="", top1=union, top2="", top5=""))
    return results


def save(name, rows):
    with (DATA / f"{name}.csv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys(), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    save("retrieval_extras", metrics(read("ranks")))
    save("fusion_sensitivity", sensitivity(read("fusion_audit")))
