"""Group review events into candidate questions for independent SQL reconciliation."""
import argparse
from datetime import date, datetime, time
from itertools import chain
import json
from pathlib import Path
import sys
from contextlib import ExitStack
from typing import Iterable
from zoneinfo import ZoneInfo

BUSINESS_ZONE = ZoneInfo("America/New_York")


def boundary(value):
    if value is None:
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        value = datetime.combine(value, time.min)
    return value if value.tzinfo else value.replace(tzinfo=BUSINESS_ZONE)


def reasons(event):
    yield from event.get("issues", [])
    for step in event.get("trace", []):
        for issue in step.get("issues", []):
            yield issue.get("message")
        review = step.get("review") or {}
        if review.get("verdict") in ("revise", "unsure"):
            yield review.get("reason")


def candidates(lines: Iterable[str], *, since: date | None = None, until: datetime | None = None) -> list[dict]:
    start, end = boundary(since), boundary(until)
    grouped = {}
    bad = 0
    for line in lines:
        try:
            event = json.loads(line)
            if isinstance(event, dict) and "outcome" in event and "status" not in event:
                continue
            at = boundary(datetime.fromisoformat(event["time"]))
            question = (event.get("effective_question") or event["question"]).strip()
            rid, status = event["id"], event["status"]
            if not question or not isinstance(rid, str) or status not in {
                    "passed", "warned", "doubtful", "blocked", "unreviewed", "skipped"}:
                raise ValueError("Invalid review record")
            if not isinstance(event.get("issues", []), list) or not isinstance(event.get("trace", []), list):
                raise ValueError("Invalid review details")
            event_reasons = [r for r in reasons(event) if isinstance(r, str) and r.strip()]
        except (KeyError, TypeError, ValueError, AttributeError):
            bad += 1
            continue
        if (start and at < start) or (end and at >= end):
            continue
        entry = grouped.setdefault(question, dict(group="agent-candidates", question=question, count=0,
                                   statuses={}, reasons=[], request_ids=[], fields={}, sql="", params=[], first=at))
        entry["first"] = min(entry["first"], at)
        entry["count"] += 1
        entry["statuses"][status] = entry["statuses"].get(status, 0) + 1
        for key, values in (("reasons", event_reasons), ("request_ids", [rid])):
            for value in values:
                if len(entry[key]) < 5 and value not in entry[key]:
                    entry[key].append(value)
    if bad:
        print(f"Skipped {bad} malformed review record(s).", file=sys.stderr)
    ordered = sorted(grouped.values(), key=lambda e: (-e["count"], e["first"]))
    for number, entry in enumerate(ordered, start=1):
        del entry["first"]
        entry["id"] = f"C{number}"
    return ordered


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log", type=Path, action="append", required=True)
    parser.add_argument("--since", type=datetime.fromisoformat, help="Inclusive ISO date/time (New York by default)")
    parser.add_argument("--until", type=datetime.fromisoformat, help="Exclusive ISO date/time")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    with ExitStack() as stack:
        logs = [stack.enter_context(p.open(encoding="utf-8-sig")) for p in args.log]
        result = candidates(chain.from_iterable(logs), since=args.since, until=args.until)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{len(result)} candidates")


if __name__ == "__main__":
    main()
