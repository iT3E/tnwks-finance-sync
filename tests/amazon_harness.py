"""Run one copy of the amazon code (scrape, match, classify, enrich) on
synthetic inputs and print every result and the final tables as JSON. Used by
test_amazon_db_parity.py to compare v0.1.3 (SQLite, tests/legacy/amazon_v013)
with this repo's code (Postgres).

    python3 amazon_harness.py CODE_DIR < inputs.json > results.json

The Amazon library, Firefly and the LLM are faked. The database is a SQLite
file under STATE_DIR (v0.1.3) or the Postgres in DATABASE_URL (this code; the
rules are loaded into it first). Surrogate ids are replaced by their rank so
both sides compare equal when the same rows were inserted in the same order
(Postgres burns an identity value on a failed insert, SQLite does not).
"""
import json
import logging
import os
import sys
from types import SimpleNamespace


def ns(d):
    return SimpleNamespace(**d)


def main():
    code_dir = sys.argv[1]
    sys.path.insert(0, code_dir)
    logging.disable(logging.CRITICAL)
    inputs = json.load(sys.stdin)
    rules_text = json.dumps(inputs["rules"])

    import config
    new_code = os.environ.get("DATABASE_URL") and hasattr(config, "RULES_DB_SOURCE")
    if new_code:
        import pgstate
        pgstate.conn()
        pgstate.save_rules_text(rules_text)
    else:
        path = os.path.join(os.environ["STATE_DIR"], "amazon_rules.json")
        with open(path, "w") as f:
            f.write(rules_text)
        os.environ["AMAZON_RULES_FILE"] = path
    config.reset_rules()

    import classifier
    import db
    import matcher
    import scraper
    import writer

    db.init_db()
    out = {"steps": []}

    # ---------------------------------------------------------- scrape ----
    def fake_lib(orders, txns):
        class Session:
            def __init__(self, username, password, otp_secret_key=None, config=None):
                pass

            def login(self):
                pass

        class Orders:
            def __init__(self, session):
                pass

            def get_order_history(self, **kw):
                return [ns({**o, "items": [ns({**i, "seller": ns({"name": i["seller"]}) if i.get("seller") else None})
                                           for i in o["items"]]}) for o in orders]

        class Txns:
            def __init__(self, session):
                pass

            def get_transactions(self, **kw):
                return [ns(t) for t in txns]
        return Session, Orders, Txns

    os.environ.update(AMAZON_USERNAME="u-synthetic", AMAZON_PASSWORD="p-synthetic")  # betterleaks:allow (synthetic)
    for batch in inputs["scrapes"]:
        scraper.AmazonSession, scraper.AmazonOrders, scraper.AmazonTransactions = fake_lib(
            batch["orders"], batch["transactions"])
        out["steps"].append(["scrape", scraper.run_scraper(time_filter="last30", full_details=True)])

    # ---------------------------------------------------- fake Firefly ----
    updates = []

    class Firefly:
        def __init__(self):
            pass

        def get_transactions(self, start_date=None, end_date=None, type_filter="withdrawal"):
            return inputs["firefly"]

        def get_categories(self):
            return [{"attributes": {"name": c}} for c in inputs["firefly_categories"]]

        def get_transaction(self, tid):
            if str(tid) in inputs["firefly_fail"]:
                raise RuntimeError("synthetic firefly failure")
            tags = inputs["firefly_tags"].get(str(tid), [])
            return {"attributes": {"transactions": [{"tags": list(tags)}]}}

        def update_transaction(self, tid, payload):
            updates.append([tid, payload])
            return {}

        def create_tag(self, name):
            updates.append(["tag", name])
            return {}

    matcher.FireflyClient = classifier.FireflyClient = writer.FireflyClient = Firefly

    # The LLM: a fixed answer per title.
    answers = inputs["llm_answers"]

    def fake_llm(prompt):
        for title, answer in answers.items():
            if f"Product: {title}\n" in prompt:
                return answer
        return None

    config.LLM_PROVIDER = "anthropic"
    classifier._call_anthropic = fake_llm

    for step in inputs["pipeline"]:
        if step == "match":
            out["steps"].append([step, matcher.run_matcher()])
        elif step == "classify":
            out["steps"].append([step, classifier.run_classifier(use_llm=True)])
        elif step == "enrich":
            out["steps"].append([step, writer.run_writer(commit=True)])
        elif step == "enrich-dry":
            out["steps"].append([step, writer.run_writer(commit=False)])
    out["firefly_updates"] = updates

    # ----------------------------------------------------------- dump ----
    with db.get_db() as conn:
        def rows(sql):
            return [dict(r) for r in conn.execute(sql).fetchall()]

        tables = {}
        for t, order in (("orders", "order_number"), ("items", "id"), ("transactions", "id"),
                         ("matches", "id"), ("category_cache", "title_hash"), ("sync_log", "id")):
            tables[t] = rows(f"SELECT * FROM {t} ORDER BY {order}")
        rank = {t: {r["id"]: i + 1 for i, r in enumerate(tables[t])}
                for t in ("items", "transactions", "matches", "sync_log")}

        def norm(t, r, ref=None):
            r = dict(r)
            r.pop("created_at", None)
            if "id" in r and t in rank:
                r["id"] = rank[t].get(r["id"], f"?{r['id']}")
            if t == "matches" and r.get("amazon_transaction_id") is not None:
                r["amazon_transaction_id"] = rank["transactions"].get(r["amazon_transaction_id"])
            if t == "sync_log":
                r.pop("last_run")
            return r

        out["tables"] = {t: [norm(t, r) for r in rs] for t, rs in tables.items()}
        out["queries"] = {
            "all_transactions": [rank["transactions"][r["id"]] for r in db.get_all_transactions(conn)],
            "unmatched": [rank["transactions"][r["id"]] for r in db.get_unmatched_transactions(conn)],
            "matched_orders": [[rank["matches"][r["id"]], r["order_number"], r["completed_date"],
                                r["grand_total"]] for r in db.get_matched_orders(conn)],
            "items_for_order": {o: [norm("items", r) for r in db.get_items_for_order(conn, o)]
                                for o in sorted({r["order_number"] for r in tables["items"]})},
            "cached": {r["title_hash"]: db.get_cached_category(conn, r["title_hash"])
                       for r in tables["category_cache"]},
        }
        stats = db.get_stats(conn)
        last = stats.pop("last_sync")
        stats["last_sync_status"] = last["status"] if last else None
        out["queries"]["stats"] = stats
    json.dump(out, sys.stdout, sort_keys=True, default=str)


if __name__ == "__main__":
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    sys.dont_write_bytecode = True
    main()
