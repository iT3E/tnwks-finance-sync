"""The rules file reproduces the old hard-coded rules exactly.

Local only: needs the old host code and the real rules file, neither of
which is in git, CI or the image. Skipped unless both are set:

    ORIGINAL_AMAZON_DIR  dir with the old classifier.py, config.py, db.py, matcher.py
    AMAZON_RULES_FILE    the rules file extracted from them
    TEST_DATABASE_URL    a throwaway Postgres (the new code reads the rules
                         from amazon.rules; the file is loaded into it)

Checks that the effective rules equal the old constants, and that the old
and the new code give identical results on synthetic inputs generated from
the rules (keyword classification, the LLM prompt and fallback, the end to
end classify step, and the Amazon-transaction filter). Prints counts and
hashes only, never rule contents.
"""
import ast
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import _env
import _pg

ORIG = os.environ.get("ORIGINAL_AMAZON_DIR", "").strip()
RULES = os.environ.get("AMAZON_RULES_FILE", "").strip()
HARNESS = Path(__file__).resolve().parent / "rules_harness.py"
ORIG_FILES = ("classifier.py", "config.py", "db.py", "matcher.py")


def digest(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()[:16]


def _txn(desc="", dest="", cat=""):
    return {"attributes": {"transactions": [
        {"description": desc, "destination_name": dest, "category_name": cat}]}}


def _union(first, second) -> list:
    """first, then the items of second that are not in it (order kept)."""
    return list(first) + [x for x in second if x not in first]


def original_constants(orig_dir: Path) -> dict:
    """The old hard-coded rules: CATEGORY_KEYWORDS from config.py, and by
    parsing the source, the matcher's keyword tuples and category name and
    the classifier's fallback category."""
    spec = importlib.util.spec_from_file_location("orig_config", orig_dir / "config.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    keywords = [tuple(p) for p in mod.CATEGORY_KEYWORDS]

    tree = ast.parse((orig_dir / "matcher.py").read_text())
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_is_amazon_transaction")
    match = {"description_keywords": None, "destination_keywords": None, "category_names": []}
    for n in ast.walk(fn):
        if isinstance(n, ast.GeneratorExp):
            target = n.elt.comparators[0].id
            values = [e.value for e in n.generators[0].iter.elts]
            match[{"desc": "description_keywords", "dest": "destination_keywords"}[target]] = values
        if (isinstance(n, ast.Compare) and isinstance(n.left, ast.Name) and n.left.id == "cat"
                and isinstance(n.ops[0], ast.Eq)):
            match["category_names"].append(n.comparators[0].value)

    tree = ast.parse((orig_dir / "classifier.py").read_text())
    fallbacks = {n.args[3].value for n in ast.walk(tree)
                 if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "cache_category"
                 and isinstance(n.args[3], ast.Constant)}
    assert len(fallbacks) == 1, "expected one hard-coded fallback category"
    return {"category_keywords": keywords, "llm_fallback_category": fallbacks.pop(),
            "amazon_transaction_match": match}


def synthetic_inputs(rules: dict) -> dict:
    kws = rules["category_keywords"]
    patterns = [p for p, _ in kws]
    titles = []
    for p in patterns:
        titles += [f"Synthetic {p} item", p.upper(), f"zz{p}zz"]
    for a, b in zip(patterns, reversed(patterns)):
        titles.append(f"{b} and {a}")
    titles += ["Qzxv Wjkq 42", ""]

    m = rules["amazon_transaction_match"]
    txns = []
    for kw in m["description_keywords"]:
        txns += [_txn(desc=f"POS {kw.upper()} 1234"), _txn(dest=f"{kw} x")]
    for kw in m["destination_keywords"]:
        txns += [_txn(dest=f"{kw.title()} Payments"), _txn(desc=f"x {kw}")]
    for name in m["category_names"]:
        txns += [_txn(cat=name.title()), _txn(cat=f"{name} extra"), _txn(cat="")]
    txns += [_txn(desc="Qzxv Wjkq"), _txn(), {"attributes": {}}]

    categories = sorted({c for _, c in kws} | ({rules["llm_fallback_category"]} - {None}))
    llm = ["Qzxv valid", "Qzxv invalid", "Qzxv silent"]
    return {
        "titles": titles,
        "txns": txns,
        "llm_title": "Qzxv Wjkq thing",
        "llm_categories": categories,
        "orders": [[f"Synthetic {p} item" for p in patterns[:5]], llm, [f"Synthetic {patterns[0]} item"]],
        "llm_answers": {llm[0]: categories[0], llm[1]: "Not A Firefly Category", llm[2]: None},
    }


@unittest.skipUnless(ORIG and RULES and _pg.ADMIN_URL,
                     "set ORIGINAL_AMAZON_DIR, AMAZON_RULES_FILE and TEST_DATABASE_URL (local only)")
class TestRulesEquivalence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(_env.AMAZON_DIR))
        import config
        config.reset_rules()
        cls.new = config.load_rules(Path(RULES))
        cls.orig = original_constants(Path(ORIG))

    def test_effective_rules_equal_original(self):
        new_kw = list(self.new["category_keywords"])
        orig_kw = self.orig["category_keywords"]
        print(f"\n  keyword rules: original {len(orig_kw)} sha256:{digest(orig_kw)}, "
              f"rules file {len(new_kw)} sha256:{digest(new_kw)}")
        self.assertTrue(new_kw == orig_kw, "keyword rules differ (order matters)")
        self.assertTrue(self.new["llm_fallback_category"] == self.orig["llm_fallback_category"],
                        "fallback category differs")
        nm, om = self.new["amazon_transaction_match"], self.orig["amazon_transaction_match"]
        print(f"  match rules: original sha256:{digest(om)}, rules file sha256:{digest(nm)} "
              f"({len(om['description_keywords'])}/{len(om['destination_keywords'])}/{len(om['category_names'])})")
        self.assertTrue(nm == om, "Amazon transaction match rules differ")
        self.assertEqual(self.new["unknown_keys"], [])

    def test_same_results_as_original_code(self):
        # Inputs from both rule sets, so a rule missing on either side shows.
        both = {"category_keywords": _union(self.orig["category_keywords"], self.new["category_keywords"]),
                "llm_fallback_category": self.orig["llm_fallback_category"],
                "amazon_transaction_match": {
                    k: _union(self.orig["amazon_transaction_match"][k], self.new["amazon_transaction_match"][k])
                    for k in self.orig["amazon_transaction_match"]}}
        inputs = synthetic_inputs(both)
        with tempfile.TemporaryDirectory() as tmp:
            orig_copy = Path(tmp) / "orig"
            orig_copy.mkdir()
            for f in ORIG_FILES:
                shutil.copy(Path(ORIG) / f, orig_copy / f)
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
            orig_env = {k: v for k, v in env.items() if k not in ("AMAZON_RULES_FILE", "DATABASE_URL")}
            # The new code reads the rules from Postgres: load the file into
            # a throwaway database (rules-load stores it verbatim).
            import pgstate
            db_name, db_url = _pg.create_database()
            self.addCleanup(_pg.drop_database, db_name)
            with pgstate.connect(db_url) as c:
                pgstate.migrate(c)
                pgstate.save_rules_text(Path(RULES).read_text(encoding="utf-8"), c)
            new_env = dict(env, DATABASE_URL=db_url)
            new_env.pop("AMAZON_RULES_FILE", None)
            results = {}
            for name, code_dir, e in (("original", orig_copy, orig_env), ("new", _env.AMAZON_DIR, new_env)):
                p = subprocess.run([sys.executable, str(HARNESS), str(code_dir)], input=json.dumps(inputs),
                                   capture_output=True, text=True, env=e, cwd=tmp)
                self.assertTrue(p.returncode == 0, f"{name} harness failed (exit {p.returncode})")
                results[name] = json.loads(p.stdout)
        o, n = results["original"], results["new"]
        hits = sum(1 for c in o["keyword"] if c)
        print(f"  synthetic titles: {len(inputs['titles'])} ({hits} keyword hits), "
              f"txns: {len(inputs['txns'])} ({sum(o['is_amazon'])} Amazon), "
              f"classify run: {o['run_classifier']}")
        for key in sorted(o):
            print(f"  {key:15s} original sha256:{digest(o[key])}  new sha256:{digest(n[key])}")
        for key in sorted(o):
            self.assertTrue(o[key] == n[key], f"results differ: {key}")
        # The synthetic inputs reached every path.
        rc = o["run_classifier"]
        self.assertGreater(hits, 0)
        self.assertGreater(len(inputs["titles"]) - hits, 0)
        self.assertTrue(rc["keyword"] > 0 and rc["llm"] >= 2 and rc["failed"] >= 1 and rc["cached"] >= 1,
                        "synthetic run did not exercise keyword, LLM, fallback, failed and cache paths")
        self.assertTrue(any(o["is_amazon"]) and not all(o["is_amazon"]))


if __name__ == "__main__":
    unittest.main()
