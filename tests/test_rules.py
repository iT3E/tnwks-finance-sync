"""Rules loading and use (synthetic rules only; no household data). The jobs
read the rules from Postgres (amazon.rules); the file form is what
import-state, selfcheck --files and "amazon rules-load" read."""
import json
import logging
import os
import tempfile
import unittest
from pathlib import Path

import _env  # noqa: F401  (sets STATE_DIR and sys.path)
import _pg  # noqa: E402

from click.testing import CliRunner  # noqa: E402

import config  # noqa: E402
import main as amazon_main  # noqa: E402
import pgstate  # noqa: E402
import classifier  # noqa: E402
import matcher  # noqa: E402

SYNTHETIC = {
    "version": 1,
    "category_keywords": [
        ["Blue Widget", "Cat A"],
        ["widget", "Cat B"],
        ["gizmo", "Cat C"],
    ],
    "llm_fallback_category": "Cat Fallback",
    "amazon_transaction_match": {
        "description_keywords": ["shopco"],
        "destination_keywords": ["shopco marketplace"],
        "category_names": ["Online Stuff"],
    },
}


def _txn(desc="", dest="", cat=""):
    return {"attributes": {"transactions": [
        {"description": desc, "destination_name": dest, "category_name": cat}]}}


@_pg.require_pg
class RulesTestCase(_pg.PgTestCase):
    def setUp(self):
        pgstate.conn().execute("DELETE FROM amazon.rules")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._saved = os.environ.get("AMAZON_RULES_FILE")
        os.environ.pop("AMAZON_RULES_FILE", None)
        config.reset_rules()

    def tearDown(self):
        if self._saved is None:
            os.environ.pop("AMAZON_RULES_FILE", None)
        else:
            os.environ["AMAZON_RULES_FILE"] = self._saved
        config.reset_rules()

    def write(self, data, name="amazon_rules.json") -> Path:
        p = Path(self.tmp.name) / name
        p.write_text(data if isinstance(data, str) else json.dumps(data))
        return p

    def store(self, data):
        """Put a rules document in Postgres (what the jobs read)."""
        pgstate.save_rules_text(data if isinstance(data, str) else json.dumps(data))
        config.reset_rules()


class TestRulesPath(RulesTestCase):
    def test_default_under_state_dir(self):
        self.assertEqual(config.rules_path(), Path(os.environ["STATE_DIR"]) / "amazon_rules.json")

    def test_env_override(self):
        p = self.write(SYNTHETIC, "elsewhere.json")
        os.environ["AMAZON_RULES_FILE"] = str(p)
        self.assertEqual(config.rules_path(), p)
        self.assertEqual(config.load_rules(p)["source"], str(p))

    def test_jobs_ignore_the_file(self):
        # A rules file in STATE_DIR is not read by the jobs (no dual mode).
        os.environ["AMAZON_RULES_FILE"] = str(self.write(SYNTHETIC))
        with self.assertLogs("config", level="WARNING"):
            rules = config.get_rules()
        self.assertIsNone(rules["source"])
        self.assertEqual(rules["category_keywords"], [])


class TestMissingFile(RulesTestCase):
    """No rules row in Postgres (and, for load_rules(path), no file)."""

    def test_missing_file_warns_and_uses_empty_defaults(self):
        with self.assertLogs("config", level="WARNING") as cm:
            rules = config.get_rules()
        self.assertTrue(any("not found" in m and "empty defaults" in m for m in cm.output))
        self.assertIsNone(rules["source"])
        self.assertEqual(rules["category_keywords"], [])
        self.assertIsNone(rules["llm_fallback_category"])
        self.assertEqual(rules["amazon_transaction_match"]["category_names"], [])

    def test_missing_file_classifies_nothing_and_does_not_crash(self):
        with self.assertLogs("config", level="WARNING"):
            self.assertIsNone(classifier._classify_by_keyword("anything at all"))
        # Generic Amazon match still works; nothing household-specific does.
        self.assertTrue(matcher._is_amazon_transaction(_txn(desc="AMZN Mktp US")))
        self.assertTrue(matcher._is_amazon_transaction(_txn(dest="Amazon")))
        self.assertFalse(matcher._is_amazon_transaction(_txn(desc="corner store", cat="Anything")))

    def test_missing_file_llm_prompt_has_no_fallback(self):
        captured = []
        orig_provider, orig_call = config.LLM_PROVIDER, classifier._call_anthropic
        config.LLM_PROVIDER = "anthropic"
        classifier._call_anthropic = lambda prompt: captured.append(prompt) or "X"
        try:
            with self.assertLogs("config", level="WARNING"):
                classifier._classify_by_llm("thing", ["Cat A"])
        finally:
            config.LLM_PROVIDER, classifier._call_anthropic = orig_provider, orig_call
        self.assertNotIn("If none fit well", captured[0])

    def test_missing_path_warns_and_uses_empty_defaults(self):
        with self.assertLogs("config", level="WARNING") as cm:
            rules = config.load_rules(Path(self.tmp.name) / "nope.json")
        self.assertTrue(any("not found" in m and "empty defaults" in m for m in cm.output))
        self.assertIsNone(rules["source"])


class TestLoadedFile(RulesTestCase):
    def setUp(self):
        super().setUp()
        self.store(SYNTHETIC)

    def test_counts_logged_not_contents(self):
        with self.assertLogs("config", level="INFO") as cm:
            config.get_rules()
        text = "\n".join(cm.output)
        self.assertIn("3 keyword rules", text)
        for word in ("widget", "gizmo", "Cat A", "Cat Fallback", "shopco"):
            self.assertNotIn(word, text)

    def test_keyword_order_and_lowercase(self):
        self.assertEqual(classifier._classify_by_keyword("A BLUE WIDGET, large"), "Cat A")
        self.assertEqual(classifier._classify_by_keyword("red widget"), "Cat B")
        self.assertEqual(classifier._classify_by_keyword("Gizmo pro"), "Cat C")
        self.assertIsNone(classifier._classify_by_keyword("nothing here"))

    def test_match_rules_replace_defaults(self):
        self.assertTrue(matcher._is_amazon_transaction(_txn(desc="SHOPCO #12")))
        self.assertTrue(matcher._is_amazon_transaction(_txn(dest="ShopCo Marketplace")))
        self.assertTrue(matcher._is_amazon_transaction(_txn(cat="online stuff")))
        self.assertFalse(matcher._is_amazon_transaction(_txn(cat="online stuff extra")))
        # The file's lists replace the defaults rather than adding to them.
        self.assertFalse(matcher._is_amazon_transaction(_txn(desc="AMZN Mktp")))

    def test_llm_prompt_uses_fallback(self):
        captured = []
        orig_provider, orig_call = config.LLM_PROVIDER, classifier._call_anthropic
        config.LLM_PROVIDER = "anthropic"
        classifier._call_anthropic = lambda prompt: captured.append(prompt) or "X"
        try:
            classifier._classify_by_llm("thing", ["Cat A"])
        finally:
            config.LLM_PROVIDER, classifier._call_anthropic = orig_provider, orig_call
        self.assertTrue(captured[0].endswith("nothing else. If none fit well, respond with 'Cat Fallback'."))

    def test_source_is_postgres(self):
        self.assertEqual(config.get_rules()["source"], config.RULES_DB_SOURCE)

    def test_file_gives_the_same_rules(self):
        from_file = config.load_rules(self.write(SYNTHETIC))
        from_db = config.get_rules()
        for key in ("category_keywords", "llm_fallback_category", "amazon_transaction_match", "unknown_keys"):
            self.assertEqual(from_file[key], from_db[key])

    def test_partial_file_keeps_other_defaults(self):
        self.store({"category_keywords": [["a", "B"]]})
        rules = config.get_rules()
        self.assertEqual(rules["category_keywords"], [("a", "B")])
        self.assertIsNone(rules["llm_fallback_category"])
        self.assertEqual(rules["amazon_transaction_match"], config.DEFAULT_RULES["amazon_transaction_match"])

    def test_unknown_keys_warn(self):
        self.store({"categroy_keywords": []})
        with self.assertLogs("config", level="WARNING") as cm:
            config.get_rules()
        self.assertTrue(any("unknown keys" in m and "categroy_keywords" in m for m in cm.output))


class TestInvalidFile(RulesTestCase):
    def check_invalid(self, data):
        # The file form (import-state, rules-load) ...
        with self.assertRaises(config.RulesError):
            config.load_rules(self.write(data, "bad.json"))
        result = CliRunner().invoke(amazon_main.cli, ["rules-load", str(self.write(data, "bad.json"))])
        self.assertEqual(result.exit_code, 1)
        self.assertIsNone(pgstate.load_rules_text())
        # ... and a bad document in Postgres (only valid JSON can be stored).
        try:
            json.loads(data if isinstance(data, str) else json.dumps(data))
        except ValueError:
            return
        self.store(data)
        with self.assertRaises(config.RulesError):
            config.get_rules()

    def test_not_json(self):
        self.check_invalid("{not json")

    def test_not_object(self):
        self.check_invalid([["a", "b"]])

    def test_bad_pair(self):
        self.check_invalid({"category_keywords": [["only one"]]})

    def test_empty_pattern(self):
        self.check_invalid({"category_keywords": [["", "Cat"]]})

    def test_bad_fallback(self):
        self.check_invalid({"llm_fallback_category": 3})

    def test_bad_match_list(self):
        self.check_invalid({"amazon_transaction_match": {"description_keywords": "amazon"}})


class TestRulesCli(RulesTestCase):
    def test_load_and_dump_are_verbatim(self):
        text = '{\n  "version": 1,\n  "category_keywords": [["Blue Widget", "Cat A"]]\n}\n'
        src = self.write(text, "in.json")
        result = CliRunner().invoke(amazon_main.cli, ["rules-load", str(src)])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("1 keyword rules", result.output)
        self.assertNotIn("Widget", result.output)
        self.assertEqual(pgstate.load_rules_text(), text)
        out = Path(self.tmp.name) / "out.json"
        result = CliRunner().invoke(amazon_main.cli, ["rules-dump", str(out)])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(out.read_bytes(), src.read_bytes())

    def test_dump_without_rules_exits_1(self):
        result = CliRunner().invoke(amazon_main.cli, ["rules-dump", "-"])
        self.assertEqual(result.exit_code, 1)


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    unittest.main()
