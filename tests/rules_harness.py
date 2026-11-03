"""Run the classifier and matcher of one copy of the amazon code on synthetic
inputs and print the results as JSON. Used by test_rules_equivalence.py to
compare the old host code (rules hard-coded) with this repo's code (rules
from the rules file).

    python3 rules_harness.py CODE_DIR < inputs.json > results.json

Works with both copies because it only calls functions they share:
classifier._classify_by_keyword, classifier._classify_by_llm,
classifier.run_classifier and matcher._is_amazon_transaction. The LLM and
Firefly are faked; the database is a throwaway file (old code) or the
throwaway Postgres in DATABASE_URL (this repo's code; the rules come from it).
"""
import json
import logging
import os
import sys
import tempfile
from pathlib import Path


def main():
    code_dir = sys.argv[1]
    sys.path.insert(0, code_dir)
    logging.disable(logging.CRITICAL)
    inputs = json.load(sys.stdin)

    import classifier
    import config
    import db
    import matcher

    out = {}
    out["keyword"] = [classifier._classify_by_keyword(t) for t in inputs["titles"]]
    out["is_amazon"] = [matcher._is_amazon_transaction(t) for t in inputs["txns"]]

    # The LLM prompt for one title (the fake LLM echoes it back).
    config.LLM_PROVIDER = "anthropic"
    classifier._call_anthropic = lambda prompt: prompt
    out["prompt"] = classifier._classify_by_llm(inputs["llm_title"], inputs["llm_categories"])

    # End to end: keyword hits, LLM answers (valid, invalid, none), cache.
    answers = inputs["llm_answers"]

    def fake_llm(prompt):
        for title, answer in answers.items():
            if f"Product: {title}\n" in prompt:
                return answer
        return None

    classifier._call_anthropic = fake_llm
    classifier._get_firefly_categories = lambda: list(inputs["llm_categories"])
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "harness.db"
        db.DB_PATH = path
        db.init_db(path)
        if os.environ.get("DATABASE_URL"):
            with db.get_db(path) as conn:
                for t in ("matches", "transactions", "items", "orders", "category_cache"):
                    conn.execute(f"DELETE FROM {t}")
        with db.get_db(path) as conn:
            for i, titles in enumerate(inputs["orders"]):
                order = f"H-{i}"
                db.upsert_order(conn, order, "2026-01-01", 1.0)
                for t in titles:
                    db.insert_item(conn, order, t, price=1.0)
                tid = db.insert_transaction(conn, order_number=order, completed_date="2026-01-01",
                                            grand_total=1.0 + i)
                db.upsert_match(conn, tid, 5000 + i, order, "matched", 1.0)
        out["run_classifier"] = classifier.run_classifier(use_llm=True)
        with db.get_db(path) as conn:
            out["items"] = [[r["order_number"], r["title"], r["category"]] for r in
                            conn.execute("SELECT order_number, title, category FROM items ORDER BY id")]
            out["cache"] = [[r["title"], r["category"], r["source"]] for r in
                            conn.execute("SELECT title, category, source FROM category_cache ORDER BY title")]
    json.dump(out, sys.stdout, sort_keys=True)


if __name__ == "__main__":
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    sys.dont_write_bytecode = True
    main()
