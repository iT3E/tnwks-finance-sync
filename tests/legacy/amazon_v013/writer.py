"""Firefly Writer: updates Firefly III transactions with enriched Amazon data.

Updates:
- Sets category to the classified item category
- Adds item names to the notes field
- Adds tags: amazon-enriched, amazon-order-{order_number}
- Respects manual-override tag (never overwrites)
- Dry-run mode by default
"""

import logging

import db
from matcher import FireflyClient

logger = logging.getLogger(__name__)

MANUAL_OVERRIDE_TAG = "manual-override"
ENRICHED_TAG = "amazon-enriched"


def _build_order_tag(order_number: str) -> str:
    return f"amazon-order-{order_number}"


def _pick_category(items: list) -> str | None:
    """Pick the best category from a set of order items.

    Strategy: most expensive categorized item wins. If tied, most common category.
    Falls back to first categorized item.
    """
    categorized = [i for i in items if i["category"]]
    if not categorized:
        return None

    # Sort by price descending (treat None as 0)
    categorized.sort(key=lambda i: i["price"] or 0, reverse=True)
    return categorized[0]["category"]


def _build_notes(items: list) -> str:
    """Build a notes string from item titles."""
    lines = []
    for item in items:
        qty = item["quantity"] or 1
        price = item["price"]
        title = item["title"]
        if qty > 1:
            entry = f"{title} (x{qty})"
        else:
            entry = title
        if price is not None:
            entry += f" - ${price:.2f}"
        lines.append(entry)
    return "\n".join(lines)


def run_writer(commit: bool = False) -> dict:
    """Update Firefly III transactions with enriched Amazon data.

    Args:
        commit: If False (default), only log what would change (dry-run).
                If True, actually write to Firefly III.

    Returns a summary dict. "matches" is the number of matched records looked
    at; when every one of them failed ("errors" == "matches" > 0, e.g. Firefly
    is down) the enrich command exits non-zero. Single failures are tolerated.
    """
    mode = "COMMIT" if commit else "DRY-RUN"
    logger.info("Starting Firefly writer in %s mode...", mode)

    client = FireflyClient()
    results = {"updated": 0, "skipped_override": 0, "skipped_no_category": 0,
               "skipped_already_enriched": 0, "errors": 0, "matches": 0}

    # Ensure required tags exist in Firefly
    if commit:
        _ensure_tag_exists(client, ENRICHED_TAG)

    with db.get_db() as conn:
        matched = db.get_matched_orders(conn)
        if not matched:
            logger.warning("No matched orders. Run 'match' first.")
            return results

        results["matches"] = len(matched)
        for match in matched:
            firefly_id = match["firefly_transaction_id"]
            order_number = match["order_number"]

            try:
                # Fetch current Firefly transaction
                ff_txn = client.get_transaction(firefly_id)
                splits = ff_txn.get("attributes", {}).get("transactions", [])
                if not splits:
                    logger.warning("Firefly transaction %d has no splits, skipping", firefly_id)
                    results["errors"] += 1
                    continue

                first_split = splits[0]
                existing_tags = first_split.get("tags", [])

                # Respect manual-override
                if MANUAL_OVERRIDE_TAG in existing_tags:
                    logger.debug("Skipping Firefly #%d: has manual-override tag", firefly_id)
                    results["skipped_override"] += 1
                    continue

                # Skip if already enriched
                if ENRICHED_TAG in existing_tags:
                    logger.debug("Skipping Firefly #%d: already enriched", firefly_id)
                    results["skipped_already_enriched"] += 1
                    continue

                # Get items for this order
                items = db.get_items_for_order(conn, order_number) if order_number else []

                # Pick category
                category = _pick_category(items)
                if not category:
                    results["skipped_no_category"] += 1
                    logger.debug("Skipping Firefly #%d: no categorized items for order %s",
                                 firefly_id, order_number)
                    continue

                # Build update payload
                notes = _build_notes(items)
                new_tags = list(existing_tags)
                new_tags.append(ENRICHED_TAG)
                if order_number:
                    order_tag = _build_order_tag(order_number)
                    new_tags.append(order_tag)
                    if commit:
                        _ensure_tag_exists(client, order_tag)

                update_payload = {
                    "transactions": [{
                        "category_name": category,
                        "notes": notes,
                        "tags": new_tags,
                    }]
                }

                if commit:
                    client.update_transaction(firefly_id, update_payload)
                    logger.info("Updated Firefly #%d: category=%s, order=%s, %d items",
                                firefly_id, category, order_number, len(items))
                else:
                    logger.info("[DRY-RUN] Would update Firefly #%d: category=%s, order=%s, "
                                "tags=%s, notes=%d chars",
                                firefly_id, category, order_number,
                                new_tags, len(notes))

                results["updated"] += 1

            except Exception as e:
                logger.error("Failed to process Firefly #%d: %s", firefly_id, e)
                results["errors"] += 1

    logger.info("Writer complete (%s): %s", mode, results)
    return results


def _ensure_tag_exists(client: FireflyClient, tag_name: str):
    """Create a tag in Firefly III if it doesn't already exist."""
    try:
        client.create_tag(tag_name)
    except Exception:
        # Tag likely already exists; 422 is expected
        pass
