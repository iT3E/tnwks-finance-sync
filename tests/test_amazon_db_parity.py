"""Amazon db port parity: v0.1.3 (SQLite, tests/legacy/amazon_v013, a verbatim
copy of v0.1.3's amazon code) and this code (Postgres) run the same pipeline
on the same synthetic inputs: two scrapes (inserts, upserts, duplicates, a
failing order and a failing item), match (single, clear best, ambiguous,
unmatched, skipped), classify (keyword, LLM, fallback, failed, cached) and
enrich (update, manual override, already enriched, Firefly failure), then
match and classify again. Every step's result, every Firefly write, every
table and the query helpers must come out the same. Each side runs in its own
process (tests/amazon_harness.py). Synthetic data only."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import _env
import _pg

TESTS = Path(__file__).resolve().parent
HARNESS = TESTS / "amazon_harness.py"
LEGACY = TESTS / "legacy" / "amazon_v013"

RULES = {
    "version": 1,
    "category_keywords": [["blue widget", "Cat A"], ["widget", "Cat B"], ["gizmo", "Cat C"]],
    "llm_fallback_category": "Cat Fallback",
    "amazon_transaction_match": {"description_keywords": ["amzn"], "destination_keywords": ["amazon"],
                                 "category_names": ["online shopping"]},
}


def item(title, price=None, qty=1, seller="Seller X"):
    return {"title": title, "price": price, "quantity": qty, "link": f"https://example.invalid/{title}",
            "image_link": None, "seller": seller}


def order(num, date, total, items, pm="Visa", last4=1234):
    return {"order_number": num, "order_placed_date": date, "grand_total": total, "payment_method": pm,
            "payment_method_last_4": last4, "items": items}


def amz_txn(num, date, total, refund=False, seller="Amazon.com"):
    return {"order_number": num, "completed_date": date, "grand_total": total, "payment_method": "Visa ****1234",
            "seller": seller, "is_refund": refund}


def ff(fid, amount, date, desc="AMZN Mktp US", dest="", cat=""):
    return {"id": str(fid), "attributes": {"transactions": [
        {"amount": f"{amount:.2f}", "date": f"{date}T00:00:00-08:00", "description": desc,
         "destination_name": dest, "category_name": cat}]}}


def inputs():
    scrape1 = {
        "orders": [
            order("O1", "2026-01-10", 25.0, [item("Blue Widget Deluxe", 15.0), item("Gizmo Two", 5.0, 2)]),
            order("O2", "2026-01-11", 40.0, [item("Qzx valid thing", 30.0), item("Qzx invalid thing", 10.0)],
                  pm=None, last4=None),
            order("O3", None, 9.0, [item("Never stored")]),                       # order_date NOT NULL
            order("O4", "2026-01-12", 12.0, [item(None, 1.0), item("Plain widget", 11.0)]),  # one bad item
            order("O5", "2026-01-13", 30.0, [item("Qzx invalid thing", 30.0)]),
            order("O6", "2026-01-14", 99.0, [item("Qzx silent thing", 99.0)]),
            order("O7", "2026-01-15", 18.0, [item("gizmo mini")]),
            order("O8", "2026-01-16", 7.0, [item("widget override", 7.0)]),
            order("O9", "2026-01-17", 8.0, [item("widget enriched", 8.0)]),
            order("O10", "2026-01-18", 6.0, [item("widget failing", 6.0)]),
            order("O15", "2026-01-19", 4.0, [item("Gizmo Two", 4.0)]),          # cached title
        ],
        "transactions": [
            amz_txn("O1", "2026-01-10", 25.0), amz_txn("O2", "2026-01-11", 40.0),
            amz_txn("O4", "2026-01-12", 12.0), amz_txn("O5", "2026-01-13", 30.0),
            amz_txn("O6", "2026-01-14", 99.0), amz_txn("O7", "2026-01-15", 18.0),
            amz_txn("O8", "2026-01-16", 7.0), amz_txn("O9", "2026-01-17", 8.0),
            amz_txn("O10", "2026-01-18", 6.0),
            amz_txn("O2", "2026-01-20", 40.0, refund=True, seller=None),
            amz_txn("O11", None, 3.0), amz_txn("O12", "2026-01-12", None),
            amz_txn("O13", "2026-01-12", 12.0),                                    # same day as O4
            amz_txn("O14", "2026-01-12", 77.0),                                    # unmatched
            amz_txn("O15", "2026-01-19", 4.0),
        ],
    }
    scrape2 = {
        "orders": [
            order("O1", "2026-01-10", 26.0, [item("Blue Widget Deluxe", 15.0), item("Gizmo Three", 6.0)],
                  pm=None, last4=None),                                              # COALESCE keeps old
            order("O2", "2026-01-11", 40.0, [item("Qzx valid thing", 40.0)], pm="Amex", last4=9),
        ],
        "transactions": [amz_txn("O1", "2026-01-10", 25.0), amz_txn("O12", "2026-01-12", None)],
    }
    firefly = [
        ff(101, 25.0, "2026-01-11"),                                   # O1: single
        ff(102, 40.0, "2026-01-11", desc="Shop", dest="Amazon Payments"),  # O2: single (dest rule)
        ff(103, 12.0, "2026-01-12", desc="x", cat="Online Shopping"),  # O4 / O13 (category rule)
        ff(104, 30.0, "2026-01-12"), ff(105, 30.0, "2026-01-14"),      # O5: ambiguous
        ff(106, 18.0, "2026-01-15"), ff(107, 18.0, "2026-01-18"),      # O7: clear best
        ff(108, 7.0, "2026-01-16"), ff(109, 8.0, "2026-01-17"), ff(110, 6.0, "2026-01-18"),
        ff(111, 40.0, "2026-01-20"),                                   # refund line
        ff(112, 99.0, "2026-01-14"),                                   # O6
        ff(113, 4.0, "2026-01-19"),                                    # O15
        ff(199, 25.0, "2026-01-10", desc="corner store"),              # not Amazon
    ]
    return {
        "rules": RULES,
        "scrapes": [scrape1, scrape2],
        "firefly": firefly,
        "firefly_categories": ["Cat A", "Cat B", "Cat C", "Cat Fallback", "Cat LLM"],
        "firefly_tags": {"108": ["manual-override"], "109": ["amazon-enriched"]},
        "firefly_fail": ["110"],
        "llm_answers": {"Qzx valid thing": "Cat LLM", "Qzx invalid thing": "Not A Category",
                        "Qzx silent thing": None},
        "pipeline": ["match", "classify", "enrich-dry", "enrich", "match", "classify", "enrich"],
    }


@_pg.require_pg
class TestAmazonDbParity(unittest.TestCase):
    def run_side(self, code_dir: Path, env_extra: dict, data: dict) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            env = {k: v for k, v in os.environ.items() if k not in ("DATABASE_URL", "AMAZON_DB_PATH")}
            env.update(STATE_DIR=tmp, PYTHONHASHSEED="0", PYTHONDONTWRITEBYTECODE="1", **env_extra)
            p = subprocess.run([sys.executable, str(HARNESS), str(code_dir)], input=json.dumps(data),
                               capture_output=True, text=True, env=env, cwd=tmp, timeout=120)
            self.assertEqual(p.returncode, 0, f"{code_dir.name} harness failed:\n{p.stderr[-3000:]}")
            return json.loads(p.stdout)

    def test_same_results_and_tables(self):
        data = inputs()
        old = self.run_side(LEGACY, {}, data)
        name, url = _pg.create_database()
        self.addCleanup(_pg.drop_database, name)
        new = self.run_side(_env.AMAZON_DIR, {"DATABASE_URL": url}, data)

        for i, (o, n) in enumerate(zip(old["steps"], new["steps"])):
            self.assertEqual(o, n, f"step {i} ({o[0]}) differs")
        self.assertEqual(len(old["steps"]), len(new["steps"]))
        self.assertEqual(old["firefly_updates"], new["firefly_updates"])
        for t in old["tables"]:
            self.assertEqual(old["tables"][t], new["tables"][t], f"table {t} differs")
        for q in old["queries"]:
            self.assertEqual(old["queries"][q], new["queries"][q], f"query {q} differs")

        # The inputs reached every path.
        steps = dict((s[0], s[1]) for s in old["steps"])
        scrape1 = old["steps"][0][1]
        self.assertEqual(scrape1["errors"], 2)            # the bad order and the bad item
        m = old["steps"][2][1]
        self.assertTrue(m["matched"] >= 5 and m["ambiguous"] >= 1 and m["unmatched"] >= 1 and m["skipped"] >= 2, m)
        c = old["steps"][3][1]
        self.assertTrue(c["keyword"] > 0 and c["llm"] >= 2 and c["failed"] >= 1 and c["cached"] >= 1, c)
        self.assertGreater(old["steps"][7][1]["cached"] + old["steps"][7][1]["skipped"], 0)
        e = steps["enrich"]
        self.assertTrue(e["skipped_override"] == 1 and e["skipped_already_enriched"] >= 1 and e["errors"] >= 1, e)
        self.assertIn("O4", {r["order_number"] for r in old["tables"]["orders"]})  # kept despite the bad item
        self.assertNotIn("O3", {r["order_number"] for r in old["tables"]["orders"]})
        o1 = next(r for r in old["tables"]["orders"] if r["order_number"] == "O1")
        self.assertEqual((o1["grand_total"], o1["payment_method"]), (26.0, "Visa"))


if __name__ == "__main__":
    unittest.main()
