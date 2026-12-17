"""Retrieval interventions on preregistered tune cases. Private checkpoints stay in var/."""
import argparse
from collections import Counter, defaultdict
import json
from math import comb
from pathlib import Path
import random
from statistics import fmean, quantiles
import subprocess

from oms_rag import chatgpt, examples, knowledge, probes
from oms_rag.__main__ import json_scalar
from oms_rag.hybrid import TopicVectors, rrf
from oms_rag.knowledge import DEFAULT_INDEX, ROOT, Document, read_index
from oms_rag.sales import business_today
from oms_rag.web_retrieval import WebRetrieval
from tools import pool_run
from tools.pool import DEFAULT_TUNE, atomic_write, load, pool_lock, prepare_reader


PRIVATE = ROOT / "var"
CONDITIONS = ("default", "top1", "drop", "only")
PROFILE = dict(model="gpt-6-luna", effort="medium", mode="checks")


def candidate_ids(bm25: list[str], e5: list[str], target: str, condition: str) -> list[str]:
    if condition == "default":
        return rrf(bm25, e5)
    if condition == "top1":
        return rrf(bm25, e5)[:1]
    if condition == "drop":
        return [c for c in rrf(bm25, e5, limit=None) if c != target][:5]
    if condition == "only":
        return [target]
    raise ValueError("Unknown retrieval condition.")


class ControlledCards:
    def __init__(self, base: TopicVectors, target: str, condition: str):
        self.base, self.target, self.condition = base, target, condition
        self.last = None

    def hybrid_search(self, db, question) -> list[Document]:
        bm25 = [d.id for d in knowledge.search(db, question, kind="topic", limit=5)]
        e5 = self.base.search(question)
        default = rrf(bm25, e5)
        rank = default.index(self.target) + 1 if self.target in default else None
        ids = candidate_ids(bm25, e5, self.target, self.condition)
        self.last = dict(ids=ids, target_rank_default=rank)
        return [self.base.cards[c] for c in ids]


def schedule(case_ids: list[str], reps: int, seed: int) -> list[tuple[int, str, str]]:
    if reps < 1 or not case_ids or len(set(case_ids)) != len(case_ids):
        raise ValueError("Expected distinct questions and a positive repetition count.")
    result = []
    for rep in range(1, reps + 1):
        block = [(rep, i, cond) for i in case_ids for cond in CONDITIONS]
        random.Random(seed + rep).shuffle(block)
        result.extend(block)
    return result


def _registration(data: bytes) -> str:
    """Pin the actual committed label file, allowing Windows checkout line endings."""
    name = "eval/pool/card_labels.json"
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=ROOT)

    commit = git("log", "-1", "--format=%H", "--", name).decode("ascii").strip()
    if not commit or git("show", f"{commit}:{name}") != data.replace(b"\r\n", b"\n"):
        raise ValueError("Use the committed preregistration labels.")
    return commit


def _selection(args, base):
    data = Path(args.labels).read_bytes()
    commit = _registration(data)
    entries = json.loads(data)
    cases = {c["id"]: c for c in pool_run._cases(DEFAULT_TUNE)}
    if len(cases) != 130 or len(entries) != len(cases) or {e["id"] for e in entries} != cases.keys():
        raise ValueError("Labels must cover the entire frozen tune pool exactly once.")
    targets = {e["id"]: e["target"] for e in entries if e["target"] is not None}
    if (len(targets) < 30 or any(t not in base.cards for t in targets.values())
            or any(cases[i]["status"] != "verified" for i in targets)
            or len({pool_run._mask(i) for i in targets}) != len(targets)):
        raise ValueError("Invalid targets, unverified cases or colliding anonymous IDs.")
    ids = sorted(targets)
    if getattr(args, "sample", None) is not None:
        if not 1 <= args.sample <= len(ids):
            raise ValueError("Invalid smoke-test sample size.")
        ids = sorted(random.Random(args.seed).sample(ids, args.sample))
    jobs = schedule(ids, args.reps, args.seed)
    config = dict(**PROFILE, seed=args.seed, reps=args.reps, selected=len(ids),
                  labels_commit=commit, pool_sha256=pool_run._digest(cases),
                  schedule_sha256=pool_run._digest(jobs))
    return cases, targets, jobs, config


def _open_checkpoint(out, checkpoint, resume, config, jobs, targets):
    if not resume:
        if out.exists() or checkpoint.exists():
            raise ValueError("Use a new output path or --resume.")
        state = dict(config=config, business_date=None, model_calls=0, stopped="running")
        atomic_write(out, b"")
        pool_run._save(checkpoint, state)
        return state, []
    state = json.loads(checkpoint.read_text(encoding="utf-8"))
    rows = load(out)
    if state["config"] != config or len(rows) > len(jobs):
        raise ValueError("Checkpoint settings, labels, pool or schedule changed.")
    for row, (rep, i, condition) in zip(rows, jobs):
        if (row["rep"], row["id"], row["condition"], row["target"], row["business_date"]) != (
                rep, i, condition, targets[i], state["business_date"]):
            raise ValueError("Inconsistent checkpoint rows.")
    if state["model_calls"] < sum(r["model_calls"] for r in rows):
        raise ValueError("Invalid cumulative model-call count.")
    return state, rows


class BusinessDateChanged(Exception):
    pass


def _execute(args, db, base, out, checkpoint):
    cases, targets, jobs, config = _selection(args, base)
    state, rows = _open_checkpoint(out, checkpoint, args.resume, config, jobs, targets)
    if args.max_calls < state["model_calls"]:
        raise ValueError("Budget below calls already consumed.")
    previously_complete = state["stopped"] == "complete" and len(rows) == len(jobs)
    state.update(max_calls=args.max_calls, stopped="running")
    saved = out.read_bytes()

    def check_day():
        today = business_today()
        if state["business_date"] is None:
            state["business_date"] = today.isoformat()
        if today.isoformat() != state["business_date"]:
            raise BusinessDateChanged
        return today

    def reserve():
        if state["model_calls"] >= args.max_calls:
            raise pool_run.BudgetExhausted
        check_day()
        # Reserve every HTTP attempt before it starts, including interrupted cases.
        state["model_calls"] += 1
        pool_run._save(checkpoint, state)

    token = chatgpt.before_request.set(reserve)
    try:
        ready = False
        for rep, i, condition in jobs[len(rows):]:
            if state["model_calls"] >= args.max_calls:
                raise pool_run.BudgetExhausted
            today = check_day()
            if not ready:
                pool_run._save(checkpoint, state)
                prepare_reader()
                ready = True
            vectors = ControlledCards(base, targets[i], condition)
            before = state["model_calls"]
            row = pool_run.run_case(db, cases[i], **PROFILE, vectors=vectors, today=today)
            state["model_calls"] = max(state["model_calls"], before + row["model_calls"])
            if row["business_date"] != state["business_date"]:
                raise BusinessDateChanged
            if vectors.last is None or row["id"] != i:
                raise RuntimeError("Missing controlled retrieval or wrong case returned.")
            rank = vectors.last["target_rank_default"]
            row.update(condition=condition, rep=rep, target=targets[i], target_in_default=rank is not None,
                       target_rank_default=rank, candidates=vectors.last["ids"])
            rows.append(row)
            # Avoid leaving a partial JSON line when an interrupted case is resumed.
            line = json.dumps(row, ensure_ascii=False, default=json_scalar, allow_nan=False)
            saved += (line + "\n").encode("utf-8")
            atomic_write(out, saved)
            pool_run._save(checkpoint, state)
        if not previously_complete:
            check_day()
        state["stopped"] = "complete"
    except pool_run.BudgetExhausted:
        state["stopped"] = "budget"
    except BusinessDateChanged:
        state["stopped"] = "business_date"
    except BaseException:
        state["stopped"] = "error"
        raise
    finally:
        chatgpt.before_request.reset(token)
        pool_run._save(checkpoint, state)
    print(json.dumps(dict(stopped=state["stopped"], rows=len(rows), planned=len(jobs),
                          model_calls=state["model_calls"], business_date=state["business_date"])))


def run(args) -> None:
    if examples.enabled() or probes.enabled():
        raise ValueError("Disable both examples and probes before the ablation.")
    out = Path(args.out).resolve()
    if not out.is_relative_to(PRIVATE.resolve()) or out.suffix != ".jsonl":
        raise ValueError("Keep raw JSONL under var/.")
    if args.max_calls < 1:
        raise ValueError("A positive call budget is required.")
    checkpoint = out.with_suffix(".checkpoint.json")
    for path in (out, checkpoint):
        pool_run._check_output(path, Path(args.labels), DEFAULT_TUNE)
    with pool_lock(out), read_index(DEFAULT_INDEX) as db:
        base = WebRetrieval("hybrid", DEFAULT_INDEX).for_index(db)
        _execute(args, db, base, out, checkpoint)


PLANNERS = {"rules", "natural", "catalog", "chatgpt", "model", None}
OUTCOMES = {"match", "wrong_status", "no_answer", "wrong_rows", "wrong_order", "wrong_values", "wrong_fields"}
SCOPES = {"captured_sql", "reply", "live_catalog", "no_saved_plan", "different_compilation", "timeout"}


def export(rows) -> list[dict]:
    """Project raw results onto the only public columns and validate category values."""
    public = []
    for row in rows:
        rank = row["target_rank_default"]
        scope = row["witness"]["scope"]
        if (row["condition"] not in CONDITIONS or row["planner"] not in PLANNERS
                or row["outcome"] not in OUTCOMES or scope not in SCOPES
                or type(row["rep"]) is not int or row["rep"] < 1
                or type(row["model_calls"]) is not int or row["model_calls"] < 0
                or type(row["strict"]) is not bool or (row["strict"] and row["outcome"] != "match")
                or (rank is not None and (type(rank) is not int or not 1 <= rank <= 5))
                or row["target_in_default"] is not (rank is not None)):
            raise ValueError("Invalid ablation category, flag, rank or count.")
        public.append(dict(case=pool_run._mask(row["id"]), condition=row["condition"], rep=row["rep"],
                           target_in_default=int(row["target_in_default"]), target_rank_default=rank,
                           planner=row["planner"], outcome=row["outcome"], strict=int(row["strict"]),
                           witness_scope=scope, model_calls=row["model_calls"]))
    return public


def _paired(differences):
    """Resample whole questions. Linear percentile endpoints, two-sided exact sign test."""
    n = len(differences)
    wins = sum(d > 0 for d in differences)
    losses = sum(d < 0 for d in differences)
    discordant = wins + losses
    tail = sum(comb(discordant, i) for i in range(min(wins, losses) + 1))
    p = min(1.0, 2 * tail / (2 ** discordant))
    rng = random.Random(2026)
    samples = [fmean(rng.choices(differences, k=n)) for _ in range(10_000)]
    cuts = quantiles(samples, n=40, method="inclusive")
    return dict(n=n, value=fmean(differences), lo=cuts[0], hi=cuts[-1], wins=wins, losses=losses, p=p)


def _route(row):
    # The catalog executor is shared by fixed plans and model-generated table plans.
    if row["planner"] == "rules":
        return "rules"
    if row["planner"] == "catalog":
        return "model" if row["model_calls"] else "rules"
    if row["planner"] or row["model_calls"]:
        return "model"
    return "unknown"


def analyze(rows) -> list[dict]:
    """Preregistered two-round analysis. All p-values are exploratory and unadjusted."""
    rows = list(rows)
    if not rows or len({r.get("business_date") for r in rows}) != 1:
        raise ValueError("Expected a nonempty single-business-day run.")
    if "id" in rows[0]:
        rows = export(rows)
    by_case = defaultdict(dict)
    ranks = {}
    for row in rows:
        i = row["case"]
        key = row["condition"], row["rep"]
        rank = row["target_rank_default"]
        if (key in by_case[i] or ranks.setdefault(i, rank) != rank
                or row["target_in_default"] != (rank is not None)):
            raise ValueError("Duplicate observation or inconsistent default retrieval.")
        by_case[i][key] = row
    required = {(c, rep) for c in CONDITIONS for rep in (1, 2)}
    if any(set(block) != required for block in by_case.values()):
        raise ValueError("Each case needs all four conditions in both rounds.")
    paired = [by_case[i] for i in sorted(by_case) if ranks[i] is not None]
    if not paired:
        raise ValueError("No targets entered the default top five.")
    summary = []

    def add(metric, condition, **fields):
        entry = dict(metric=metric, condition=condition, reference="", planner="", n=None, count=None,
                     value=None, lo=None, hi=None, wins=None, losses=None, p=None)
        entry.update(fields)
        summary.append(entry)

    def rate(block, condition, criterion):
        pair = [block[condition, rep] for rep in (1, 2)]
        if criterion == "ordinary":
            return sum(r["outcome"] == "match" for r in pair) / 2
        return sum(r["strict"] for r in pair) / 2

    for criterion in ("ordinary", "strict"):
        for left, right in (("default", "drop"), ("top1", "default"), ("only", "default")):
            diffs = [rate(b, left, criterion) - rate(b, right, criterion) for b in paired]
            add(criterion, left, reference=right, **_paired(diffs))

    # Coverage, planner frequencies and repeat disagreement use the whole labelled cohort.
    for condition in CONDITIONS:
        arm = [r for r in rows if r["condition"] == condition]
        routes = Counter(_route(r) for r in arm)
        for planner in ("rules", "model", "unknown"):
            if planner != "unknown" or routes[planner]:
                add("planner", condition, planner=planner, n=len(arm), count=routes[planner],
                    value=routes[planner] / len(arm))
        changed = sum(rate(block, condition, "ordinary") == 0.5 for block in by_case.values())
        add("repeat_disagreement", condition, n=len(by_case), count=changed, value=changed / len(by_case))
        if condition == "default":
            matches = [r for r in arm if r["outcome"] == "match"]
            covered = sum(r["witness_scope"] == "captured_sql" for r in matches)
            add("witness", condition, n=len(matches), count=covered,
                value=covered / len(matches) if matches else None)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--labels", type=Path, required=True)
    parser.add_argument("--reps", type=int, default=2)
    parser.add_argument("--seed", type=int, default=2026)
    parser.add_argument("--max-calls", type=int, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--sample", type=int, help="Use a seeded subset for a separate smoke test.")
    parser.add_argument("--resume", action="store_true")
    run(parser.parse_args(argv))


if __name__ == "__main__":
    main()
