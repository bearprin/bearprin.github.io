#!/usr/bin/env python3

"""Fetch Google Scholar citation stats via SerpApi and update the site.

Runs on the gh-pages branch (the static site actually served). Fetches author
metrics and publications from SerpApi's `google_scholar_author` engine using
only the Python standard library, writes `assets/json/citations.json`, and
keeps the static fallback numbers in `index.html` in sync.

Only writes changes when citation data actually changes (unless `--force` is
passed), preventing empty date-only commits.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

SCHOLAR_USER_ID = "DqEP_nIAAAAJ"
OUTPUT_FILE = "assets/json/citations.json"
INDEX_FILE = "index.html"
SERPAPI_ENDPOINT = "https://serpapi.com/search.json"
PAGE_SIZE = 100
MAX_PAGES = 10
REQUEST_TIMEOUT = 30
MAX_RETRIES = 3

INDEX_CITATION_RE = re.compile(
    r'(<a\s+href="https://scholar\.google\.com/citations\?user='
    + re.escape(SCHOLAR_USER_ID)
    + r'[^"]*"[^>]*>\s*<strong[^>]*>)\d+(</strong>\s*citations\s*·\s*h-index\s*<strong[^>]*>)\d+(</strong>)'
)


def _redact_api_key(text: str, api_key: str) -> str:
    return text.replace(api_key, "***") if api_key else text


def fetch_serpapi_page(api_key: str, start: int = 0) -> dict:
    """Fetch a single page from SerpApi google_scholar_author with retries."""
    params = urllib.parse.urlencode(
        {
            "engine": "google_scholar_author",
            "author_id": SCHOLAR_USER_ID,
            "hl": "en",
            "num": PAGE_SIZE,
            "start": start,
            "api_key": api_key,
        }
    )
    url = f"{SERPAPI_ENDPOINT}?{params}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "bearprin-homepage-citation-updater/1.0"},
    )

    last_err: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            if "error" in payload:
                raise RuntimeError(f"SerpApi returned error: {payload['error']}")
            return payload
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, RuntimeError) as exc:
            last_err = exc
            safe_msg = _redact_api_key(str(exc), api_key)
            print(f"Attempt {attempt}/{MAX_RETRIES} (start={start}) failed: {safe_msg}")
            if attempt < MAX_RETRIES:
                time.sleep(2 * attempt)

    raise RuntimeError(
        f"Failed to fetch SerpApi data after {MAX_RETRIES} attempts: "
        f"{_redact_api_key(str(last_err), api_key)}"
    )


def parse_metrics(payload: dict) -> tuple[int, int, int]:
    """Extract (total_citations, h_index, i10_index) from SerpApi response."""
    table = (payload.get("cited_by") or {}).get("table") or []
    total = 0
    h_index = 0
    i10_index = 0
    for row in table:
        if "citations" in row:
            total = int((row["citations"] or {}).get("all") or 0)
        elif "h_index" in row:
            h_index = int((row["h_index"] or {}).get("all") or 0)
        elif "i10_index" in row:
            i10_index = int((row["i10_index"] or {}).get("all") or 0)
    return total, h_index, i10_index


def fetch_all_citations(api_key: str) -> dict:
    """Fetch full author citation metrics and all publications via SerpApi."""
    first_page = fetch_serpapi_page(api_key, start=0)
    total, h_index, i10_index = parse_metrics(first_page)

    articles = list(first_page.get("articles") or [])
    page = first_page
    for page_idx in range(1, MAX_PAGES):
        pagination = page.get("serpapi_pagination") or {}
        if not pagination.get("next"):
            break
        page = fetch_serpapi_page(api_key, start=page_idx * PAGE_SIZE)
        more = page.get("articles") or []
        if not more:
            break
        articles.extend(more)

    papers: dict[str, dict] = {}
    for article in articles:
        pub_id = article.get("citation_id")
        if not pub_id:
            print(
                f"Warning: No citation_id for '{article.get('title', 'Unknown')}'. Skipping."
            )
            continue
        cited_by = article.get("cited_by") or {}
        citations = int(cited_by.get("value") or 0)
        year = str(article.get("year") or "").strip() or "Unknown Year"
        papers[pub_id] = {
            "citations": citations,
            "title": str(article.get("title") or "Unknown Title").strip(),
            "year": year,
        }

    return {
        "h_index": h_index,
        "i10_index": i10_index,
        "papers": papers,
        "total": total,
    }


def load_existing(path: str) -> dict | None:
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def comparable_snapshot(data: dict) -> dict:
    return {
        "h_index": data.get("h_index"),
        "i10_index": data.get("i10_index"),
        "papers": data.get("papers"),
        "total": data.get("total"),
    }


def sync_index_html(total: int, h_index: int) -> bool:
    """Update the static fallback citation counts in index.html if needed."""
    if not os.path.exists(INDEX_FILE):
        return False

    with open(INDEX_FILE, "r", encoding="utf-8") as f:
        html_text = f.read()

    new_html, count = INDEX_CITATION_RE.subn(
        rf"\g<1>{total}\g<2>{h_index}\g<3>", html_text, count=1
    )
    if count != 1:
        print(f"Warning: Could not locate citation snippet in {INDEX_FILE}; skipping HTML sync.")
        return False
    if new_html == html_text:
        return False

    with open(INDEX_FILE, "w", encoding="utf-8") as f:
        f.write(new_html)
    print(f"Updated static fallback metrics in {INDEX_FILE} ({total} citations, h-index {h_index}).")
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="Update Google Scholar citations via SerpApi.")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Write citations.json even if metrics and papers have not changed.",
    )
    args = parser.parse_args()

    api_key = os.environ.get("SERPAPI_API_KEY", "").strip()
    if not api_key:
        print(
            "Error: SERPAPI_API_KEY environment variable is not set. "
            f"Keeping existing {OUTPUT_FILE} unchanged."
        )
        return 1

    print(f"Fetching citations for Google Scholar ID: {SCHOLAR_USER_ID} via SerpApi")
    try:
        fetched = fetch_all_citations(api_key)
    except Exception as exc:
        print(
            f"Error fetching author data for '{SCHOLAR_USER_ID}': "
            f"{_redact_api_key(str(exc), api_key)}. Keeping existing {OUTPUT_FILE} unchanged."
        )
        return 1

    if fetched["total"] <= 0 or not fetched["papers"]:
        print(f"Fetched empty or invalid data. Keeping existing {OUTPUT_FILE} unchanged.")
        return 1

    print(
        f"Author totals — citations: {fetched['total']}, "
        f"h-index: {fetched['h_index']}, i10-index: {fetched['i10_index']}, "
        f"papers: {len(fetched['papers'])}"
    )

    existing = load_existing(OUTPUT_FILE)
    data_changed = existing is None or comparable_snapshot(existing) != comparable_snapshot(fetched)

    if not data_changed and not args.force:
        print(f"No citation changes detected; {OUTPUT_FILE} left unchanged.")
        # Still ensure index.html static fallback matches citations.json.
        sync_index_html(fetched["total"], fetched["h_index"])
        return 0

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    output_data = {
        "h_index": fetched["h_index"],
        "i10_index": fetched["i10_index"],
        "papers": fetched["papers"],
        "total": fetched["total"],
        "updated": today,
    }

    os.makedirs(os.path.dirname(OUTPUT_FILE), exist_ok=True)
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(output_data, f, indent=2, sort_keys=True, ensure_ascii=False)
        f.write("\n")
    print(f"Citation data saved to {OUTPUT_FILE}")

    sync_index_html(fetched["total"], fetched["h_index"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
