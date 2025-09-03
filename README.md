NL→SQL Assistant for MySQL (Read-only)

Overview
- Converts natural language to safe MySQL SELECT queries using `langchain_ollama.OllamaLLM`.
- Enforces strict read-only rules and auto-LIMIT.
- Provides a CLI and an MCP stdio server exposing read-only database tools.

Prerequisites
- Python 3.11+
- MySQL instance accessible via SQLAlchemy URL
- Ollama running with model `llama3.2` (or another installed model)

Environment Variables
- MYSQL_URL: e.g. `mysql+pymysql://root:@localhost:3306/test_01`
- LLM_MODEL: default `llama3.2` (can override via CLI)
- DEFAULT_LIMIT: default 50
- OUTPUT_DIR: default `./outputs`

Install
```bash
python -m venv .venv && source .venv/bin/activate  # PowerShell: .venv\\Scripts\\Activate.ps1
pip install -r requirements.txt
```

Run (Linux)
```bash
export MYSQL_URL="mysql+pymysql://root:@localhost:3306/test_01"
export LLM_MODEL="llama3.2"
python app.py --model llama3.2
```

Run (Windows PowerShell)
```powershell
$env:MYSQL_URL="mysql+pymysql://root:@localhost:3306/test_01"
$env:LLM_MODEL="llama3.2"
python app.py --model llama3.2
```

CLI Usage
- Single question: `python app.py -q "how many employees in sales department?"`
- Interactive: run without `-q`, type queries, `exit` to quit.

MCP Server
- Start: `python mcp_sql_server.py`
- Transport: stdio
- Tools (JSON strings returned):
  - get_schema()
  - describe_table(table)
  - find_tables(keyword), find_columns(keyword)
  - sample_rows(table, limit)
  - distinct_values(table, column, limit)
  - suggest_joins(table_a, table_b)
  - join_path(source_table, target_table)
  - run_sql(sql)  [SELECT-only + LIMIT]
  - explain_sql(sql)
  - data_profile(table)
  - export(sql, format='csv'|'json', limit=1000) -> absolute path in `./outputs`
  - save_query(name, sql), run_saved_query(name)
  - get_synonyms(), upsert_synonym(alias, canonical)
  - set_database(name)
  - set_default_limit(n)
  - health_check()

Safety
- Only single SELECT statements are allowed. DDL/DML are rejected.
- LIMIT auto-added if missing.
- MCP `run_sql` and `export` re-check safety and inject LIMITs.

Examples (manual acceptance)
- App:
  - "how many employees in sales department?" → SHORT_ANSWER number
  - "skills for ID 1079" → TABLE with columns skill_name/skill_level
  - "top 5 highest salaries with departments" → TABLE 5 rows
  - "performance summary for Omid Shahbazi" → scalar or small table
  - "recommend for HR" → ANALYTICAL narrative
- MCP:
  - get_schema, describe_table("employe"), find_tables("depart"), distinct_values("departments","name",50)
  - suggest_joins("employe","departments"), run_sql("SELECT COUNT(*) FROM employe")
  - export a SELECT to CSV/JSON and verify `./outputs` file path

Limitations
- LLM generations may require retries; strict guards are enforced.
- Schema/table names may differ; examples assume `employees`, `departments`, etc.
