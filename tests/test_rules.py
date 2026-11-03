"""Rules file loading and use (synthetic rules only; no household data)."""
import json
import logging
import os
import tempfile
import unittest
from pathlib import Path

import _env  # noqa: F401  (sets STATE_DIR and sys.path)

import config  # noqa: E402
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


class RulesTestCase(unittest.TestCase):
    def setUp(self):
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


class TestRulesPath(RulesTestCase):
    def test_default_under_state_dir(self):
        self.assertEqual(config.rules_path(), Path(os.environ["STATE_DIR"]) / "amazon_rules.json")

    def test_env_override(self):
        p = self.write(SYNTHETIC, "elsewhere.json")
        os.environ["AMAZON_RULES_FILE"] = str(p)
        self.assertEqual(config.rules_path(), p)
        self.assertEqual(config.get_rules()["source"], str(p))


class TestMissingFile(RulesTestCase):
    def test_missing_file_warns_and_uses_empty_defaults(self):
        os.environ["AMAZON_RULES_FILE"] = str(Path(self.tmp.name) / "nope.json")
        with self.assertLogs("config", level="WARNING") as cm:
            rules = config.get_rules()
        self.assertTrue(any("not found" in m and "empty defaults" in m for m in cm.output))
        self.assertIsNone(rules["source"])
        self.assertEqual(rules["category_keywords"], [])
        self.assertIsNone(rules["llm_fallback_category"])
        self.assertEqual(rules["amazon_transaction_match"]["category_names"], [])

    def test_missing_file_classifies_nothing_and_does_not_crash(self):
        os.environ["AMAZON_RULES_FILE"] = str(Path(self.tmp.name) / "nope.json")
        with self.assertLogs("config", level="WARNING"):
            self.assertIsNone(classifier._classify_by_keyword("anything at all"))
        # Generic Amazon match still works; nothing household-specific does.
        self.assertTrue(matcher._is_amazon_transaction(_txn(desc="AMZN Mktp US")))
        self.assertTrue(matcher._is_amazon_transaction(_txn(dest="Amazon")))
        self.assertFalse(matcher._is_amazon_transaction(_txn(desc="corner store", cat="Anything")))

    def test_missing_file_llm_prompt_has_no_fallback(self):
        os.environ["AMAZON_RULES_FILE"] = str(Path(self.tmp.name) / "nope.json")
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


class TestLoadedFile(RulesTestCase):
    def setUp(self):
        super().setUp()
        os.environ["AMAZON_RULES_FILE"] = str(self.write(SYNTHETIC))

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

    def test_partial_file_keeps_other_defaults(self):
        os.environ["AMAZON_RULES_FILE"] = str(self.write({"category_keywords": [["a", "B"]]}, "p.json"))
        config.reset_rules()
        rules = config.get_rules()
        self.assertEqual(rules["category_keywords"], [("a", "B")])
        self.assertIsNone(rules["llm_fallback_category"])
        self.assertEqual(rules["amazon_transaction_match"], config.DEFAULT_RULES["amazon_transaction_match"])

    def test_unknown_keys_warn(self):
        os.environ["AMAZON_RULES_FILE"] = str(self.write({"categroy_keywords": []}, "typo.json"))
        config.reset_rules()
        with self.assertLogs("config", level="WARNING") as cm:
            config.get_rules()
        self.assertTrue(any("unknown keys" in m and "categroy_keywords" in m for m in cm.output))


class TestInvalidFile(RulesTestCase):
    def check_invalid(self, data):
        os.environ["AMAZON_RULES_FILE"] = str(self.write(data, "bad.json"))
        config.reset_rules()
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


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    unittest.main()
