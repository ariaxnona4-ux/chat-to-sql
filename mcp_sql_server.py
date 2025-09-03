from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.inspection import inspect as sqlalchemy_inspect

from fastmcp import FastMCP


OUTPUT_DIR = Path(os.getenv("OUTPUT_DIR", "./outputs")).resolve()
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_LIMIT = int(os.getenv("DEFAULT_LIMIT", "50"))


def _engine(mysql_url: Optional[str] = None) -> Engine:
    url = mysql_url or os.getenv("MYSQL_URL")
    if not url:
        raise RuntimeError("MYSQL_URL is not set")
    return create_engine(url, pool_pre_ping=True)


def _schema(engine: Engine) -> Dict[str, Any]:
    inspector = sqlalchemy_inspect(engine)
    tables: Dict[str, Any] = {}
    for t in inspector.get_table_names():
        cols = [{"name": c["name"], "type": str(c["type"])} for c in inspector.get_columns(t)]
        fks = [
            {
                "constrained_columns": fk.get("constrained_columns", []),
                "referred_table": fk.get("referred_table"),
                "referred_columns": fk.get("referred_columns", []),
            }
            for fk in inspector.get_foreign_keys(t)
        ]
        pks = inspector.get_pk_constraint(t) or {}
        tables[t] = {"columns": cols, "foreign_keys": fks, "primary_key": pks.get("constrained_columns", [])}
    return {"tables": tables}


DDL_DML_PATTERN = re.compile(
    r"\b(INSERT|UPDATE|DELETE|CREATE|ALTER|DROP|TRUNCATE|REPLACE|MERGE|GRANT|REVOKE)\b",
    re.I,
)


def _ensure_select_only(sql: str) -> None:
    if DDL_DML_PATTERN.search(sql):
        raise ValueError("Only SELECT statements are allowed")
    # Single statement
    if ";" in sql.strip().rstrip(";"):
        raise ValueError("Exactly one SQL statement is allowed")
    if "select" not in sql.lower():
        raise ValueError("Only SELECT statements are allowed")
    if " from " not in sql.lower():
        raise ValueError("SELECT must include a FROM clause")


def _add_limit(sql: str, limit: int) -> str:
    return sql if re.search(r"\blimit\b\s*\d+", sql, re.I) else f"{sql.rstrip(';')} LIMIT {limit}"


app = FastMCP("nl2sql-mysql-readonly")


@app.tool()
def get_schema() -> str:
    engine = _engine()
    return json.dumps(_schema(engine))


@app.tool()
def describe_table(table: str) -> str:
    engine = _engine()
    sch = _schema(engine)
    info = sch.get("tables", {}).get(table)
    if not info:
        return json.dumps({"error": f"table {table} not found"})
    # approx row count best-effort
    count = None
    try:
        with engine.connect() as conn:
            rs = conn.execute(text(f"SELECT COUNT(*) FROM {table}"))
            count = int(list(rs.fetchone() or [0])[0])
    except Exception:
        count = None
    info = {**info, "approx_row_count": count}
    return json.dumps(info)


@app.tool()
def find_tables(keyword: str) -> str:
    engine = _engine()
    sch = _schema(engine)
    kw = keyword.lower()
    matches = [t for t in sch.get("tables", {}) if kw in t.lower()]
    return json.dumps(matches)


@app.tool()
def find_columns(keyword: str) -> str:
    engine = _engine()
    sch = _schema(engine)
    kw = keyword.lower()
    results: List[Tuple[str, str]] = []
    for t, info in sch.get("tables", {}).items():
        for c in info.get("columns", []):
            if kw in c["name"].lower():
                results.append((t, c["name"]))
    return json.dumps(results)


@app.tool()
def sample_rows(table: str, limit: int = 5) -> str:
    engine = _engine()
    try:
        with engine.connect() as conn:
            rs = conn.execute(text(f"SELECT * FROM {table} LIMIT {min(max(limit,1),100)}"))
            cols = list(rs.keys())
            rows = [dict(zip(cols, r)) for r in rs.fetchall()]
        return json.dumps({"columns": cols, "rows": rows})
    except Exception as e:
        return json.dumps({"error": str(e)})


@app.tool()
def distinct_values(table: str, column: str, limit: int = 50) -> str:
    engine = _engine()
    try:
        with engine.connect() as conn:
            rs = conn.execute(text(f"SELECT DISTINCT {column} FROM {table} WHERE {column} IS NOT NULL LIMIT {min(max(limit,1),200)}"))
            values = [list(r)[0] for r in rs.fetchall()]
        return json.dumps(values)
    except Exception as e:
        return json.dumps({"error": str(e)})


@app.tool()
def suggest_joins(table_a: str, table_b: str) -> str:
    engine = _engine()
    inspector = sqlalchemy_inspect(engine)
    suggestions: List[Dict[str, Any]] = []
    for t in inspector.get_table_names():
        for fk in inspector.get_foreign_keys(t):
            rt = fk.get("referred_table")
            if (t == table_a and rt == table_b) or (t == table_b and rt == table_a):
                suggestions.append(
                    {
                        "from_table": t,
                        "from_columns": fk.get("constrained_columns", []),
                        "to_table": rt,
                        "to_columns": fk.get("referred_columns", []),
                    }
                )
    return json.dumps(suggestions)


@app.tool()
def join_path(source_table: str, target_table: str) -> str:
    engine = _engine()
    inspector = sqlalchemy_inspect(engine)
    # Build FK graph
    graph: Dict[str, List[Tuple[str, Dict[str, Any]]]] = {}
    for t in inspector.get_table_names():
        graph.setdefault(t, [])
    for t in inspector.get_table_names():
        for fk in inspector.get_foreign_keys(t):
            rt = fk.get("referred_table")
            graph[t].append((rt, fk))
            graph.setdefault(rt, []).append((t, fk))
    # BFS
    from collections import deque
    q = deque([(source_table, [])])
    seen = {source_table}
    while q:
        node, path = q.popleft()
        if node == target_table:
            return json.dumps(path)
        for neigh, fkinfo in graph.get(node, []):
            if neigh not in seen:
                seen.add(neigh)
                q.append((neigh, path + [(node, neigh, fkinfo)]))
    return json.dumps([])


@app.tool()
def run_sql(sql: str) -> str:
    _ensure_select_only(sql)
    engine = _engine()
    sql_safe = _add_limit(sql, DEFAULT_LIMIT)
    try:
        with engine.connect() as conn:
            rs = conn.execute(text(sql_safe))
            cols = list(rs.keys())
            rows = [list(r) for r in rs.fetchall()]
        return json.dumps({"columns": cols, "rows": rows})
    except Exception as e:
        return json.dumps({"error": str(e)})


@app.tool()
def explain_sql(sql: str) -> str:
    _ensure_select_only(sql)
    engine = _engine()
    sql_safe = _add_limit(sql, DEFAULT_LIMIT)
    try:
        with engine.connect() as conn:
            rs = conn.execute(text(f"EXPLAIN {sql_safe}"))
            cols = list(rs.keys())
            rows = [list(r) for r in rs.fetchall()]
        return json.dumps({"columns": cols, "rows": rows})
    except Exception as e:
        return json.dumps({"error": str(e)})


@app.tool()
def data_profile(table: str) -> str:
    engine = _engine()
    inspector = sqlalchemy_inspect(engine)
    numeric_cols: List[str] = []
    for c in inspector.get_columns(table):
        t = str(c.get("type", "")).lower()
        if any(k in t for k in ["int", "dec", "num", "float", "double", "real"]):
            numeric_cols.append(c.get("name"))
    profile: Dict[str, Any] = {"table": table}
    try:
        with engine.connect() as conn:
            rs = conn.execute(text(f"SELECT COUNT(*) AS cnt FROM {table}"))
            profile["row_count"] = int(list(rs.fetchone() or [0])[0])
            for col in numeric_cols[:8]:
                rs = conn.execute(text(
                    f"SELECT MIN({col}) AS min_v, MAX({col}) AS max_v, AVG({col}) AS avg_v,"
                    f" SUM(CASE WHEN {col} IS NULL THEN 1 ELSE 0 END) AS nulls FROM {table}"
                ))
                min_v, max_v, avg_v, nulls = list(rs.fetchone() or [None, None, None, 0])
                profile[col] = {"min": min_v, "max": max_v, "avg": avg_v, "nulls": int(nulls or 0)}
        return json.dumps(profile)
    except Exception as e:
        return json.dumps({"error": str(e)})


@app.tool()
def export(sql: str, format: str = 'csv', limit: int = 1000) -> str:
    _ensure_select_only(sql)
    engine = _engine()
    sql_safe = _add_limit(sql, min(max(limit, 1), 100000))
    try:
        with engine.connect() as conn:
            rs = conn.execute(text(sql_safe))
            cols = list(rs.keys())
            rows = [list(r) for r in rs.fetchall()]
        if format not in {"csv", "json"}:
            return json.dumps({"error": "format must be 'csv' or 'json'"})
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        if format == "json":
            path = OUTPUT_DIR / "export.json"
            with path.open("w", encoding="utf-8") as f:
                json.dump({"columns": cols, "rows": rows}, f)
        else:
            path = OUTPUT_DIR / "export.csv"
            import csv

            with path.open("w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(cols)
                writer.writerows(rows)
        return json.dumps({"path": str(path.resolve())})
    except Exception as e:
        return json.dumps({"error": str(e)})


SYN_PATH = OUTPUT_DIR / "synonyms.json"


def _load_synonyms() -> Dict[str, str]:
    if SYN_PATH.exists():
        try:
            return json.loads(SYN_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def _save_synonyms(d: Dict[str, str]) -> None:
    SYN_PATH.write_text(json.dumps(d, indent=2), encoding="utf-8")


@app.tool()
def get_synonyms() -> str:
    return json.dumps(_load_synonyms())


@app.tool()
def upsert_synonym(alias: str, canonical: str) -> str:
    d = _load_synonyms()
    d[alias] = canonical
    _save_synonyms(d)
    return json.dumps({"ok": True})


@app.tool()
def save_query(name: str, sql: str) -> str:
    _ensure_select_only(sql)
    path = OUTPUT_DIR / f"{name}.sql"
    path.write_text(sql, encoding="utf-8")
    return json.dumps({"path": str(path.resolve())})


@app.tool()
def run_saved_query(name: str) -> str:
    path = OUTPUT_DIR / f"{name}.sql"
    if not path.exists():
        return json.dumps({"error": "not found"})
    sql = path.read_text(encoding="utf-8")
    return run_sql(sql)


@app.tool()
def set_database(name: str) -> str:
    url = os.getenv("MYSQL_URL")
    if not url:
        return json.dumps({"error": "MYSQL_URL not set"})
    # Replace database name (last path segment)
    try:
        prefix, current_db = url.rsplit("/", 1)
        new_url = f"{prefix}/{name}"
        os.environ["MYSQL_URL"] = new_url
        return json.dumps({"ok": True, "MYSQL_URL": new_url})
    except Exception as e:
        return json.dumps({"error": str(e)})


@app.tool()
def set_default_limit(n: int) -> str:
    n = int(n)
    if n <= 0:
        return json.dumps({"error": "limit must be positive"})
    os.environ["DEFAULT_LIMIT"] = str(n)
    return json.dumps({"ok": True, "DEFAULT_LIMIT": n})


@app.tool()
def health_check() -> str:
    try:
        engine = _engine()
        with engine.connect() as conn:
            rs = conn.execute(text("SELECT VERSION()"))
            version = list(rs.fetchone() or ["unknown"])[0]
        return json.dumps({"ok": True, "version": version})
    except Exception as e:
        return json.dumps({"ok": False, "error": str(e)})


if __name__ == "__main__":
    # Run MCP stdio server
    app.run(transport="stdio")

