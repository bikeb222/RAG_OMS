"""Build GitHub and offline evaluation pages from the public evidence only."""
import csv
from html import escape
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "source/data"
OUT = ROOT / "results"


def rows(name):
    with (DATA / (name + ".csv")).open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def saved(name):
    return json.loads((OUT / name).read_text(encoding="utf-8"))


def ratio(n, d):
    return f"{n}/{d} ({100 * int(n) / int(d):.1f}%)"


def report():
    scores = {(r["pool"], r["phase"]): r for r in rows("scores")}
    order = [("tune100", "Development sample"), ("holdout", "Held-out originals"),
             ("paraphrases", "Sealed paraphrases")]
    performance = []
    for key, label in order:
        after = scores[key, "after"]
        before = scores.get((key, "before"))
        total = after["total"]
        performance.append([label, ratio(after["correct"], total),
                            ratio(after["strict_correct"], total),
                            ratio(before["strict_correct"], total) if before else "Unavailable"])
    totals = [scores[key, "after"] for key in ("holdout", "paraphrases")]
    n, ordinary, strict = [sum(int(r[field]) for r in totals) for field in ("total", "correct", "strict_correct")]
    assert ordinary - strict == len(rows("flag_audit"))
    pairs = next(r for r in rows("paired_tests") if r["pool"] == "combined" and r["criterion"] == "strict")
    assert int(pairs["after"]) == strict and int(pairs["n"]) == n
    performance.append(["Both sealed sets", ratio(ordinary, n), ratio(strict, n), ratio(pairs["before"], n)])
    paper = {r["method"]: r for r in rows("retrieval_extras") if r["index"] == "local"}
    demo = saved("demo-retrieval.json")
    assert demo["cases_sha256_lf"] == json.loads((DATA / "evidence.json").read_text(encoding="utf-8"))["questions_sha256_lf"]
    retrieval = []
    for key, label in [("bm25", "BM25"), ("vector", "E5"), ("rrf", "Rank fusion")]:
        p, d = paper[key], demo["methods"][key]
        assert int(p["n"]) == d["total"] == len(demo["observations"])
        assert sum(bool(x[key]["target_rank"]) for x in demo["observations"]) == d["hits"]
        retrieval.append([label, ratio(p["top1"], p["n"]), ratio(p["top5"], p["n"]),
                          ratio(d["top1"], d["total"]), ratio(d["hits"], d["total"])])
    runs = [r for r in rows("ablation") if r["target_in_default"] == "1"]
    variants = []
    for key, label in [("default", "Default list"), ("top1", "First card only"),
                       ("drop", "Exclude the specified card"), ("only", "Specified card only")]:
        group = [r for r in runs if r["condition"] == key]
        assert len({r["case"] for r in group}) == 38 and len(group) == 76
        matched = sum(r["outcome"] == "match" for r in group)
        passed = sum(int(r["strict"]) for r in group)
        variants.append([label, ratio(matched, len(group)), ratio(passed, len(group)),
                         str(sum(r["outcome"] == "no_answer" for r in group))])
    rules = [r for r in rows("rule_prefixes") if r["method"] == "rrf" and r["expected"] == "answered"]
    depths = []
    for k in range(1, 6):
        group = [r for r in rules if int(r["k"]) == k]
        assert len(group) == 50
        depths.append(ratio(sum(int(r["match"]) for r in group), len(group)))
    browser = [[r["group"], r["arm"], ratio(r["correct"], r["total"]), r["calls"],
                f'{float(r["p50"]):.2f}'] for r in rows("web")]
    accept = saved("demo-acceptance.json")
    return [
        ("Archived answer quality",
         f"The revised configuration returned {ordinary} ordinary matches across {n} sealed questions. "
         f"Of these, {strict} passed strict scoring and {ordinary - strict} warrant review. An ordinary match agrees with "
         "the reference result or expected response. A strict pass also has no recorded failure on synthetic records.",
         ["Question set", "Revised ordinary", "Revised strict", "Earlier strict"], performance,
         "The final row combines the preceding two sets. Each configuration ran once per sealed question. "
         "The 100 development questions came from a pool of 130 and do not enter the sealed comparison.",
         [("scores.csv", "../source/data/scores.csv"), ("Paired tests", "../source/data/paired_tests.csv"),
          ("Flag histories", "../source/data/flag_audit.csv")]),
        ("Retrieval on 40 questions",
         "Each method ranks business definitions for the same 40 Chinese questions. The study used the original index. "
         "The public demo builds a smaller index from synthetic tables and the 18 released cards.",
         ["Method", "Study first", "Study top 5", "Demo first", "Demo top 5"], retrieval,
         "The public demo retrieved the target in the first five on 39 questions. The original index did so on all 40. "
         "A hit measures retrieval and does not establish that a query used the right calculation.",
         [("Study rankings", "../source/data/retrieval_extras.csv"), ("Public demo run", "demo-retrieval.json")]),
        ("Fixed rules on 50 supported requests",
         "Each column gives the number of correct answers when the planner received up to that many ranked cards.",
         ["1 card", "2 cards", "3 cards", "4 cards", "5 cards"], [depths],
         f"This set differs from the retrieval questions. On a separate synthetic acceptance suite, the public demo passed "
         f'{accept["passed"]} of {accept["total"]} cases.',
         [("Rule observations", "../source/data/rule_prefixes.csv"), ("Acceptance checks", "demo-acceptance.json")]),
        ("Model planning with different candidate lists",
         "The experiment recorded 336 runs across 42 development questions and four conditions. "
         "The paired comparison covers the 38 questions whose default list included the specified card, with two rounds per question.",
         ["Condition", "Ordinary matches", "Strict passes", "No answer"], variants,
         "Excluding the specified card changed ordinary matches by −7.9 percentage points relative to the default. "
         "The 95% interval from −17.1 to 0.0 includes zero. The paired CSV expresses this contrast in the opposite direction.",
         [("Anonymized runs", "../source/data/ablation.csv"), ("Paired estimates", "../source/data/ablation_summary.csv")]),
        ("Browser evaluations",
         "These studies measured answer correctness in the browser. Compare arms within a study. The spot check used a separate model profile.",
         ["Study", "Configuration", "Correct", "Model calls", "Median seconds"], browser,
         "Repeated submissions can give different answers. The repeated probe study changed correctness on 4 of 20 questions with probes off and 5 of 20 with probes on.",
         [("Browser scores", "../source/data/web.csv"), ("Per-case verdicts", "../source/data/browser_verdicts.csv")])
    ]


def main():
    title = "OMS-RAG evaluation results"
    intro = ("The project evaluated search, planning and verification using a pretrained E5 encoder and language models. "
             "The tuning work changed prompts, rules and retrieval settings. The evaluations used existing model weights.")
    md = [f"# {title}", intro, "[Project overview](../README.md) · [Full paper](../paper/OMS-RAG-Paper.pdf) · [Offline report](index.html)"]
    body = []
    for i, (head, lead, labels, data, note, links) in enumerate(report(), 1):
        lines = ["| " + " | ".join(line) + " |" for line in [labels, ["---"] + ["---:"] * (len(labels) - 1), *data]]
        md.extend(["## " + head, lead, "\n".join(lines), note, " · ".join(f"[{label}]({url})" for label, url in links)])
        cols = "".join(f'<th scope="col">{escape(x)}</th>' for x in labels)
        table = []
        for row in data:
            table.append("<tr>" + "".join(f'<td>{escape(x)}</td>' for x in row) + "</tr>")
        anchors = " · ".join(f'<a href="{url}">{label}</a>' for label, url in links)
        body.append(f'<section><h2><span>{i:02}</span>{head}</h2><p>{lead}</p>'
                    f'<div class="scroll"><table><thead><tr>{cols}</tr></thead><tbody>{"".join(table)}</tbody></table></div>'
                    f'<p>{note}</p><footer>{anchors}</footer></section>')
    css = """
    :root{color-scheme:light}*{box-sizing:border-box}body{margin:0;background:#f9faf7;color:#18362e;
    font:16px/1.6 "Segoe UI",Arial,sans-serif}main{max-width:1050px;margin:auto;padding:48px 28px}
    h1{font-size:clamp(32px,5vw,54px);letter-spacing:-.04em;line-height:1.14;margin:12px 0}
    h2{line-height:1.3;font-size:24px;margin:0}span{color:#1d7961;margin-right:18px;font:17px monospace}
    p{max-width:88ch;color:#3b514b;margin:14px 0}section{border-top:1px solid #c8d9ce;padding:30px 0}
    nav{margin:12px 0 28px}a{color:#115b4b;text-underline-offset:4px}a:hover{color:#062}
    .scroll{overflow-x:auto}table{background:white;border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}
    th,td{padding:11px 15px;text-align:right;white-space:nowrap;border-bottom:1px solid #e1e9e3}
    th{color:white;background:#174d40;font-size:14px}td:first-child,th:first-child{text-align:left}
    section:first-of-type tr:last-child td,section:nth-of-type(2) tr:last-child td{background:#e2f3ea;color:#154d3d;font-weight:650}
    footer{font-size:14px}small{font-weight:600;color:#23725a;letter-spacing:.09em}
    @media(max-width:640px){main{padding:24px 16px}td,th{font-size:14px;padding:8px}h2{font-size:21px}}
    @media print{body{font-size:11pt}main{padding:0}section{break-inside:avoid}th{color:#10362b}td,th{font-size:9pt;padding:5px}}
    """
    html = (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{title}</title><style>{css}</style></head><body><main><small>GUOWEI ZHAO / DECEMBER 2026</small>'
            f'<h1>{title}</h1><p>{intro}</p><nav><a href="../paper/OMS-RAG-Paper.pdf">Read the paper</a> · '
            '<a href="../presentation/OMS-RAG.html">Play the presentation</a></nav>' + "\n".join(body) + '</main></body></html>')
    for name, content in (("README.md", "\n\n".join(md)), ("index.html", html)):
        (OUT / name).write_text(content + "\n", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
