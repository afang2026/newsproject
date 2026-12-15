#!/usr/bin/env python3
"""
One-off backfill: rewrite every existing "Various scans" page's old
single-paragraph executive summary into the themed, linked format that
sync_notion.py now writes for new scans (see its
build_structured_summary_blocks / ask_claude_for_executive_summary_structured).

Safe to re-run: a page is skipped if its first content block isn't the old
plain "callout" type (i.e. it's already been backfilled, or doesn't look like
a scan page we should touch).

For each old-format page:
  1. Read its first-level blocks to find the old callout block and the
     nested "Articles" child database block.
  2. Pull every row from that Articles database (Title/Source/Link/AI
     Take/Storyline/Published).
  3. Ask Claude (same structured-summary prompt as sync_notion.py) to theme
     them, resolving each article's Storyline text against the live
     Storylines database so bullets can link straight to it.
  4. Insert the new blocks right after the old callout (so they land before
     the "---" divider and the Articles database), then archive the old
     callout. The divider and the Articles database block are never touched.

This script is NOT part of the recurring fetch-feeds.yml workflow - it's
meant to be run once (manually, via workflow_dispatch) to catch up pages
that predate the formatting change, then the workflow file can be deleted.

Required environment variables: same four as sync_notion.py -
ANTHROPIC_API_KEY, NOTION_TOKEN, NOTION_SCANS_DATA_SOURCE_ID,
NOTION_STORYLINES_DATA_SOURCE_ID.
"""

import sys
import urllib.error

from sync_notion import (
    ANTHROPIC_API_KEY,
    NOTION_SCANS_DATA_SOURCE_ID,
    NOTION_STORYLINES_DATA_SOURCE_ID,
    NOTION_TOKEN,
    ask_claude_for_executive_summary_structured,
    build_structured_summary_blocks,
    describe_error,
    fatal,
    http_json,
    notion_headers,
)

NOTION_API = "https://api.notion.com/v1"


def require_env():
    missing = [
        name
        for name, value in (
            ("ANTHROPIC_API_KEY", ANTHROPIC_API_KEY),
            ("NOTION_TOKEN", NOTION_TOKEN),
            ("NOTION_SCANS_DATA_SOURCE_ID", NOTION_SCANS_DATA_SOURCE_ID),
            ("NOTION_STORYLINES_DATA_SOURCE_ID", NOTION_STORYLINES_DATA_SOURCE_ID),
        )
        if not value
    ]
    if missing:
        fatal(f"missing required environment variable(s): {', '.join(missing)}")


def query_all_pages(data_source_id):
    """Every page (id + title) in a data source, paginating as needed."""
    pages = []
    cursor = None
    while True:
        payload = {"start_cursor": cursor} if cursor else {}
        data = http_json(
            f"{NOTION_API}/data_sources/{data_source_id}/query",
            method="POST",
            headers=notion_headers(),
            payload=payload,
        )
        for page in data.get("results", []):
            # Find the title-type property by its type, not by name or dict
            # iteration order - the properties dict's key order isn't
            # guaranteed to put the title property first, and different
            # databases name it differently ("Name" vs "Title").
            title_prop = next(
                (p for p in page.get("properties", {}).values() if isinstance(p, dict) and p.get("type") == "title"),
                None,
            )
            title = plain_text(title_prop) if title_prop else ""
            pages.append((page["id"], title))
        if not data.get("has_more"):
            break
        cursor = data.get("next_cursor")
    return pages


def plain_text(prop):
    """Extract plain text from a Notion property value, regardless of type."""
    if not isinstance(prop, dict):
        return ""
    kind = prop.get("type")
    if kind == "title":
        return "".join(t.get("plain_text", "") for t in prop.get("title", []))
    if kind == "rich_text":
        return "".join(t.get("plain_text", "") for t in prop.get("rich_text", []))
    if kind == "select":
        return (prop.get("select") or {}).get("name", "") or ""
    if kind == "url":
        return prop.get("url") or ""
    if kind == "date":
        return (prop.get("date") or {}).get("start", "") or ""
    return ""


def get_block_children(block_id):
    children = []
    cursor = None
    while True:
        url = f"{NOTION_API}/blocks/{block_id}/children?page_size=100"
        if cursor:
            url += f"&start_cursor={cursor}"
        data = http_json(url, method="GET", headers=notion_headers())
        children.extend(data.get("results", []))
        if not data.get("has_more"):
            break
        cursor = data.get("next_cursor")
    return children


def find_articles_data_source_id(page_id):
    """The Articles database is a child_database block on the scan page."""
    for block in get_block_children(page_id):
        if block.get("type") == "child_database":
            db = http_json(f"{NOTION_API}/databases/{block['id']}", method="GET", headers=notion_headers())
            sources = db.get("data_sources") or []
            if sources:
                return sources[0]["id"]
    return None


def query_article_rows(data_source_id):
    """Returns a list of (item_dict, ai_take, display_title, storyline_title)."""
    rows = []
    cursor = None
    while True:
        payload = {"start_cursor": cursor} if cursor else {}
        data = http_json(
            f"{NOTION_API}/data_sources/{data_source_id}/query",
            method="POST",
            headers=notion_headers(),
            payload=payload,
        )
        for page in data.get("results", []):
            props = page.get("properties", {})
            title = plain_text(props.get("Title"))
            ai_take = plain_text(props.get("AI Take"))
            storyline_title = plain_text(props.get("Storyline")) or None
            item = {
                "title": title,
                "link": plain_text(props.get("Link")) or None,
                "source": plain_text(props.get("Source")),
                "published": plain_text(props.get("Published")) or None,
            }
            rows.append((item, ai_take, title, storyline_title))
        if not data.get("has_more"):
            break
        cursor = data.get("next_cursor")
    rows.sort(key=lambda r: r[0].get("published") or "")
    return rows


def build_storyline_lookup():
    """{normalized_title: page_id} for every page in the Storylines database,
    so backfilled bullets can link straight to a matching storyline."""
    lookup = {}
    for page_id, title in query_all_pages(NOTION_STORYLINES_DATA_SOURCE_ID):
        if title:
            lookup[title.strip().lower()] = page_id
    return lookup


NOTION_MAX_CHILDREN_PER_REQUEST = 100


def insert_blocks_after(parent_id, after_block_id, children):
    """Notion rejects more than 100 children per children-append call, and
    scan pages with 100+ articles easily produce more than 100 blocks. Insert
    in batches, each chained after the previous batch's last block, so
    ordering is preserved even though it takes several requests."""
    cursor = after_block_id
    for start in range(0, len(children), NOTION_MAX_CHILDREN_PER_REQUEST):
        batch = children[start : start + NOTION_MAX_CHILDREN_PER_REQUEST]
        data = http_json(
            f"{NOTION_API}/blocks/{parent_id}/children",
            method="PATCH",
            headers=notion_headers(),
            payload={"children": batch, "after": cursor},
        )
        results = data.get("results") or []
        if results:
            cursor = results[-1]["id"]


def archive_block(block_id):
    http_json(
        f"{NOTION_API}/blocks/{block_id}",
        method="PATCH",
        headers=notion_headers(),
        payload={"archived": True},
    )


def backfill_page(page_id, page_title, storyline_lookup):
    top_blocks = get_block_children(page_id)
    if not top_blocks or top_blocks[0].get("type") != "callout":
        print(f"SKIP {page_title!r}: already backfilled (or unexpected layout), first block is "
              f"{top_blocks[0].get('type') if top_blocks else '(none)'!r}.")
        return "skipped"

    old_callout_id = top_blocks[0]["id"]
    articles_ds_id = find_articles_data_source_id(page_id)
    if not articles_ds_id:
        print(f"SKIP {page_title!r}: couldn't find its Articles database.")
        return "skipped"

    rows = query_article_rows(articles_ds_id)
    if not rows:
        print(f"SKIP {page_title!r}: Articles database is empty.")
        return "skipped"

    processed = [(item, ai_take, display_title) for item, ai_take, display_title, _ in rows]
    storyline_titles = [storyline_title for _, _, _, storyline_title in rows]
    storyline_page_ids = [
        storyline_lookup.get(t.strip().lower()) if t else None for t in storyline_titles
    ]

    try:
        themes = ask_claude_for_executive_summary_structured(processed, storyline_titles)
    except urllib.error.URLError as e:
        print(f"FAIL {page_title!r}: structured summary call failed: {describe_error(e)}")
        return "failed"
    if not themes:
        print(f"FAIL {page_title!r}: structured summary returned nothing usable.")
        return "failed"

    new_blocks = build_structured_summary_blocks(themes, processed, storyline_titles, storyline_page_ids)
    # The last block build_structured_summary_blocks adds is a divider; the
    # page already has its own "---" divider after the old callout, so drop
    # the duplicate to avoid two dividers back to back.
    if new_blocks and new_blocks[-1].get("type") == "divider":
        new_blocks = new_blocks[:-1]

    try:
        insert_blocks_after(page_id, old_callout_id, new_blocks)
        archive_block(old_callout_id)
    except urllib.error.URLError as e:
        print(f"FAIL {page_title!r}: could not write new blocks: {describe_error(e)}")
        return "failed"

    print(f"OK {page_title!r}: {len(rows)} articles -> {len(themes)} themed sections.")
    return "done"


def main():
    require_env()
    pages = query_all_pages(NOTION_SCANS_DATA_SOURCE_ID)
    print(f"Found {len(pages)} scan page(s) total.")
    storyline_lookup = build_storyline_lookup()
    print(f"Loaded {len(storyline_lookup)} storyline title(s) for linking.")

    counts = {"done": 0, "skipped": 0, "failed": 0}
    for page_id, page_title in pages:
        try:
            result = backfill_page(page_id, page_title, storyline_lookup)
        except urllib.error.URLError as e:
            print(f"FAIL {page_title!r}: {describe_error(e)}")
            result = "failed"
        counts[result] += 1

    print(f"\nDone: {counts['done']} backfilled, {counts['skipped']} skipped, {counts['failed']} failed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
