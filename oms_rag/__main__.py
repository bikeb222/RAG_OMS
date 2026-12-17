"""Command-line entry point. All commands default to local files."""

import argparse
from datetime import date, datetime, time
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import sys
from uuid import UUID

from .answer import answer
from .evaluation import DEFAULT_CASES, evaluate
from .knowledge import DEFAULT_INDEX, ROOT, build, default_source, read_index, search
from .retrieval_eval import DEFAULT_RETRIEVAL_CASES, evaluate_retrieval


def json_scalar(value):
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "0x" + bytes(value).hex()
    if isinstance(value, UUID):
        return str(value)
    raise TypeError(f"未处理的 SQL 类型 {type(value).__name__}")


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m oms_rag", description="OMS 只读自然语言问数")
    parser.add_argument("--index", type=Path, default=DEFAULT_INDEX, help="本地 SQLite 知识索引")
    commands = parser.add_subparsers(dest="command", required=True)
    ingest = commands.add_parser("build", help="从统一知识库构建或刷新索引")
    ingest.add_argument("--source", type=Path, default=default_source(), help="OMS 统一 JSON 文件")
    find = commands.add_parser("search", help="检索业务卡和表结构，附原文位置")
    find.add_argument("question")
    find.add_argument("--limit", type=int, default=5)
    find.add_argument("--kind", choices=("topic", "schema"))
    find.add_argument("--scope", help="项目名，例如 PO 或 product_explorer")
    ask = commands.add_parser("ask", help="预览 SQL、演示或显式执行 SQL Server 只读查询")
    ask.add_argument("question")
    ask.add_argument("--planner", choices=("natural", "rules", "chatgpt"), default="natural")
    ask.add_argument("--target", choices=("preview", "demo", "sqlserver"), default="preview")
    ask.add_argument("--export", type=Path, help="把完整结果写成 .xlsx 或 .pdf")
    ask.add_argument("--agent", choices=("off", "checks", "full"), default="off", help="自动核对模式")
    ask.add_argument("--retriever", choices=("bm25", "hybrid"), default="bm25")
    ask.add_argument("--model-dir", type=Path, default=ROOT / "var/e5-small")
    vectors = commands.add_parser("build-vectors", help="在知识索引旁构建本地 E5 业务卡索引")
    vectors.add_argument("--model-dir", type=Path, default=ROOT / "var/e5-small")
    check = commands.add_parser("evaluate", help="逐题验证召回、参数、行为和合成查询结果")
    check.add_argument("--planner", choices=("rules", "chatgpt"), default="rules")
    check.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    check.add_argument("--observations", action="store_true", help="输出每题的实际路径、结果、耗时和差异")
    retrieval = commands.add_parser("evaluate-retrieval", help="验证 BM25 前五条业务卡及表列召回")
    retrieval.add_argument("--cases", type=Path, default=DEFAULT_RETRIEVAL_CASES)
    retrieval.add_argument("--split", choices=("tune", "holdout"))
    retrieval.add_argument("--retriever", choices=("bm25", "hybrid"), default="bm25")
    retrieval.add_argument("--model-dir", type=Path, default=ROOT / "var/e5-small")
    args = parser.parse_args()
    try:
        if args.command == "build":
            result = build(args.source, args.index)
        else:
            with read_index(args.index) as db:
                topic_vectors = None
                if args.command == "build-vectors" or (args.command in {"ask", "evaluate-retrieval"} and args.retriever == "hybrid"):
                    try:
                        from .hybrid import LocalE5, TopicVectors, build_vectors
                    except ImportError as error:
                        raise ValueError("请先安装 requirements-hybrid.txt 中的本地向量依赖。") from error
                    path = args.index.with_suffix(".topics-e5.npz")
                    encoder = LocalE5(args.model_dir)
                    if args.command == "build-vectors":
                        stats = json.loads(db.execute("SELECT stats FROM meta").fetchone()[0])
                        build_vectors(encoder, path, stats["topics_sha256"])
                        result = {"index": str(path), "bytes": path.stat().st_size}
                    else:
                        topic_vectors = TopicVectors(encoder, path, db)
                if args.command == "search":
                    result = [doc.public() for doc in search(db, args.question, limit=args.limit,
                                                             kind=args.kind, scope=args.scope)]
                elif args.command == "ask":
                    if args.agent == "off":
                        result = answer(db, args.question, args.target, args.planner, topic_vectors=topic_vectors)
                    else:
                        from .agent import run
                        result = run(db, args.question, args.target, mode=args.agent, planner=args.planner,
                                     topic_vectors=topic_vectors)
                    if args.export:
                        result["export"] = export_result(result, args.question, args.target, args.export)
                elif args.command == "evaluate-retrieval":
                    result = evaluate_retrieval(db, args.cases, split=args.split, topic_vectors=topic_vectors)
                elif args.command == "evaluate":
                    result = evaluate(db, args.cases, args.planner, observations_enabled=args.observations)
        print(json.dumps(result, ensure_ascii=False, indent=2, default=json_scalar))
        return int(args.command == "evaluate" and bool(result["failures"]))
    except (OSError, ValueError, KeyError, RuntimeError, sqlite3.Error) as error:
        print(f"[OMS RAG] {error}", file=sys.stderr)
        return 1


def export_result(result, question, target, path):
    from .collect import spec_from_result
    from .export import build_export
    fmt = path.suffix.lower()
    if fmt not in {".xlsx", ".pdf"}:
        raise ValueError("--export 只支持 .xlsx 或 .pdf。")
    spec = spec_from_result(result, question, datetime.now().astimezone().isoformat(timespec="seconds"))
    if spec is None:
        raise ValueError("该结果没有可导出的数据行。")
    data, meta = build_export(spec, target, fmt[1:])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return {"path": str(path), "rows": meta.row_count, "capped": meta.capped}


if __name__ == "__main__":
    # Windows may choose the ANSI code page when stdout is captured by a pipe.
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
