from __future__ import annotations

import argparse
import os
import sys

from query_processor import process_question


def main() -> int:
    parser = argparse.ArgumentParser(description="NL→SQL Assistant for MySQL (read-only)")
    parser.add_argument("-m", "--model", help="LLM model name (default from LLM_MODEL env)")
    parser.add_argument("-u", "--mysql-url", help="MySQL SQLAlchemy URL (default from MYSQL_URL env)")
    parser.add_argument("-q", "--query", help="Single question to run and exit")
    args = parser.parse_args()

    model_name = args.model or os.getenv("LLM_MODEL", "llama3.2")
    mysql_url = args.mysql_url or os.getenv("MYSQL_URL")

    if not mysql_url:
        print("ERROR: MYSQL_URL is not set and --mysql-url not provided", file=sys.stderr)
        return 2

    if args.query:
        result = process_question(args.query, model_name=model_name, mysql_url=mysql_url)
        print(result.output)
        return 0

    print("NL→SQL Assistant (read-only). Type 'exit' to quit.")
    while True:
        try:
            question = input("> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not question:
            continue
        if question.lower() in {"exit", "quit"}:
            break
        res = process_question(question, model_name=model_name, mysql_url=mysql_url)
        print(res.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

