"""Category Classifier: classifies Amazon items into Firefly III spending categories.

Tier 1: Keyword/rule-based matching against the category_keywords of the rules
        file (config.get_rules(), $STATE_DIR/amazon_rules.json)
Tier 2: LLM fallback (Anthropic or OpenAI) with SQLite caching
"""

import hashlib
import json
import logging
from typing import Optional

import requests

import config
import db
from matcher import FireflyClient

logger = logging.getLogger(__name__)


def _title_hash(title: str) -> str:
    """Create a stable hash of a normalized item title."""
    normalized = title.strip().lower()
    return hashlib.sha256(normalized.encode()).hexdigest()[:16]


def _classify_by_keyword(title: str) -> Optional[str]:
    """Tier 1: classify an item title using keyword rules.

    Returns the category name or None if no match.
    """
    title_lower = title.lower()
    for pattern, category in config.get_rules()["category_keywords"]:
        if pattern in title_lower:
            return category
    return None


def _get_firefly_categories() -> list[str]:
    """Fetch the list of valid category names from Firefly III."""
    try:
        client = FireflyClient()
        categories = client.get_categories()
        return [c["attributes"]["name"] for c in categories]
    except Exception as e:
        logger.warning("Could not fetch Firefly categories: %s", e)
        return []


def _classify_by_llm(title: str, valid_categories: list[str]) -> Optional[str]:
    """Tier 2: classify an item title using an LLM.

    Uses the configured provider (Anthropic or OpenAI) to categorize
    the product into one of the valid Firefly III categories.
    """
    if not valid_categories:
        logger.warning("No valid categories provided for LLM classification")
        return None

    category_list = "\n".join(f"- {c}" for c in sorted(valid_categories))
    fallback = config.get_rules()["llm_fallback_category"]
    prompt = (
        f"Classify this Amazon product into exactly one spending category.\n\n"
        f"Product: {title}\n\n"
        f"Valid categories (pick one):\n{category_list}\n\n"
        f"Respond with ONLY the category name, nothing else."
    )
    if fallback:
        prompt += f" If none fit well, respond with '{fallback}'."

    try:
        if config.LLM_PROVIDER == "anthropic":
            return _call_anthropic(prompt)
        elif config.LLM_PROVIDER == "openai":
            return _call_openai(prompt)
        else:
            logger.error("Unknown LLM provider: %s", config.LLM_PROVIDER)
            return None
    except Exception as e:
        logger.error("LLM classification failed for '%s': %s", title, e)
        return None


def _call_anthropic(prompt: str) -> Optional[str]:
    """Call the Anthropic Messages API."""
    if not config.ANTHROPIC_API_KEY:
        logger.error("ANTHROPIC_API_KEY not set")
        return None

    resp = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers={
            "x-api-key": config.ANTHROPIC_API_KEY,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        json={
            "model": config.ANTHROPIC_MODEL,
            "max_tokens": 50,
            "messages": [{"role": "user", "content": prompt}],
        },
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()
    return data["content"][0]["text"].strip()


def _call_openai(prompt: str) -> Optional[str]:
    """Call the OpenAI Chat Completions API."""
    if not config.OPENAI_API_KEY:
        logger.error("OPENAI_API_KEY not set")
        return None

    resp = requests.post(
        "https://api.openai.com/v1/chat/completions",
        headers={
            "Authorization": f"Bearer {config.OPENAI_API_KEY}",
            "Content-Type": "application/json",
        },
        json={
            "model": config.OPENAI_MODEL,
            "max_tokens": 50,
            "messages": [
                {"role": "system", "content": "You are a product categorizer. Respond with only the category name."},
                {"role": "user", "content": prompt},
            ],
        },
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()
    return data["choices"][0]["message"]["content"].strip()


def run_classifier(use_llm: bool = True) -> dict:
    """Classify all unclassified items from matched orders.

    Returns a summary dict with classification counts.
    """
    logger.info("Starting item classification...")

    valid_categories = _get_firefly_categories() if use_llm else []
    results = {"keyword": 0, "llm": 0, "failed": 0, "cached": 0, "skipped": 0}

    with db.get_db() as conn:
        # Get all matched orders
        matched = db.get_matched_orders(conn)
        if not matched:
            logger.warning("No matched orders. Run 'match' first.")
            return results

        order_numbers = set(m["order_number"] for m in matched if m["order_number"])
        logger.info("Classifying items for %d matched orders", len(order_numbers))

        for order_number in order_numbers:
            items = db.get_items_for_order(conn, order_number)
            for item in items:
                if item["category"]:
                    results["skipped"] += 1
                    continue

                title = item["title"]
                thash = _title_hash(title)

                # Check cache first
                cached = db.get_cached_category(conn, thash)
                if cached:
                    conn.execute("UPDATE items SET category = ? WHERE id = ?", (cached, item["id"]))
                    results["cached"] += 1
                    continue

                # Tier 1: keyword match
                category = _classify_by_keyword(title)
                if category:
                    db.cache_category(conn, thash, title, category, source="keyword")
                    conn.execute("UPDATE items SET category = ? WHERE id = ?", (category, item["id"]))
                    results["keyword"] += 1
                    logger.debug("Keyword classified '%s' -> %s", title[:60], category)
                    continue

                # Tier 2: LLM fallback
                if use_llm and valid_categories:
                    category = _classify_by_llm(title, valid_categories)
                    if category and category in valid_categories:
                        db.cache_category(conn, thash, title, category, source="llm")
                        conn.execute("UPDATE items SET category = ? WHERE id = ?", (category, item["id"]))
                        results["llm"] += 1
                        logger.debug("LLM classified '%s' -> %s", title[:60], category)
                        continue
                    elif category:
                        # LLM returned a category not in Firefly: use the rules
                        # file's fallback category, if it has one.
                        fallback = config.get_rules()["llm_fallback_category"]
                        if fallback:
                            logger.warning("LLM returned invalid category '%s' for '%s', defaulting to the fallback category",
                                           category, title[:60])
                            db.cache_category(conn, thash, title, fallback, source="llm")
                            conn.execute("UPDATE items SET category = ? WHERE id = ?", (fallback, item["id"]))
                            results["llm"] += 1
                            continue
                        logger.warning("LLM returned invalid category '%s' for '%s' and no fallback category is set",
                                       category, title[:60])

                results["failed"] += 1
                logger.debug("Could not classify: '%s'", title[:80])

    logger.info("Classification complete: %s", results)
    return results
