#!/usr/bin/env python3
"""
Run the hybrid miner pipeline locally and print all results and timing.

Usage:
  python -m miner.hybrid.run_local
  python -m miner.hybrid.run_local "Your statement to fact-check here"
  python -m miner.hybrid.run_local --statement "The Earth is flat."

Requires SERPAPI_KEY or SEARXNG_URL in the environment or .env.
"""
import argparse
import asyncio
import os
import sys
import time

# Reduce Bittensor log noise when running locally
os.environ.setdefault("BT_LOGGING_LEVEL", "warning")

from dotenv import load_dotenv
load_dotenv()

from miner.hybrid.pipeline import run_pipeline_async_with_timing

DEFAULT_STATEMENT = "The Earth orbits the Sun and is approximately 93 million miles away."


def main():
    parser = argparse.ArgumentParser(
        description="Run hybrid miner pipeline locally and show results and timing."
    )
    parser.add_argument(
        "statement",
        nargs="?",
        default=DEFAULT_STATEMENT,
        help="Statement to fact-check (default: a sample astronomy claim).",
    )
    parser.add_argument(
        "--request-id",
        default="local-run",
        help="Request ID used in logs (default: local-run).",
    )
    parser.add_argument(
        "--sources",
        nargs="*",
        default=[],
        help="Optional preferred source URLs to try first.",
    )
    args = parser.parse_args()
    statement = args.statement.strip() if args.statement else DEFAULT_STATEMENT

    if not os.environ.get("SERPAPI_KEY") and not os.environ.get("SEARXNG_URL"):
        print("Warning: No SERPAPI_KEY or SEARXNG_URL set. Search will return no URLs.", file=sys.stderr)
        print("Set one of them in .env or export to get evidence.\n", file=sys.stderr)

    print("=" * 72)
    print("HYBRID MINER – LOCAL RUN")
    print("=" * 72)
    print(f"Statement: {statement}")
    print(f"Request ID: {args.request_id}")
    if args.sources:
        print(f"Preferred sources: {args.sources}")
    print()

    try:
        evidence, timings = asyncio.run(
            run_pipeline_async_with_timing(
                statement=statement,
                request_id=args.request_id,
                preferred_sources=args.sources or None,
                blacklisted_domains=None,
            )
        )
    except Exception as e:
        print(f"Error: {e}")
        raise

    # --- Timing breakdown ---
    print("-" * 72)
    print("TIMING")
    print("-" * 72)
    print(f"  Search (discovery):   {timings['search_s']:.2f}s  (URLs found: {timings['urls_from_search']})")
    print(f"  Filter & rank:         {timings['filter_s']:.2f}s  (URLs after filter: {timings['urls_after_filter']})")
    print(f"  Fetch & extract:       {timings['fetch_s']:.2f}s  (pages fetched: {timings['urls_fetched']})")
    print(f"  Select & verify:       {timings['select_verify_s']:.2f}s  (candidates: {timings['candidates_count']})")
    print(f"  TOTAL:                 {timings['total_s']:.2f}s")
    print()

    # --- Results summary ---
    print("-" * 72)
    print("RESULTS")
    print("-" * 72)
    print(f"Evidence count: {len(evidence)}")
    print()

    if not evidence:
        print("No evidence returned (search may have failed or no verified snippets found).")
        return 0

    for i, ev in enumerate(evidence, 1):
        print(f"--- Evidence {i} ---")
        print(f"URL:    {ev.url}")
        print(f"Excerpt: {ev.excerpt}")
        print()

    print("=" * 72)
    print("DONE")
    print("=" * 72)
    return 0


if __name__ == "__main__":
    sys.exit(main())
