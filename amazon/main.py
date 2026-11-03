#!/usr/bin/env python3
"""CLI entry point for the Amazon Order Enrichment Pipeline for Firefly III.

Commands:
    scrape   Pull orders and transactions from Amazon
    match    Match Amazon transactions to Firefly III
    classify Classify items into spending categories
    enrich   Write enriched data to Firefly III (dry-run by default)
    run      Full pipeline: scrape -> match -> classify -> enrich
    status   Show database stats and last run info
    rules-load / rules-dump  Store or read the classification rules (Postgres)
"""

import json
import logging
import sys
from pathlib import Path

import click

import config
import db

# Set up logging (stdout only; the container runtime keeps the logs)
logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL),
    format=config.LOG_FORMAT,
    handlers=[
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger(__name__)


@click.group()
@click.option("--verbose", "-v", is_flag=True, help="Enable debug logging")
def cli(verbose):
    """Amazon Order Enrichment Pipeline for Firefly III."""
    if verbose:
        logging.getLogger().setLevel(logging.DEBUG)
    db.init_db()


@cli.command()
@click.option("--year", "-y", type=int, default=None, help="Year to fetch orders for")
@click.option("--time-filter", "-t", default=None,
              help="Time filter: 'last30', 'months-3', or 'year-YYYY'")
@click.option("--full-details", is_flag=True, default=False,
              help="Fetch full order details (slow, 1 request per order)")
def scrape(year, time_filter, full_details):
    """Pull orders and transactions from Amazon."""
    from scraper import run_scraper
    results = run_scraper(year=year, time_filter=time_filter, full_details=full_details)
    _print_results("Scrape", results)
    _fail_if(_scrape_failed(results), "Scrape")


@cli.command()
def match():
    """Match Amazon transactions to Firefly III transactions."""
    from matcher import run_matcher
    results = run_matcher()
    _print_results("Match", results)


@cli.command()
@click.option("--no-llm", is_flag=True, default=False,
              help="Skip LLM classification (keyword rules only)")
def classify(no_llm):
    """Classify matched items into spending categories."""
    from classifier import run_classifier
    results = run_classifier(use_llm=not no_llm)
    _print_results("Classify", results)


@cli.command()
@click.option("--commit", is_flag=True, default=False,
              help="Actually write to Firefly III (default is dry-run)")
def enrich(commit):
    """Write enriched data to Firefly III.

    Runs in dry-run mode by default. Pass --commit to actually update Firefly III.
    """
    from writer import run_writer
    if not commit:
        click.echo("Running in DRY-RUN mode. Pass --commit to write changes.")
    results = run_writer(commit=commit)
    _print_results("Enrich", results)
    _fail_if(_enrich_failed(results), "Enrich")


@cli.command()
@click.option("--year", "-y", type=int, default=None, help="Year to fetch orders for")
@click.option("--time-filter", "-t", default=None,
              help="Time filter: 'last30', 'months-3', or 'year-YYYY'")
@click.option("--full-details", is_flag=True, default=False,
              help="Fetch full order details (slow)")
@click.option("--no-llm", is_flag=True, default=False,
              help="Skip LLM classification")
@click.option("--commit", is_flag=True, default=False,
              help="Actually write to Firefly III")
def run(year, time_filter, full_details, no_llm, commit):
    """Run the full pipeline: scrape -> match -> classify -> enrich."""
    from scraper import run_scraper
    from matcher import run_matcher
    from classifier import run_classifier
    from writer import run_writer

    click.echo("=== Step 1/4: Scraping Amazon ===")
    scrape_results = run_scraper(year=year, time_filter=time_filter, full_details=full_details)
    _print_results("Scrape", scrape_results)
    _fail_if(_scrape_failed(scrape_results), "Scrape")

    click.echo("\n=== Step 2/4: Matching transactions ===")
    match_results = run_matcher()
    _print_results("Match", match_results)

    click.echo("\n=== Step 3/4: Classifying items ===")
    classify_results = run_classifier(use_llm=not no_llm)
    _print_results("Classify", classify_results)

    click.echo("\n=== Step 4/4: Enriching Firefly III ===")
    if not commit:
        click.echo("(DRY-RUN mode, pass --commit to write changes)")
    enrich_results = run_writer(commit=commit)
    _print_results("Enrich", enrich_results)
    _fail_if(_enrich_failed(enrich_results), "Enrich")

    click.echo("\n=== Pipeline complete ===")


@cli.command()
def status():
    """Show database stats, last sync run, and match rates."""
    with db.get_db() as conn:
        stats = db.get_stats(conn)

    click.echo("=== Amazon Enrichment Pipeline Status ===\n")

    click.echo("Database counts:")
    click.echo(f"  Orders:       {stats['orders_count']}")
    click.echo(f"  Items:        {stats['items_count']}")
    click.echo(f"  Transactions: {stats['transactions_count']}")
    click.echo(f"  Matches:      {stats['matches_count']}")
    click.echo(f"  Cache entries: {stats['category_cache_count']}")

    click.echo(f"\nMatch breakdown:")
    click.echo(f"  Matched:   {stats['matches_matched']}")
    click.echo(f"  Ambiguous: {stats['matches_ambiguous']}")
    click.echo(f"  Unmatched: {stats['matches_unmatched']}")

    total_matches = stats["matches_matched"] + stats["matches_ambiguous"] + stats["matches_unmatched"]
    if total_matches > 0:
        rate = stats["matches_matched"] / total_matches * 100
        click.echo(f"  Match rate: {rate:.1f}%")

    click.echo(f"\nCategory classification:")
    click.echo(f"  By keyword: {stats['cache_keyword']}")
    click.echo(f"  By LLM:     {stats['cache_llm']}")
    click.echo(f"  Manual:     {stats['cache_manual']}")
    click.echo(f"  Uncategorized items: {stats['items_uncategorized']}")

    if stats["last_sync"]:
        sync = stats["last_sync"]
        click.echo(f"\nLast sync:")
        click.echo(f"  Time:         {sync['last_run']}")
        click.echo(f"  Status:       {sync['status']}")
        click.echo(f"  Orders:       {sync['orders_fetched']}")
        click.echo(f"  Items:        {sync['items_fetched']}")
        click.echo(f"  Transactions: {sync['transactions_fetched']}")
    else:
        click.echo("\nNo sync runs recorded yet.")

    click.echo("\nDatabase: Postgres (DATABASE_URL), schema amazon")


@cli.command("rules-load")
@click.argument("path", type=click.Path(dir_okay=False, allow_dash=True))
def rules_load(path):
    """Validate the rules document at PATH ('-' for stdin) and store it in
    Postgres (amazon.rules), verbatim. Prints counts only."""
    import pgstate
    with click.open_file(path, "r", encoding="utf-8") as f:
        text = f.read()
    try:
        rules = config.parse_rules_text(text, "rules document")
    except config.RulesError as e:
        logger.error("Rules not loaded: %s", e)
        sys.exit(1)
    pgstate.save_rules_text(text)
    config.reset_rules()
    if rules["unknown_keys"]:
        logger.warning("Rules document has unknown keys: %s", ", ".join(rules["unknown_keys"]))
    click.echo(f"Rules stored in Postgres: {len(rules['category_keywords'])} keyword rules, "
               f"fallback category {'set' if rules['llm_fallback_category'] else 'unset'}")


@cli.command("rules-dump")
@click.argument("path", type=click.Path(dir_okay=False, allow_dash=True))
def rules_dump(path):
    """Write the stored rules document to PATH ('-' for stdout), exactly as
    stored. Exits 1 when no rules are stored."""
    import pgstate
    text = pgstate.load_rules_text()
    if text is None:
        logger.error("No rules stored in Postgres (amazon.rules)")
        sys.exit(1)
    with click.open_file(path, "w", encoding="utf-8") as f:
        f.write(text)


def _scrape_failed(results: dict):
    """Reason the scrape failed, or None. Fetching the order history or the
    transaction list failing outright is a failure; a single order or
    transaction that could not be stored is not."""
    n = results.get("fetch_failures", 0)
    if n:
        return f"{n} Amazon fetch(es) failed (order history and/or transactions)"
    return None


def _enrich_failed(results: dict):
    """Reason the enrich step failed, or None: every matched record errored."""
    errors, matches = results.get("errors", 0), results.get("matches", 0)
    if matches and errors >= matches:
        return f"all {matches} matched records failed"
    return None


def _fail_if(reason, stage: str):
    """Exit 1 with an error log line when reason is set."""
    if reason:
        logger.error("%s FAILED: %s", stage, reason)
        sys.exit(1)


def _print_results(stage: str, results: dict):
    """Print a results dict in a readable format."""
    click.echo(f"\n{stage} results:")
    for key, value in results.items():
        click.echo(f"  {key}: {value}")


if __name__ == "__main__":
    cli()
