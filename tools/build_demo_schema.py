"""Regenerate the public field dictionary from the SQLite demonstration schema."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3

ROOT = Path(__file__).resolve().parents[1]


def schema():
    tables = {}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript((ROOT / "oms_rag/demo.sql").read_text(encoding="utf-8"))
        for (name,) in db.execute("SELECT name FROM dbo.sqlite_master WHERE type = 'table' ORDER BY name"):
            rows = db.execute("SELECT cid, name, type, [notnull], pk FROM pragma_table_info(?, 'dbo') ORDER BY cid",
                              (name,)).fetchall()
            primary = [r[1] for r in sorted(rows, key=lambda row: row[4]) if r[4]]
            columns = [[i + 1, field, kind or "TEXT", "NO" if required or pk else "YES"]
                       for i, field, kind, required, pk in rows]
            tables["dbo." + name] = {"schema": {"primary_key": primary, "columns": columns}}
    return {"说明": {"字段行格式": ["Ordinal", "Column", "Type", "Nullable"]}, "tables": tables}


if __name__ == "__main__":
    target = ROOT / "knowledge/demo.json"
    target.parent.mkdir(exist_ok=True, parents=True)
    target.write_text(json.dumps(schema(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    print("Wrote", target)
