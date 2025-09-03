from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

import sqlparse
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.inspection import inspect as sqlalchemy_inspect
from tabulate import tabulate

from langchain_ollama import OllamaLLM

import mcp_handler as prompts

try:
    import sqlglot
    from sqlglot import exp
except Exception:  # optional dependency
    sqlglot = None
    exp = None


DEFAULT_LIMIT = int(os.getenv("DEFAULT_LIMIT", "50"))


@dataclass
class ProcessResult:
    mode: str
    output: str
    sql_used: Optional[str] = None
    attempts: Optional[List[str]] = None


def _log(msg: str) -> None:
    print(msg, flush=True)


def _get_llm(model_name: Optional[str]) -> OllamaLLM:
    name = model_name or os.getenv("LLM_MODEL", "llama3.2")
    return OllamaLLM(model=name)


def _classify_mode(llm: OllamaLLM, question: str) -> str:
    prompt = prompts.create_mode_classification_prompt(question)
    label = (llm.invoke(prompt) or "").strip().upper()
    if label not in {"TABLE", "SHORT_ANSWER", "ANALYTICAL"}:
        # Heuristic fallback
        if re.search(r"how many|count|total|number of|avg|average|sum|min|max|top\\s*\\d+", question, re.I):
            return "SHORT_ANSWER" if re.search(r"^how many|count|total|number of", question, re.I) else "TABLE"
        if re.search(r"recommend|insight|improve|summary|analysis|advise|optimi(s|z)e", question, re.I):
            return "ANALYTICAL"
        if re.search(r"id\\s*\d+|list|show|find|which|who|what", question, re.I):
            return "TABLE"
        return "TABLE"
    return label


def _connect_engine(mysql_url: Optional[str] = None) -> Engine:
    url = mysql_url or os.getenv("MYSQL_URL")
    if not url:
        raise RuntimeError("MYSQL_URL is not set")
    # pool_pre_ping for robustness
    return create_engine(url, pool_pre_ping=True)


def _build_schema(engine: Engine) -> Dict[str, Any]:
    inspector = sqlalchemy_inspect(engine)
    tables: Dict[str, Any] = {}
    for table_name in inspector.get_table_names():
        cols = []
        for c in inspector.get_columns(table_name):
            cols.append({"name": c.get("name"), "type": str(c.get("type"))})
        fks = []
        for fk in inspector.get_foreign_keys(table_name):
            fks.append(
                {
                    "constrained_columns": fk.get("constrained_columns", []),
                    "referred_table": fk.get("referred_table"),
                    "referred_columns": fk.get("referred_columns", []),
                }
            )
        pks = inspector.get_pk_constraint(table_name) or {}
        tables[table_name] = {"columns": cols, "foreign_keys": fks, "primary_key": pks.get("constrained_columns", [])}
    return {"tables": tables}


def _collect_value_hints(engine: Engine) -> Dict[str, List[str]]:
    hints: Dict[str, List[str]] = {}
    conn = engine.connect()
    try:
        # departments names
        for table in ("departments", "department", "dept"):  # best-effort
            try:
                rs = conn.execute(text(f"SELECT DISTINCT name FROM {table} WHERE name IS NOT NULL LIMIT 50"))
                hints["departments.name"] = [str(r[0]) for r in rs]
                break
            except Exception:
                continue
        # sample names
        for first, last, table in (
            ("first_name", "last_name", "employees"),
            ("first", "last", "employees"),
        ):
            try:
                rs = conn.execute(text(f"SELECT {first}, {last} FROM {table} LIMIT 30"))
                hints["employees.full_name_samples"] = [f"{r[0]} {r[1]}".strip() for r in rs]
                break
            except Exception:
                continue
    finally:
        conn.close()
    return hints


def _extract_sql_from_text(text_block: str) -> str:
    m = re.search(r"```\s*sql\s*(.*?)```", text_block, re.S | re.I)
    if m:
        return m.group(1).strip().rstrip(";")
    # fallback: any fenced block
    m = re.search(r"```\s*(.*?)```", text_block, re.S)
    if m:
        return m.group(1).strip().rstrip(";")
    return text_block.strip().rstrip(";")


DDL_DML_PATTERN = re.compile(
    r"\b(INSERT|UPDATE|DELETE|CREATE|ALTER|DROP|TRUNCATE|REPLACE|MERGE|GRANT|REVOKE)\b",
    re.I,
)


def _ensure_select_only(sql: str) -> None:
    if DDL_DML_PATTERN.search(sql):
        raise ValueError("Only SELECT statements are allowed")
    statements = [s for s in sqlparse.split(sql) if s.strip()]
    if len(statements) != 1:
        raise ValueError("Exactly one SQL statement is allowed")
    parsed = sqlparse.parse(sql)[0]
    if parsed.get_type() != "SELECT":
        raise ValueError("Only SELECT statements are allowed")
    if " from " not in sql.lower():
        raise ValueError("SELECT must include a FROM clause")


def _has_limit(sql: str) -> bool:
    return bool(re.search(r"\blimit\b\s*\d+", sql, re.I))


def _add_limit_if_missing(sql: str, limit: int) -> str:
    return sql if _has_limit(sql) else f"{sql.rstrip(';')} LIMIT {limit}"


def _is_constant_select(sql: str) -> bool:
    sql_lower = sql.lower()
    if " from " in sql_lower or " where " in sql_lower:
        return False  # [Guard relaxed]
    tokens = sqlparse.parse(sql)[0].tokens
    # crude check: SELECT <literals only>
    text_only = re.sub(r"\s+", " ", sql_lower)
    return bool(re.match(r"select\s+[0-9'\"-]+(\s*,\s*[0-9'\"-]+)*\s*$", text_only))


def _execute_sql(engine: Engine, sql: str, timeout_s: int = 20) -> Tuple[List[str], List[Tuple[Any, ...]]]:
    sql_safe = _add_limit_if_missing(sql, DEFAULT_LIMIT)
    conn = engine.connect()
    try:
        # MySQL per-statement timeout can be set via MAX_EXECUTION_TIME hint for InnoDB if supported
        start = time.time()
        result = conn.execute(text(sql_safe))
        rows = result.fetchall()
        cols = list(result.keys())
        _ = time.time() - start
        return cols, rows
    finally:
        conn.close()


def _like_rewrite(sql: str) -> Optional[str]:
    # Basic heuristic: replace = 'text' with LIKE '%text%'
    replaced = re.sub(r"=\s*'([^']+)'", lambda m: f"LIKE '%{m.group(1)}%'", sql)
    if replaced != sql:
        return replaced
    return None


def _format_table(cols: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    if not rows:
        return "(no rows)"
    return tabulate(rows, headers=cols, tablefmt="github")


def _format_short_answer(cols: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    if not rows:
        return "(no rows)"
    # try name preference
    lower_cols = [c.lower() for c in cols]
    try:
        fi = lower_cols.index("first_name")
        li = lower_cols.index("last_name")
        return f"{rows[0][fi]} {rows[0][li]}".strip()
    except ValueError:
        pass
    for pref in ("name", "full_name", "email"):
        if pref in lower_cols:
            idx = lower_cols.index(pref)
            return str(rows[0][idx])
    return str(rows[0][0])


def _analytical_narrative(llm: OllamaLLM, question: str, engine: Engine, schema_json: Dict[str, Any]) -> str:
    # sample a couple of rows for up to 2 tables
    samples: Dict[str, List[Dict]] = {}
    conn = engine.connect()
    try:
        for table in list(schema_json.get("tables", {}).keys())[:2]:
            try:
                rs = conn.execute(text(f"SELECT * FROM {table} LIMIT 2"))
                cols = list(rs.keys())
                rows = rs.fetchall()
                samples[table] = [dict(zip(cols, r)) for r in rows]
            except Exception:
                continue
    finally:
        conn.close()
    p = prompts.create_analytical_prompt(question, schema_json, samples)
    return llm.invoke(p).strip()


def process_question(question: str, model_name: Optional[str] = None, mysql_url: Optional[str] = None) -> ProcessResult:
    llm = _get_llm(model_name)
    mode = _classify_mode(llm, question)
    _log(f"[Mode] {mode}")

    engine = _connect_engine(mysql_url)
    schema_json = _build_schema(engine)
    value_hints = _collect_value_hints(engine)

    if mode == "ANALYTICAL":
        narrative = _analytical_narrative(llm, question, engine, schema_json)
        return ProcessResult(mode=mode, output=narrative)

    # TABLE or SHORT_ANSWER
    gen_prompt = prompts.create_sql_generation_prompt(
        question=question,
        schema_json=schema_json,
        value_hints=value_hints,
        task_hints=None,
        default_limit=DEFAULT_LIMIT,
    )

    attempts: List[str] = []
    sql_text = _extract_sql_from_text(llm.invoke(gen_prompt))
    attempts.append(sql_text)
    _log(f"[SQL Attempts initial] {sql_text}")

    # Validate and maybe correct up to 2 retries
    for retry in range(0, 3):
        try:
            _ensure_select_only(sql_text)
            if _is_constant_select(sql_text):
                _log("[Guard relaxed] constant-like but has FROM/WHERE; proceeding" if (" from " in sql_text.lower() or " where " in sql_text.lower()) else "")
                if not (" from " in sql_text.lower() or " where " in sql_text.lower()):
                    raise ValueError("Refusing constant-only SELECT without FROM/WHERE")
            cols, rows = _execute_sql(engine, sql_text)
            break
        except Exception as e:
            error_msg = f"{e}"
            _log(f"[Error] {error_msg} for SQL: {sql_text}")
            if retry >= 2:
                cols, rows = [], []
                break
            corr_prompt = prompts.create_sql_correction_prompt(
                question=question,
                previous_sql=sql_text,
                error_message=error_msg,
                schema_json=schema_json,
                default_limit=DEFAULT_LIMIT,
            )
            sql_text = _extract_sql_from_text(llm.invoke(corr_prompt))
            attempts.append(sql_text)
            _log(f"[SQL Attempts retry {retry+1}] {sql_text}")

    # Zero-row handling: LIKE rewriter
    if not rows:
        rewritten = _like_rewrite(sql_text)
        if rewritten:
            try:
                cols, rows = _execute_sql(engine, rewritten)
                attempts.append(rewritten)
                _log(f"[SQL Attempts retry like] {rewritten}")
                sql_text = rewritten
            except Exception as e:
                _log(f"[Error] {e} for SQL: {rewritten}")

    # If still empty, return analytical suggestion
    if not rows:
        suggestion = _analytical_narrative(llm, f"No data found for: {question}. Suggest likely causes and alternative filters.", engine, schema_json)
        return ProcessResult(mode=mode, output=suggestion, sql_used=sql_text, attempts=attempts)

    # Formatting
    if mode == "TABLE":
        content = _format_table(cols, rows)
    else:
        content = _format_short_answer(cols, rows)
    return ProcessResult(mode=mode, output=content, sql_used=sql_text, attempts=attempts)


__all__ = ["process_question"]

