"""Transaction Matcher: matches Amazon transactions to Firefly III transactions.

Match logic:
- Exact amount match (within configurable tolerance)
- Date within +/- configurable window (default 3 days)
- Optional card last-4 matching
- Statuses: matched, ambiguous (multiple candidates), unmatched
"""

import logging
from datetime import datetime, timedelta

import requests

import config
import db

logger = logging.getLogger(__name__)


class FireflyClient:
    """Minimal Firefly III API client for reading and updating transactions."""

    def __init__(self):
        self.base_url = config.FIREFLY_API_URL.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {config.get_firefly_token()}",
            "Accept": "application/vnd.api+json",
            "Content-Type": "application/json",
        })

    def _get_paginated(self, endpoint: str, params: dict = None) -> list:
        """Fetch all pages from a paginated Firefly API endpoint."""
        results = []
        page = 1
        while True:
            p = dict(params or {})
            p["page"] = page
            resp = self.session.get(f"{self.base_url}/api/v1/{endpoint}", params=p)
            resp.raise_for_status()
            data = resp.json()
            results.extend(data.get("data", []))
            meta = data.get("meta", {}).get("pagination", {})
            if page >= meta.get("total_pages", 1):
                break
            page += 1
        return results

    def get_transactions(self, start_date: str = None, end_date: str = None,
                         type_filter: str = "withdrawal") -> list:
        """Fetch transactions from Firefly III.

        Returns all withdrawals by default. Caller can filter further.
        """
        params = {"type": type_filter}
        if start_date:
            params["start"] = start_date
        if end_date:
            params["end"] = end_date
        return self._get_paginated("transactions", params)

    def get_transaction(self, transaction_id: int) -> dict:
        """Fetch a single transaction by ID."""
        resp = self.session.get(f"{self.base_url}/api/v1/transactions/{transaction_id}")
        resp.raise_for_status()
        return resp.json()["data"]

    def update_transaction(self, transaction_id: int, payload: dict) -> dict:
        """Update a transaction via PUT."""
        resp = self.session.put(
            f"{self.base_url}/api/v1/transactions/{transaction_id}",
            json=payload,
        )
        resp.raise_for_status()
        return resp.json()["data"]

    def get_categories(self) -> list:
        """Fetch all categories from Firefly III."""
        return self._get_paginated("categories")

    def get_tags(self) -> list:
        """Fetch all tags from Firefly III."""
        return self._get_paginated("tags")

    def create_tag(self, name: str) -> dict:
        """Create a tag in Firefly III."""
        resp = self.session.post(
            f"{self.base_url}/api/v1/tags",
            json={"tag": name},
        )
        resp.raise_for_status()
        return resp.json()["data"]


def _is_amazon_transaction(firefly_txn: dict) -> bool:
    """Check if a Firefly transaction looks like it's from Amazon, using the
    amazon_transaction_match rules (config.get_rules())."""
    rules = config.get_rules()["amazon_transaction_match"]
    for split in firefly_txn.get("attributes", {}).get("transactions", []):
        desc = (split.get("description") or "").lower()
        dest = (split.get("destination_name") or "").lower()
        cat = (split.get("category_name") or "").lower()
        if any(kw in desc for kw in rules["description_keywords"]):
            return True
        if any(kw in dest for kw in rules["destination_keywords"]):
            return True
        if cat in rules["category_names"]:
            return True
    return False


def _parse_date(date_str: str) -> datetime:
    """Parse a date string, handling multiple formats."""
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S%z",
                "%Y-%m-%dT%H:%M:%S.%f%z", "%B %d, %Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(date_str.split("T")[0] if "T" in date_str else date_str,
                                     fmt if "T" not in fmt else fmt.split("T")[0])
        except ValueError:
            continue
    # Last resort: just parse the date portion
    return datetime.strptime(date_str[:10], "%Y-%m-%d")


def _get_firefly_amount(firefly_txn: dict) -> float:
    """Extract the total amount from a Firefly transaction."""
    splits = firefly_txn.get("attributes", {}).get("transactions", [])
    if not splits:
        return 0.0
    return sum(abs(float(s.get("amount", 0))) for s in splits)


def _get_firefly_date(firefly_txn: dict) -> datetime:
    """Extract the date from a Firefly transaction."""
    date_str = firefly_txn.get("attributes", {}).get("transactions", [{}])[0].get("date", "")
    return _parse_date(date_str)


def _get_firefly_tags(firefly_txn: dict) -> list:
    """Extract tags from a Firefly transaction."""
    splits = firefly_txn.get("attributes", {}).get("transactions", [])
    tags = []
    for s in splits:
        tags.extend(s.get("tags", []))
    return tags


def run_matcher() -> dict:
    """Run the matching algorithm.

    Returns a summary dict with counts of matched/ambiguous/unmatched.
    """
    logger.info("Starting transaction matching...")

    client = FireflyClient()

    # Get Amazon transactions from our DB
    with db.get_db() as conn:
        amazon_txns = db.get_all_transactions(conn)

    if not amazon_txns:
        logger.warning("No Amazon transactions in database. Run 'scrape' first.")
        return {"matched": 0, "ambiguous": 0, "unmatched": 0, "skipped": 0}

    # Determine date range from Amazon transactions
    dates = [_parse_date(t["completed_date"]) for t in amazon_txns if t["completed_date"]]
    if not dates:
        logger.warning("No Amazon transactions with dates found.")
        return {"matched": 0, "ambiguous": 0, "unmatched": 0, "skipped": 0}

    min_date = min(dates) - timedelta(days=config.MATCH_DATE_WINDOW_DAYS + 1)
    max_date = max(dates) + timedelta(days=config.MATCH_DATE_WINDOW_DAYS + 1)

    # Fetch Firefly transactions in the relevant date range
    logger.info("Fetching Firefly transactions from %s to %s", min_date.date(), max_date.date())
    firefly_txns = client.get_transactions(
        start_date=min_date.strftime("%Y-%m-%d"),
        end_date=max_date.strftime("%Y-%m-%d"),
    )

    # Filter to Amazon-related transactions
    amazon_firefly = [t for t in firefly_txns if _is_amazon_transaction(t)]
    logger.info("Found %d Amazon-related Firefly transactions out of %d total",
                len(amazon_firefly), len(firefly_txns))

    # Build lookup for fast matching
    results = {"matched": 0, "ambiguous": 0, "unmatched": 0, "skipped": 0}

    with db.get_db() as conn:
        for amz_txn in amazon_txns:
            if not amz_txn["completed_date"] or amz_txn["grand_total"] is None:
                results["skipped"] += 1
                continue

            amz_date = _parse_date(amz_txn["completed_date"])
            amz_amount = abs(amz_txn["grand_total"])
            candidates = []

            for ff_txn in amazon_firefly:
                ff_amount = _get_firefly_amount(ff_txn)
                ff_date = _get_firefly_date(ff_txn)

                # Amount match (within tolerance)
                if abs(ff_amount - amz_amount) > config.MATCH_AMOUNT_TOLERANCE:
                    continue

                # Date match (within window)
                if abs((ff_date - amz_date).days) > config.MATCH_DATE_WINDOW_DAYS:
                    continue

                # Score: closer date = higher score
                date_diff = abs((ff_date - amz_date).days)
                score = 1.0 - (date_diff / (config.MATCH_DATE_WINDOW_DAYS + 1))

                candidates.append((ff_txn, score))

            # Build notes from item titles
            items = db.get_items_for_order(conn, amz_txn["order_number"]) if amz_txn["order_number"] else []
            item_titles = [item["title"] for item in items]
            notes = " | ".join(item_titles) if item_titles else None

            if len(candidates) == 1:
                ff_txn, score = candidates[0]
                db.upsert_match(
                    conn,
                    amazon_transaction_id=amz_txn["id"],
                    firefly_transaction_id=int(ff_txn["id"]),
                    order_number=amz_txn["order_number"],
                    status="matched",
                    match_score=score,
                    notes=notes,
                )
                results["matched"] += 1
                logger.debug("Matched: Amazon %s -> Firefly #%s (score=%.2f)",
                             amz_txn["order_number"], ff_txn["id"], score)

            elif len(candidates) > 1:
                # Sort by score, take the best
                candidates.sort(key=lambda x: x[1], reverse=True)
                best_ff, best_score = candidates[0]

                # If the best score is significantly better, treat as matched
                if len(candidates) >= 2 and best_score - candidates[1][1] > 0.3:
                    db.upsert_match(
                        conn,
                        amazon_transaction_id=amz_txn["id"],
                        firefly_transaction_id=int(best_ff["id"]),
                        order_number=amz_txn["order_number"],
                        status="matched",
                        match_score=best_score,
                        notes=notes,
                    )
                    results["matched"] += 1
                else:
                    # Record as ambiguous; store the best candidate
                    db.upsert_match(
                        conn,
                        amazon_transaction_id=amz_txn["id"],
                        firefly_transaction_id=int(best_ff["id"]),
                        order_number=amz_txn["order_number"],
                        status="ambiguous",
                        match_score=best_score,
                        notes=f"{len(candidates)} candidates. {notes or ''}",
                    )
                    results["ambiguous"] += 1
                    logger.info("Ambiguous: Amazon %s has %d candidates",
                                amz_txn["order_number"], len(candidates))
            else:
                db.insert_unmatched(conn, amz_txn["id"], amz_txn["order_number"])
                results["unmatched"] += 1

    logger.info("Matching complete: %s", results)
    return results
