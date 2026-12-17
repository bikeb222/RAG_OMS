"""Group unanswered questions and retrieve the nearest business cards for weekly review."""
import argparse
from collections.abc import Callable, Iterable
from contextlib import ExitStack
from datetime import date, datetime
from itertools import chain
import json
from pathlib import Path
import sys
from unicodedata import normalize

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oms_rag.knowledge import DEFAULT_INDEX, read_index, search
from tools.agent_candidates import boundary


def gaps(lines: Iterable[str], top_cards: Callable[[str], list[str]], *, since: date | None = None) -> list[dict]:
    start = boundary(since)
    grouped = {}
    for line in lines:
        try:
            event = json.loads(line)
            if not isinstance(event, dict) or event.get("outcome") not in ("clarify", "unsupported"):
                continue
            question = normalize("NFKC", event["effective_question"]).strip()
            request_id = event["id"]
            at = boundary(datetime.fromisoformat(event["time"]))
        except (KeyError, TypeError, ValueError):
            continue
        if not question or not isinstance(request_id, str) or (start and at < start):
            continue
        entry = grouped.setdefault(question, dict(question=question, count=0, outcomes={}, intents=[], request_ids=[]))
        if request_id in entry["request_ids"]:
            continue
        entry["count"] += 1
        outcome = event["outcome"]
        entry["outcomes"][outcome] = entry["outcomes"].get(outcome, 0) + 1
        entry["request_ids"].append(request_id)
        if (intent := event.get("intent")) and intent not in entry["intents"]:
            entry["intents"].append(intent)
    ranked = sorted(grouped.values(), key=lambda e: (-e["count"], e["question"]))
    for entry in ranked:
        entry["top_cards"] = top_cards(entry["question"])
    return ranked


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log", action="append", type=Path, required=True)
    parser.add_argument("--since", type=date.fromisoformat)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--index", type=Path, default=DEFAULT_INDEX)
    args = parser.parse_args()
    with ExitStack() as stack:
        db = stack.enter_context(read_index(args.index))
        logs = [stack.enter_context(path.open(encoding="utf-8-sig")) for path in args.log]
        ranked = gaps(chain.from_iterable(logs), lambda q: [c.id for c in search(db, q[:500], kind="topic", limit=3)],
                      since=args.since)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(ranked, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{len(ranked)} groups")


if __name__ == "__main__":
    main()
