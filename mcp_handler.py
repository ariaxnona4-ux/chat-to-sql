"""
Prompt builders and few-shot examples for NL→SQL generation, correction, and analytical narratives.

This module centralizes prompt construction to keep the rest of the system clean.
"""
from __future__ import annotations

from typing import Dict, List, Optional


SYSTEM_RULES = (
    "You are a careful SQL generator for MySQL."
    " Always produce a single, read-only SELECT statement."
    " Rules:"
    " - MUST include a FROM clause."
    " - Exactly one statement; no multiple queries."
    " - Never use DDL/DML (no INSERT/UPDATE/DELETE/CREATE/ALTER/DROP/TRUNCATE)."
    " - Prefer case-insensitive matching; when uncertain, use LIKE with wildcards."
    " - Use COALESCE on aggregates to avoid NULLs."
    " - If no LIMIT is provided by the user, add LIMIT {{DEFAULT_LIMIT}}."
    " - Avoid SELECT *. Select relevant columns."
    " - Use single SELECT only; no CTEs unless necessary and still single statement."
)


def _format_schema(schema_json: Dict) -> str:
    lines: List[str] = []
    for table, info in schema_json.get("tables", {}).items():
        cols = ", ".join([f"{c['name']}:{c.get('type','')}" for c in info.get("columns", [])])
        lines.append(f"- {table}: {cols}")
    return "\n".join(lines) if lines else "(no schema)"


def _format_value_hints(value_hints: Dict[str, List[str]] | None) -> str:
    if not value_hints:
        return "(none)"
    parts: List[str] = []
    for key, values in value_hints.items():
        shown = ", ".join(values[:20])
        parts.append(f"{key}: {shown}")
    return "\n".join(parts)


def _format_task_hints(task_hints: Dict[str, str] | None) -> str:
    if not task_hints:
        return "(none)"
    return "\n".join([f"- {k}: {v}" for k, v in task_hints.items()])


def _sql_few_shots() -> str:
    """Return concise few-shot examples covering the required scenarios."""
    return (
        "Example 1: Count employees in a department (case-insensitive)\n"
        "User: how many employees are in the sales department?\n"
        "SQL:\n```
SELECT COALESCE(COUNT(*), 0) AS employee_count
FROM employees e
JOIN departments d ON e.department_id = d.id
WHERE LOWER(d.name) LIKE LOWER('%sales%')
LIMIT 1;
```
\n"
        "Example 2: ID filters + skills join\n"
        "User: tell me about ID 1079 and skills\n"
        "SQL:\n```
SELECT e.id, e.first_name, e.last_name, s.skill_name, s.skill_level
FROM employees e
LEFT JOIN employee_skills s ON s.employee_id = e.id
WHERE e.id = 1079
LIMIT 50;
```
\n"
        "Example 3: Name LIKE search\n"
        "User: list omid shahbazi\n"
        "SQL:\n```
SELECT e.id, e.first_name, e.last_name, e.email
FROM employees e
WHERE CONCAT(LOWER(e.first_name), ' ', LOWER(e.last_name)) LIKE LOWER('%omid%shahbazi%')
   OR LOWER(e.first_name) LIKE LOWER('%omid%')
   OR LOWER(e.last_name) LIKE LOWER('%shahbazi%')
LIMIT 20;
```
\n"
        "Example 4: Department counts (LIKE '%sales%')\n"
        "User: employee count per sales departments\n"
        "SQL:\n```
SELECT d.name AS department_name, COALESCE(COUNT(e.id), 0) AS employee_count
FROM departments d
LEFT JOIN employees e ON e.department_id = d.id
WHERE LOWER(d.name) LIKE LOWER('%sales%')
GROUP BY d.name
ORDER BY employee_count DESC
LIMIT 50;
```
\n"
        "Example 5: Top-N salaries with department\n"
        "User: top 5 highest salaries with departments\n"
        "SQL:\n```
SELECT e.first_name, e.last_name, d.name AS department_name, e.salary
FROM employees e
LEFT JOIN departments d ON e.department_id = d.id
ORDER BY e.salary DESC
LIMIT 5;
```
\n"
        "Example 6: Performance summary for a named employee (AVG ratings)\n"
        "User: performance summary for Omid Shahbazi\n"
        "SQL:\n```
SELECT e.first_name, e.last_name, COALESCE(AVG(r.rating), 0) AS avg_rating,
       COALESCE(COUNT(r.id), 0) AS review_count
FROM employees e
LEFT JOIN performance_reviews r ON r.employee_id = e.id
WHERE CONCAT(LOWER(e.first_name), ' ', LOWER(e.last_name)) LIKE LOWER('%omid%shahbazi%')
   OR LOWER(e.first_name) LIKE LOWER('%omid%')
   OR LOWER(e.last_name) LIKE LOWER('%shahbazi%')
GROUP BY e.id
ORDER BY avg_rating DESC
LIMIT 10;
```
\n"
        "Example 7: Department recommendations (broad aggregates; GROUP BY)\n"
        "User: department recommendations\n"
        "SQL:\n```
SELECT d.name AS department_name,
       COALESCE(AVG(e.salary), 0) AS avg_salary,
       COALESCE(COUNT(e.id), 0) AS headcount
FROM departments d
LEFT JOIN employees e ON e.department_id = d.id
GROUP BY d.id, d.name
ORDER BY headcount DESC
LIMIT 50;
```
"
    )


def create_sql_generation_prompt(
    question: str,
    schema_json: Dict,
    value_hints: Optional[Dict[str, List[str]]] = None,
    task_hints: Optional[Dict[str, str]] = None,
    default_limit: int = 50,
) -> str:
    """Build prompt instructing the model to produce a single SELECT with guardrails."""
    schema_text = _format_schema(schema_json)
    hints_text = _format_value_hints(value_hints)
    task_text = _format_task_hints(task_hints)

    prompt = f"""
{SYSTEM_RULES.replace('{{DEFAULT_LIMIT}}', str(default_limit))}

Schema overview:
{schema_text}

Value hints (distincts/samples):
{hints_text}

Task hints:
{task_text}

Few-shot examples:
{_sql_few_shots()}

Now write exactly one MySQL SELECT for the user question below.
Return only the SQL in a fenced block.

User question: {question}
""".strip()
    return prompt


def create_sql_correction_prompt(
    question: str,
    previous_sql: str,
    error_message: str,
    schema_json: Dict,
    default_limit: int = 50,
) -> str:
    """Prompt to correct prior SQL given an error message, preserving safety rules."""
    schema_text = _format_schema(schema_json)
    rules = (
        SYSTEM_RULES
        + " Additional constraints: Keep semantics aligned with the question."
        + " Fix syntax/table/column issues. Ensure FROM exists and joins are valid."
    ).replace("{{DEFAULT_LIMIT}}", str(default_limit))

    return f"""
{rules}

Schema overview:
{schema_text}

You previously generated this SQL which failed:
```
{previous_sql}
```

The database returned this error:
```
{error_message}
```

Correct the SQL to resolve the error while answering: {question}
Return only the corrected SQL in a fenced block.
""".strip()


def create_analytical_prompt(
    question: str,
    schema_json: Dict,
    sample_rows_by_table: Optional[Dict[str, List[Dict]]] = None,
) -> str:
    """Prompt for consultant-style analytical narrative (no raw SQL)."""
    schema_text = _format_schema(schema_json)
    samples_parts: List[str] = []
    if sample_rows_by_table:
        for table, rows in list(sample_rows_by_table.items())[:5]:
            samples_parts.append(f"Table {table} sample rows (up to 3): {rows[:3]}")
    samples_text = "\n".join(samples_parts) if samples_parts else "(no samples)"

    return (
        "You are a data consultant. Provide an analytical narrative grounded by the schema."
        " Do NOT output SQL. Provide sections: Insights, Gaps, Risks, Recommendations."
        f"\n\nSchema overview:\n{schema_text}"
        f"\n\nSmall samples:\n{samples_text}"
        f"\n\nUser request: {question}\n"
    )


def create_mode_classification_prompt(question: str) -> str:
    """Classify question into TABLE | SHORT_ANSWER | ANALYTICAL."""
    return (
        "Classify the user's intent into exactly one of: TABLE | SHORT_ANSWER | ANALYTICAL.\n"
        "Rules:\n"
        "- TABLE: list/structured rows or when multiple records likely.\n"
        "- SHORT_ANSWER: a single number or a single name/email expected.\n"
        "- ANALYTICAL: requests for recommendations, summaries, insights.\n"
        "Respond with only the label, nothing else.\n\n"
        f"User: {question}"
    )


__all__ = [
    "create_sql_generation_prompt",
    "create_sql_correction_prompt",
    "create_analytical_prompt",
    "create_mode_classification_prompt",
]

