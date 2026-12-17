"""Index the unified OMS snapshot and selected, source-linked business rules."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import unicodedata
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass


ROOT = Path(__file__).resolve().parent.parent
TOPICS = ROOT / "knowledge" / "topics.json"
DEFAULT_INDEX = ROOT / "var" / "knowledge.sqlite3"
APP_ID = 0x4F4D5352
INDEX_VERSION = 1
COLUMNS_PER_CHUNK = 20
WORDS = re.compile(r"[a-z0-9_]+|[\u3400-\u9fff]+")


def default_source() -> Path:
    return Path(os.environ.get("OMS_RAG_KNOWLEDGE") or ROOT / "knowledge" / "demo.json")


def terms(text: str) -> list[str]:
    """Keep OMS identifiers intact and split Chinese runs into overlapping pairs."""
    result = []
    for word in WORDS.findall(unicodedata.normalize("NFKC", text).lower()):
        if len(word) > 1 and "\u3400" <= word[0] <= "\u9fff":
            result.extend(word[i:i + 2] for i in range(len(word) - 1))
        else:
            result.append(word)
    return result


@dataclass(frozen=True)
class Document:
    id: str
    scope: str
    kind: str
    title: str
    body: str
    refs: list[str]

    def public(self) -> dict:
        return asdict(self)


def at_pointer(data: dict, pointer: str):
    value = data
    for key in pointer.removeprefix("/").split("/"):
        key = key.replace("~1", "/").replace("~0", "~")
        value = value[int(key)] if isinstance(value, list) else value[key]
    return value


def topic_documents(data: dict, topics: list[dict], filename: str):
    for topic in topics:
        refs = []
        facts = [topic["summary"]]
        for pointer in topic["pointers"]:
            try:
                value = at_pointer(data, pointer)
            except (IndexError, KeyError, TypeError, ValueError) as error:
                raise ValueError(f"{topic['id']} 的来源 {pointer} 已变化。") from error
            facts.append(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False))
            refs.append(f"{filename}#{pointer}")
        for table, required in topic.get("columns", {}).items():
            columns = data["tables"].get(table, {}).get("schema", {}).get("columns", [])
            missing = set(required) - {row[1] for row in columns}
            if missing:
                raise ValueError(f"{topic['id']} 在 {table} 中缺少字段 {sorted(missing)}。")
            refs.append(f"{filename}#/tables/{table}/schema/columns")
            facts.append(f"{table} ({', '.join(required)})")
        refs.extend(topic["code"])
        yield Document(topic["id"], topic["scope"], "topic", topic["title"],
                       "\n".join(facts), refs), topic["aliases"]


def schema_documents(data: dict, filename: str):
    for table, info in data["tables"].items():
        schema = info.get("schema")
        if not schema or not table.startswith("dbo.") or "backup" in table.lower():
            continue
        columns = schema["columns"]
        for start in range(0, len(columns), COLUMNS_PER_CHUNK):
            chunk = columns[start:start + COLUMNS_PER_CHUNK]
            lines = [f"{row[1]} {row[2]} | nullable={row[3]}" for row in chunk]
            title = f"{table} 字段 {chunk[0][1]} … {chunk[-1][1]}"
            refs = [f"{filename}#/tables/{table}/schema/columns/{i}"
                    for i in range(start, start + len(chunk))]
            body = f"{table} | 采集主键 {schema['primary_key']}\n" + "\n".join(lines)
            yield Document(f"schema:{table}:{start}", "OMS", "schema", title, body, refs), ""


def schema_evidence(db, required):
    """Resolve reviewed table/column requirements to their exact indexed chunks and source rows."""
    chunks, refs = [], []
    for table, fields in required.items():
        missing = set(fields)
        for doc_id, body, pointers in db.execute(
                "SELECT id,body,refs FROM docs WHERE kind='schema' AND id GLOB ? ORDER BY id",
                (f"schema:{table}:*",)):
            for line, ref in zip(body.splitlines()[1:], json.loads(pointers), strict=True):
                column = line.split()[0]
                if column in missing:
                    missing.remove(column)
                    refs.append(ref)
                    if doc_id not in chunks:
                        chunks.append(doc_id)
        if missing:
            raise ValueError(f"缺少 {table} 字段证据：{', '.join(sorted(missing))}，请重建知识索引。")
    return chunks, refs


def build(source: Path, index: Path, *, topics_path: Path = TOPICS) -> dict:
    if not source.is_file():
        raise ValueError(f"找不到统一知识库 {source}。请用 build --source 指定 JSON 文件。")
    raw = source.read_bytes()
    data = json.loads(raw.decode("utf-8-sig"))
    if data["说明"]["字段行格式"][:4] != ["Ordinal", "Column", "Type", "Nullable"]:
        raise ValueError("统一库的字段行格式已变化，请核对导入映射。")
    topics_raw = topics_path.read_bytes()
    topics = json.loads(topics_raw.decode("utf-8-sig"))
    table_schemas = {t: v["schema"] for t, v in data["tables"].items() if "schema" in v}
    documents = [*topic_documents(data, topics, source.name), *schema_documents(data, source.name)]
    stats = {
        "source": source.name,
        "source_sha256": hashlib.sha256(raw).hexdigest(),
        "topics_sha256": hashlib.sha256(topics_raw).hexdigest(),
        "source_tables": len(data["tables"]),
        "source_schema_tables": len(table_schemas),
        "source_schema_columns": sum(len(s["columns"]) for s in table_schemas.values()),
        "indexed_schema_tables": len({doc.id.split(":")[1] for doc, _ in documents if doc.kind == "schema"}),
        "business_topics": len(topics),
        "indexed_documents": len(documents),
    }
    index.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(index)) as db, db:
        # Commit the content, FTS rows and fingerprints together, including on rebuild.
        db.execute("BEGIN IMMEDIATE")
        app_id = db.execute("PRAGMA application_id").fetchone()[0]
        if app_id != APP_ID and (app_id or db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()):
            raise ValueError("该文件已有其他数据库内容，请选择 RAG 索引路径。")
        db.execute(f"PRAGMA application_id = {APP_ID}")
        db.execute(f"PRAGMA user_version = {INDEX_VERSION}")
        db.execute("CREATE TABLE IF NOT EXISTS meta (stats TEXT NOT NULL)")
        db.execute("""CREATE TABLE IF NOT EXISTS docs (
            id TEXT UNIQUE NOT NULL, scope TEXT NOT NULL, kind TEXT NOT NULL,
            title TEXT NOT NULL, body TEXT NOT NULL, refs TEXT NOT NULL)""")
        db.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS terms USING fts5(
            title_terms, body_terms, tokenize="unicode61 tokenchars '_'")""")
        db.execute("DELETE FROM meta")
        db.execute("DELETE FROM docs")
        db.execute("DELETE FROM terms")
        for doc, aliases in documents:
            row = db.execute("INSERT INTO docs VALUES (?, ?, ?, ?, ?, ?)",
                             (doc.id, doc.scope, doc.kind, doc.title, doc.body, json.dumps(doc.refs, ensure_ascii=False)))
            db.execute("INSERT INTO terms(rowid, title_terms, body_terms) VALUES (?, ?, ?)",
                       (row.lastrowid, " ".join(terms(f"{doc.title} {aliases}")), " ".join(terms(doc.body))))
        db.execute("INSERT INTO meta VALUES (?)", (json.dumps(stats, ensure_ascii=False),))
    return stats


@contextmanager
def read_index(index: Path):
    if not index.is_file():
        raise ValueError("尚无知识索引，请先运行 python -m oms_rag build。")
    with closing(sqlite3.connect(index.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        if (db.execute("PRAGMA application_id").fetchone()[0] != APP_ID or
                db.execute("PRAGMA user_version").fetchone()[0] != INDEX_VERSION):
            raise ValueError("索引格式不匹配，请使用 build 重建。")
        db.row_factory = sqlite3.Row
        yield db


def search(db: sqlite3.Connection, question: str, *, limit: int = 5,
           kind: str | None = None, scope: str | None = None) -> list[Document]:
    if not 1 <= limit <= 50 or not 1 <= len(question.strip()) <= 500:
        raise ValueError("请提供 1–500 个字符的问题，返回条数范围为 1–50。")
    words = dict.fromkeys(terms(question))
    if not words:
        return []
    criteria = ["terms MATCH ?"]
    params = [" OR ".join(f'"{word}"' for word in words)]
    for column, value in (("kind", kind), ("scope", scope)):
        if value:
            criteria.append(f"d.{column} = ?")
            params.append(value)
    rows = db.execute(f"""SELECT d.* FROM terms JOIN docs d ON terms.rowid = d.rowid
        WHERE {' AND '.join(criteria)}
        ORDER BY bm25(terms, 6.0, 1.0), d.id LIMIT ?""", (*params, limit))
    return [Document(r["id"], r["scope"], r["kind"], r["title"], r["body"], json.loads(r["refs"])) for r in rows]
