"""Bounded execute, check and replan loop for the read-only OMS entry points."""
from dataclasses import asdict
from datetime import date
import os

from . import probes, sales
from .answer import answer
from .checks import check_result
from .critic import review
from .crosscheck import crosscheck

MODES = ("off", "checks", "full")
MAX_ROUNDS = 3


def agent_mode(value: str | None = None) -> str:
    mode = os.getenv("OMS_RAG_AGENT", "checks") if value is None else value
    if mode not in MODES:
        raise ValueError("OMS_RAG_AGENT 只能是 off、checks 或 full。")
    return mode


def run(db, question: str, target: str, *, mode: str, answer_fn=answer, topic_vectors=None,
        previous_result=None, analysis_plan=None, on_plan=None, today: date | None = None,
        max_rounds: int = MAX_ROUNDS, planner: str = "natural") -> dict:
    mode = agent_mode(mode)
    if not 1 <= max_rounds <= MAX_ROUNDS:
        raise ValueError("max_rounds 必须在 1 到 3 之间。")
    options = dict(planner=planner, topic_vectors=topic_vectors, on_plan=on_plan,
                   analysis_plan=analysis_plan, previous_result=previous_result)
    with probes.question_scope(target):
        result = answer_fn(db, question, target, **options)
        if mode == "off":
            return result
        today = today or sales.business_today()
        en = sales.english_question(question)
        trace, seen, messages = [], [], []
        status, reason = "skipped", ""
        attempt = result
        for round_no in range(1, max_rounds + 1):
            step = dict(round=round_no, probes=attempt.get("probes", []))
            trace.append(step)
            if attempt["status"] != "answered":
                step["status"] = attempt["status"]
                if attempt.get("validation") == "timeout":
                    result, status = attempt, "skipped"
                break
            plan = attempt.get("query_plan")
            identity = (attempt.get("intent"), plan)
            if identity in seen:
                step["no_progress"] = True
                break
            seen.append(identity)
            result = attempt
            issues = check_result(question, result, today=today) + crosscheck(result, target, question=question)
            blocks = [i.message for i in issues if i.severity == "block"]
            verdict = review(question, result, today=today, issues=issues) if mode == "full" and not blocks else None
            step.update(intent=result.get("intent"), query_plan=plan, issues=[asdict(i) for i in issues],
                        review=asdict(verdict) if verdict else None)
            messages = [i.message for i in issues]
            if blocks:
                status = "blocked"
                reason = ("; " if en else "；").join(blocks)
            elif verdict and verdict.verdict == "revise":
                status, reason = "doubtful", verdict.reason
                messages.append(reason)
            else:
                if verdict and verdict.verdict == "unsure":
                    status = "unreviewed"
                    messages.append(verdict.reason)
                else:
                    status = "warned" if messages else "passed"
                break
            if round_no == max_rounds or analysis_plan is not None:
                break
            attempt = answer_fn(db, question, target, **options, feedback=dict(reason=reason[:500], previous_plan=plan))

    result = dict(result)
    if status == "blocked":
        for key in ("rows", "truncated", "tsql", "parameters"):
            result.pop(key, None)
        result.update(status="clarify", message=(f"Automatic check failed: {reason}. Please clarify or rephrase the request."
                      if en else f"自动核对未通过：{reason}。请补充或改写查询条件。"))
    elif status == "doubtful":
        prefix = f"⚠ Review flagged this result: {reason}. " if en else f"⚠ 复核认为结果可能不符：{reason}。"
        result["message"] = prefix + result["message"]
    result["verification"] = dict(mode=mode, status=status, rounds=len(trace), issues=messages, trace=trace)
    return result
