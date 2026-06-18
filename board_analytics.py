#!/usr/bin/env python3
"""
Board Analytics for Home Assistant GitHub Project #45.

Queries the GitHub Projects V2 GraphQL API to produce a weekly
status report covering:
  - Stale items (In Progress without a status change for N+ days)
  - Items started (moved to In Progress) per calendar week
  - Items completed (moved to Done) per calendar week
  - Board summary by status

Uses ISO 8601 calendar weeks (Monday through Sunday).

Requirements:
    pip install requests

Usage:
    python board_analytics.py --html
    python board_analytics.py --html my_report.html
    python board_analytics.py --weeks 6 --stale-days 10
    python board_analytics.py --json
"""

import argparse
import html as html_module
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone, timedelta

try:
    import requests
except ImportError:
    print("Missing dependency: pip install requests", file=sys.stderr)
    sys.exit(1)


GRAPHQL_ENDPOINT = "https://api.github.com/graphql"
ORG = "home-assistant"
PROJECT_NUMBER = 45


# ---------------------------------------------------------------------------
# GraphQL
# ---------------------------------------------------------------------------

def graphql_request(token: str, query: str, variables: dict = None) -> dict:
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    payload = {"query": query}
    if variables:
        payload["variables"] = variables

    resp = requests.post(GRAPHQL_ENDPOINT, headers=headers, json=payload, timeout=30)
    resp.raise_for_status()
    data = resp.json()

    if "errors" in data:
        for err in data["errors"]:
            print(f"GraphQL error: {err.get('message', err)}", file=sys.stderr)
        if not data.get("data"):
            sys.exit(1)

    return data["data"]


PROJECT_ITEMS_QUERY = """
query($org: String!, $projectNumber: Int!, $cursor: String) {
  organization(login: $org) {
    projectV2(number: $projectNumber) {
      items(first: 100, after: $cursor) {
        pageInfo {
          hasNextPage
          endCursor
        }
        nodes {
          id
          content {
            ... on Issue {
              number
              title
              url
              state
              closedAt
              createdAt
              issueType {
                name
              }
              repository {
                name
              }
              assignees(first: 5) {
                nodes {
                  login
                }
              }
              parent {
                number
                title
                repository {
                  name
                }
              }
            }
            ... on DraftIssue {
              title
              createdAt
            }
          }
          fieldValues(first: 20) {
            nodes {
              ... on ProjectV2ItemFieldSingleSelectValue {
                name
                optionId
                updatedAt
                field {
                  ... on ProjectV2SingleSelectField {
                    name
                  }
                }
              }
            }
          }
        }
      }
    }
  }
}
"""


# ---------------------------------------------------------------------------
# Data fetching and parsing
# ---------------------------------------------------------------------------

def fetch_all_items(token: str) -> list:
    items = []
    cursor = None

    while True:
        variables = {
            "org": ORG,
            "projectNumber": PROJECT_NUMBER,
            "cursor": cursor,
        }
        data = graphql_request(token, PROJECT_ITEMS_QUERY, variables)
        project = data["organization"]["projectV2"]
        page = project["items"]
        items.extend(page["nodes"])

        if page["pageInfo"]["hasNextPage"]:
            cursor = page["pageInfo"]["endCursor"]
        else:
            break

    return items


def parse_item(node: dict) -> dict | None:
    content = node.get("content")
    if not content:
        return None

    status_name = None
    status_updated = None

    for fv in node.get("fieldValues", {}).get("nodes", []):
        if not fv:
            continue
        field = fv.get("field")
        if field and field.get("name") == "Status":
            status_name = fv.get("name")
            raw_ts = fv.get("updatedAt")
            if raw_ts:
                status_updated = datetime.fromisoformat(
                    raw_ts.replace("Z", "+00:00")
                )
            break

    repo_data = content.get("repository", {})
    assignee_data = content.get("assignees", {})
    parent_data = content.get("parent")
    issue_type_data = content.get("issueType")
    is_draft = "repository" not in content

    repo_name = repo_data.get("name") if repo_data else None

    issue_type = None
    if issue_type_data and issue_type_data.get("name"):
        issue_type = issue_type_data["name"]
    elif repo_name == "epics":
        issue_type = "Epic"

    return {
        "number": content.get("number"),
        "title": content.get("title", "(untitled)"),
        "repo": repo_name,
        "url": content.get("url"),
        "state": content.get("state"),
        "issue_type": issue_type,
        "assignees": (
            [a["login"] for a in assignee_data.get("nodes", [])]
            if assignee_data
            else []
        ),
        "status": status_name,
        "status_updated": status_updated,
        "parent_number": parent_data["number"] if parent_data else None,
        "parent_title": parent_data["title"] if parent_data else None,
        "parent_repo": (
            parent_data["repository"]["name"]
            if parent_data and parent_data.get("repository")
            else None
        ),
        "created_at": content.get("createdAt"),
        "closed_at": content.get("closedAt"),
        "is_draft": is_draft,
    }


def is_epic(item: dict) -> bool:
    if item.get("issue_type", "").lower() == "epic":
        return True
    if item.get("repo") == "epics":
        return True
    return False


# ---------------------------------------------------------------------------
# Grouping and sorting helpers
# ---------------------------------------------------------------------------

def iso_week_bounds(year: int, week: int) -> tuple[datetime, datetime]:
    jan4 = datetime(year, 1, 4, tzinfo=timezone.utc)
    start_of_week1 = jan4 - timedelta(days=jan4.weekday())
    monday = start_of_week1 + timedelta(weeks=week - 1)
    sunday = monday + timedelta(days=6, hours=23, minutes=59, seconds=59)
    return monday, sunday


def sort_items(items: list) -> list:
    return sorted(items, key=lambda x: (x["repo"] or "", x["number"] or 0))


def group_by_epic(items: list) -> list[tuple[dict | None, list[dict]]]:
    """Group items by parent epic.

    Returns a list of (epic_info_or_None, sorted_items) tuples.
    Epic groups come first (sorted by epic title), ungrouped items last.
    """
    groups: dict[tuple, list[dict]] = {}
    for item in items:
        if item.get("parent_number"):
            key = (item["parent_repo"], item["parent_number"], item["parent_title"])
        else:
            key = (None, None, None)
        groups.setdefault(key, []).append(item)

    result = []

    # Named epic groups, sorted by epic title
    epic_keys = sorted(
        [k for k in groups if k[0] is not None],
        key=lambda k: (k[2] or "").lower(),
    )
    for key in epic_keys:
        epic_info = {"repo": key[0], "number": key[1], "title": key[2]}
        result.append((epic_info, sort_items(groups[key])))

    # Ungrouped
    ungrouped_key = (None, None, None)
    if ungrouped_key in groups:
        result.append((None, sort_items(groups[ungrouped_key])))

    return result


# ---------------------------------------------------------------------------
# Plain text report
# ---------------------------------------------------------------------------

def format_item_line(item: dict, show_parent: bool = True) -> str:
    repo = item["repo"] or "draft"
    ref = f"{repo}#{item['number']}" if item["number"] else repo
    assignees = (
        ", ".join(f"@{a}" for a in item["assignees"])
        if item["assignees"]
        else "unassigned"
    )
    tag = f"  [{item['issue_type']}]" if item.get("issue_type") else ""
    line = f"  {ref}  {item['title']}  ({assignees}){tag}"

    if show_parent and item.get("parent_title"):
        parent_ref = f"{item['parent_repo']}#{item['parent_number']}"
        line += f"\n    ^ Epic: {parent_ref}  {item['parent_title']}"

    return line


def run_text_report(items: list, num_weeks: int, stale_days: int):
    now = datetime.now(timezone.utc)
    current_year, current_week, _ = now.isocalendar()

    # Stale first
    stale_cutoff = now - timedelta(days=stale_days)
    stale = sorted(
        [
            i for i in items
            if i["status"] == "In Progress"
            and i["status_updated"]
            and i["status_updated"] < stale_cutoff
            and not is_epic(i)
        ],
        key=lambda x: x["status_updated"],
    )

    print(f"{'=' * 50}")
    print(f"Stale items (In Progress > {stale_days} days, excluding Epics)")
    print(f"{'=' * 50}")
    if stale:
        for item in stale:
            days_stuck = (now - item["status_updated"]).days
            print(format_item_line(item))
            print(f"    Status unchanged for {days_stuck} days (since {item['status_updated'].strftime('%Y-%m-%d')})")
    else:
        print("  (none)")

    # Weeks, newest first
    for week_offset in range(0, num_weeks):
        target_dt = now - timedelta(weeks=week_offset)
        iso_year, iso_week, _ = target_dt.isocalendar()
        wk_start, wk_end = iso_week_bounds(iso_year, iso_week)
        is_current = iso_year == current_year and iso_week == current_week

        tag = "  [current]" if is_current else ""
        header = f"Week {iso_week} ({wk_start.strftime('%Y-%m-%d')} to {wk_end.strftime('%Y-%m-%d')}){tag}"
        print(f"\n{'=' * len(header)}")
        print(header)
        print(f"{'=' * len(header)}")

        started = sort_items([
            i for i in items
            if i["status"] == "In Progress"
            and i["status_updated"]
            and wk_start <= i["status_updated"] <= wk_end
        ])
        completed = sort_items([
            i for i in items
            if i["status"] == "Done"
            and i["status_updated"]
            and wk_start <= i["status_updated"] <= wk_end
        ])

        print(f"\nStarted ({len(started)}):")
        for item in started:
            print(format_item_line(item))
        if not started:
            print("  (none)")

        print(f"\nCompleted ({len(completed)}):")
        for item in completed:
            print(format_item_line(item))
        if not completed:
            print("  (none)")

    # Summary
    print(f"\n{'=' * 30}")
    print("Board summary")
    print(f"{'=' * 30}")
    status_counts: dict[str, int] = {}
    for item in items:
        s = item["status"] or "(no status)"
        status_counts[s] = status_counts.get(s, 0) + 1
    for status in ["Todo", "In Progress", "Done"]:
        print(f"  {status}: {status_counts.pop(status, 0)}")
    for status, count in sorted(status_counts.items()):
        print(f"  {status}: {count}")
    print(f"  Total: {len(items)}")


# ---------------------------------------------------------------------------
# HTML report
# ---------------------------------------------------------------------------

HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Board Analytics - HA Project #45</title>
<style>
  :root {{
    --bg: #ffffff;
    --bg-card: #f8f9fa;
    --bg-hover: #f0f1f3;
    --text: #1a1a1a;
    --text-muted: #5a6270;
    --border: #dee2e6;
    --accent-started: #2563eb;
    --accent-started-bg: #eff6ff;
    --accent-completed: #16a34a;
    --accent-completed-bg: #f0fdf4;
    --accent-stale: #d97706;
    --accent-stale-bg: #fffbeb;
    --accent-stale-border: #fbbf24;
    --accent-todo: #6b7280;
    --accent-epic: #7c3aed;
    --accent-epic-bg: #f5f3ff;
    --tag-bg: #e5e7eb;
  }}
  @media (prefers-color-scheme: dark) {{
    :root {{
      --bg: #0d1117;
      --bg-card: #161b22;
      --bg-hover: #1c2129;
      --text: #e6edf3;
      --text-muted: #8b949e;
      --border: #30363d;
      --accent-started-bg: #0d1b2e;
      --accent-completed-bg: #0a1f13;
      --accent-stale-bg: #1f1506;
      --accent-stale-border: #92600a;
      --accent-epic-bg: #1a0e2e;
      --tag-bg: #30363d;
    }}
  }}
  * {{ margin: 0; padding: 0; box-sizing: border-box; }}
  body {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.5;
    padding: 2rem;
    max-width: 1000px;
    margin: 0 auto;
  }}
  h1 {{ font-size: 1.5rem; font-weight: 600; margin-bottom: 0.25rem; }}
  .subtitle {{
    color: var(--text-muted);
    font-size: 0.875rem;
    margin-bottom: 2rem;
  }}

  /* Summary bar */
  .summary-bar {{
    display: flex;
    gap: 1.5rem;
    margin-bottom: 2rem;
    flex-wrap: wrap;
  }}
  .summary-stat {{
    background: var(--bg-card);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 0.75rem 1.25rem;
    min-width: 100px;
  }}
  .summary-stat .count {{ font-size: 1.5rem; font-weight: 700; }}
  .summary-stat .label {{
    font-size: 0.75rem;
    color: var(--text-muted);
    text-transform: uppercase;
    letter-spacing: 0.05em;
  }}

  /* Filter bar */
  .filter-bar {{
    display: flex;
    align-items: flex-end;
    gap: 1rem;
    margin-bottom: 1.5rem;
    flex-wrap: wrap;
  }}
  .filter-group {{
    display: flex;
    flex-direction: column;
    gap: 0.25rem;
  }}
  .filter-group label {{
    font-size: 0.7rem;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.05em;
    color: var(--text-muted);
  }}
  .filter-group select,
  .filter-group input[type="text"] {{
    font-family: inherit;
    font-size: 0.85rem;
    padding: 0.4rem 0.6rem;
    border: 1px solid var(--border);
    border-radius: 6px;
    background: var(--bg-card);
    color: var(--text);
    min-width: 160px;
  }}
  .filter-group select {{ cursor: pointer; }}
  .filter-group input[type="text"] {{ min-width: 200px; }}
  .filter-group select:focus,
  .filter-group input[type="text"]:focus {{
    outline: 2px solid var(--accent-started);
    outline-offset: -1px;
  }}
  #filter-reset {{
    font-family: inherit;
    font-size: 0.8rem;
    padding: 0.4rem 0.75rem;
    border: 1px solid var(--border);
    border-radius: 6px;
    background: var(--bg-card);
    color: var(--text-muted);
    cursor: pointer;
  }}
  #filter-reset:hover {{ background: var(--bg-hover); }}
  .filter-active {{
    border-color: var(--accent-started) !important;
  }}
  .hidden {{ display: none !important; }}

  /* Stale section */
  .stale-section {{
    background: var(--accent-stale-bg);
    border: 1px solid var(--accent-stale-border);
    border-radius: 8px;
    padding: 1.25rem;
    margin-bottom: 2rem;
  }}
  .stale-section summary {{
    font-size: 0.9rem;
    font-weight: 600;
    color: var(--accent-stale);
    cursor: pointer;
    display: flex;
    align-items: center;
    gap: 0.5rem;
    list-style: none;
  }}
  .stale-section summary::-webkit-details-marker {{ display: none; }}
  .stale-section summary::before {{
    content: "\\25B6";
    font-size: 0.6rem;
    transition: transform 0.15s;
  }}
  .stale-section[open] summary::before {{ transform: rotate(90deg); }}
  .stale-section .inner {{ margin-top: 0.75rem; }}

  /* Week sections */
  .week-section {{
    border: 1px solid var(--border);
    border-radius: 8px;
    margin-bottom: 1rem;
    overflow: hidden;
  }}
  .week-section summary {{
    padding: 0.75rem 1rem;
    background: var(--bg-card);
    font-size: 1rem;
    font-weight: 600;
    cursor: pointer;
    display: flex;
    align-items: center;
    gap: 0.5rem;
    list-style: none;
    user-select: none;
  }}
  .week-section summary::-webkit-details-marker {{ display: none; }}
  .week-section summary::before {{
    content: "\\25B6";
    font-size: 0.6rem;
    transition: transform 0.15s;
  }}
  .week-section[open] summary::before {{ transform: rotate(90deg); }}
  .week-section .week-body {{ padding: 0.75rem 1rem 1rem; }}

  .current-badge {{
    background: var(--accent-started);
    color: white;
    font-size: 0.65rem;
    font-weight: 600;
    padding: 0.15rem 0.5rem;
    border-radius: 999px;
    text-transform: uppercase;
    letter-spacing: 0.05em;
  }}

  .week-counts {{
    margin-left: auto;
    display: flex;
    gap: 0.75rem;
    font-size: 0.8rem;
    font-weight: 500;
  }}
  .week-counts .wc-started {{ color: var(--accent-started); }}
  .week-counts .wc-completed {{ color: var(--accent-completed); }}

  /* Status groups (started/completed) within a week */
  .status-group {{ margin-bottom: 1rem; }}
  .status-group:last-child {{ margin-bottom: 0; }}
  .status-group-header {{
    font-size: 0.8rem;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.05em;
    margin-bottom: 0.5rem;
    display: flex;
    align-items: center;
    gap: 0.5rem;
  }}
  .status-group-header.started {{ color: var(--accent-started); }}
  .status-group-header.completed {{ color: var(--accent-completed); }}

  .group-count {{
    background: var(--tag-bg);
    color: var(--text-muted);
    font-size: 0.7rem;
    padding: 0.1rem 0.4rem;
    border-radius: 999px;
  }}

  /* Epic groups within a status group */
  .epic-group {{
    margin-bottom: 0.75rem;
    margin-left: 0.25rem;
    padding-left: 0.75rem;
    border-left: 2px solid var(--accent-epic);
  }}
  .epic-group-header {{
    font-size: 0.8rem;
    font-weight: 600;
    color: var(--accent-epic);
    margin-bottom: 0.25rem;
    cursor: pointer;
    display: flex;
    align-items: center;
    gap: 0.4rem;
    list-style: none;
  }}
  .epic-group-header::-webkit-details-marker {{ display: none; }}
  .epic-group-header::before {{
    content: "\\25B6";
    font-size: 0.5rem;
    transition: transform 0.15s;
    flex-shrink: 0;
  }}
  .epic-group[open] > .epic-group-header::before {{ transform: rotate(90deg); }}
  .epic-group-header a {{
    color: var(--accent-epic);
    text-decoration: none;
  }}
  .epic-group-header a:hover {{ text-decoration: underline; }}
  .ungrouped {{
    border-left-color: var(--border);
  }}
  .ungrouped .epic-group-header {{ color: var(--text-muted); }}

  .opportunity-badge {{
    font-size: 0.75rem;
    color: var(--text-muted);
    padding: 0.15rem 0 0.35rem 0;
    font-style: italic;
  }}

  /* Items */
  .item-list {{ list-style: none; }}
  .item {{
    padding: 0.35rem 0.5rem;
    border-radius: 5px;
    margin-bottom: 1px;
    font-size: 0.85rem;
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: 0.35rem;
  }}
  .item:hover {{ background: var(--bg-hover); }}
  .item-ref {{
    font-family: "SFMono-Regular", Consolas, "Liberation Mono", Menlo, monospace;
    font-size: 0.78rem;
    color: var(--text-muted);
    white-space: nowrap;
  }}
  .item-ref a {{ color: var(--text-muted); text-decoration: none; }}
  .item-ref a:hover {{ text-decoration: underline; }}
  .item-title {{ font-weight: 500; }}
  .item-assignees {{ color: var(--text-muted); font-size: 0.78rem; }}
  .item-tag {{
    font-size: 0.6rem;
    font-weight: 600;
    padding: 0.1rem 0.35rem;
    border-radius: 4px;
    text-transform: uppercase;
  }}
  .tag-epic {{ background: var(--accent-epic-bg); color: var(--accent-epic); }}
  .tag-task {{ background: var(--tag-bg); color: var(--text-muted); }}
  .item-stale-info {{
    width: 100%;
    font-size: 0.78rem;
    color: var(--accent-stale);
    padding-left: 0.5rem;
  }}

  .empty {{ color: var(--text-muted); font-style: italic; font-size: 0.85rem; }}

  footer {{
    margin-top: 2rem;
    padding-top: 1rem;
    border-top: 1px solid var(--border);
    color: var(--text-muted);
    font-size: 0.75rem;
  }}
</style>
</head>
<body>
{body}
</body>
</html>"""


def esc(text: str) -> str:
    return html_module.escape(str(text)) if text else ""


def render_item_html(item: dict, stale_days: int = 0) -> str:
    repo = item["repo"] or "draft"
    ref = f'{repo}#{item["number"]}' if item["number"] else repo
    url = item.get("url")
    ref_html = f'<a href="{esc(url)}">{esc(ref)}</a>' if url else esc(ref)

    assignee_list = item["assignees"] if item["assignees"] else []
    assignees_display = (
        ", ".join(f"@{a}" for a in assignee_list)
        if assignee_list
        else "unassigned"
    )
    data_assignees = ",".join(assignee_list) if assignee_list else ""

    tag = ""
    if item.get("issue_type"):
        cls = "tag-epic" if item["issue_type"].lower() == "epic" else "tag-task"
        tag = f' <span class="item-tag {cls}">{esc(item["issue_type"])}</span>'

    parts = [
        f'<li class="item" data-repo="{esc(repo)}" data-assignees="{esc(data_assignees)}">',
        f'  <span class="item-ref">{ref_html}</span>',
        f'  <span class="item-title">{esc(item["title"])}</span>',
        f'  <span class="item-assignees">{esc(assignees_display)}</span>',
        tag,
    ]

    if stale_days:
        since = item["status_updated"].strftime("%Y-%m-%d")
        parts.append(
            f'  <div class="item-stale-info">{stale_days} days without status change (since {since})</div>'
        )

    parts.append("</li>")
    return "\n".join(parts)


def render_grouped_items_html(
    items: list,
    stale_mode: bool = False,
    items_lookup: dict = None,
) -> str:
    """Render a list of items grouped by parent epic.

    If items_lookup is provided, epic headers will show parent opportunity
    info when the epic itself has a parent (typically a roadmap opportunity).
    """
    now = datetime.now(timezone.utc)
    groups = group_by_epic(items)
    parts = []

    for epic_info, group_items in groups:
        count_badge = f' <span class="group-count">{len(group_items)}</span>'
        if epic_info:
            epic_ref = f'{epic_info["repo"]}#{epic_info["number"]}'
            epic_url = f'https://github.com/{ORG}/{epic_info["repo"]}/issues/{epic_info["number"]}'
            parts.append(f'<details class="epic-group" open>')
            parts.append(
                f'<summary class="epic-group-header">'
                f'<a href="{esc(epic_url)}">{esc(epic_ref)}</a> {esc(epic_info["title"])}'
                f'{count_badge}</summary>'
            )

            # Check if this epic has a parent opportunity
            if items_lookup:
                epic_key = (epic_info["repo"], epic_info["number"])
                epic_item = items_lookup.get(epic_key)
                if epic_item and epic_item.get("parent_title"):
                    opp_repo = epic_item["parent_repo"]
                    opp_num = epic_item["parent_number"]
                    opp_title = epic_item["parent_title"]
                    opp_ref = f"{opp_repo}#{opp_num}"
                    parts.append(
                        f'<div class="opportunity-badge">'
                        f'Opportunity: {esc(opp_ref)} {esc(opp_title)}'
                        f'</div>'
                    )
        else:
            parts.append(f'<details class="epic-group ungrouped" open>')
            parts.append(f'<summary class="epic-group-header">No parent epic{count_badge}</summary>')

        parts.append('<ul class="item-list">')
        for item in group_items:
            sd = (now - item["status_updated"]).days if stale_mode and item["status_updated"] else 0
            parts.append(render_item_html(item, stale_days=sd))
        parts.append("</ul>")
        parts.append("</details>")

    return "\n".join(parts)


def run_html_report(items: list, num_weeks: int, stale_days: int, output_path: str):
    now = datetime.now(timezone.utc)
    current_year, current_week, _ = now.isocalendar()
    body = []

    # Lookup for cross-referencing epics to their parent opportunities
    items_lookup = {
        (i["repo"], i["number"]): i
        for i in items
        if i["repo"] and i["number"]
    }

    # Header
    body.append("<h1>Board Analytics</h1>")
    body.append(
        f'<p class="subtitle">'
        f"home-assistant project #45 &middot; Generated {now.strftime('%Y-%m-%d %H:%M')} UTC"
        f"</p>"
    )

    # Summary bar
    status_counts: dict[str, int] = {}
    for item in items:
        s = item["status"] or "(no status)"
        status_counts[s] = status_counts.get(s, 0) + 1

    body.append('<div class="summary-bar">')
    for status in ["Todo", "In Progress", "Done"]:
        count = status_counts.get(status, 0)
        body.append(
            f'<div class="summary-stat">'
            f'<div class="count">{count}</div>'
            f'<div class="label">{status}</div>'
            f"</div>"
        )
    body.append(
        f'<div class="summary-stat">'
        f'<div class="count">{len(items)}</div>'
        f'<div class="label">Total</div>'
        f"</div>"
    )
    body.append("</div>")

    # Collect unique repos for the filter dropdown
    all_repos = sorted({i["repo"] for i in items if i["repo"]})

    # Filter bar
    body.append('<div class="filter-bar">')
    body.append('  <div class="filter-group">')
    body.append('    <label for="filter-repo">Repo</label>')
    body.append('    <select id="filter-repo"><option value="">All repos</option>')
    for repo in all_repos:
        body.append(f'      <option value="{esc(repo)}">{esc(repo)}</option>')
    body.append('    </select>')
    body.append('  </div>')
    body.append('  <div class="filter-group">')
    body.append('    <label for="filter-assignee">Assignees</label>')
    body.append('    <input type="text" id="filter-assignee" placeholder="e.g. fdmarcin, balloob">')
    body.append('  </div>')
    body.append('  <button id="filter-reset" type="button">Reset</button>')
    body.append('</div>')

    # Stale items at the top (epics excluded)
    stale_cutoff = now - timedelta(days=stale_days)
    stale = sorted(
        [
            i for i in items
            if i["status"] == "In Progress"
            and i["status_updated"]
            and i["status_updated"] < stale_cutoff
            and not is_epic(i)
        ],
        key=lambda x: x["status_updated"],
    )

    body.append(f'<details class="stale-section" {"open" if stale else ""}>')
    body.append(
        f"<summary>Stale items (In Progress &gt; {stale_days} days, excluding Epics)"
        f' <span class="group-count">{len(stale)}</span></summary>'
    )
    body.append('<div class="inner">')
    if stale:
        body.append(render_grouped_items_html(stale, stale_mode=True, items_lookup=items_lookup))
    else:
        body.append('<p class="empty">No stale items</p>')
    body.append("</div></details>")

    # Weekly sections, newest first
    for week_offset in range(0, num_weeks):
        target_dt = now - timedelta(weeks=week_offset)
        iso_year, iso_week, _ = target_dt.isocalendar()
        wk_start, wk_end = iso_week_bounds(iso_year, iso_week)
        is_current = iso_year == current_year and iso_week == current_week

        started = sort_items([
            i for i in items
            if i["status"] == "In Progress"
            and i["status_updated"]
            and wk_start <= i["status_updated"] <= wk_end
        ])
        completed = sort_items([
            i for i in items
            if i["status"] == "Done"
            and i["status_updated"]
            and wk_start <= i["status_updated"] <= wk_end
        ])

        badge = ' <span class="current-badge">Current</span>' if is_current else ""
        date_range = f"{wk_start.strftime('%d %b')} to {wk_end.strftime('%d %b %Y')}"

        # Open current and previous week by default, collapse older ones
        open_attr = " open" if week_offset < 2 else ""

        body.append(f'<details class="week-section"{open_attr}>')
        body.append(
            f"<summary>"
            f"Week {iso_week} ({date_range}){badge}"
            f'<span class="week-counts">'
            f'<span class="wc-started">{len(started)} started</span>'
            f'<span class="wc-completed">{len(completed)} completed</span>'
            f"</span>"
            f"</summary>"
        )
        body.append('<div class="week-body">')

        # Started
        body.append('<div class="status-group">')
        body.append(
            f'<div class="status-group-header started">'
            f'Started <span class="group-count">{len(started)}</span>'
            f"</div>"
        )
        if started:
            body.append(render_grouped_items_html(started, items_lookup=items_lookup))
        else:
            body.append('<p class="empty">No items started</p>')
        body.append("</div>")

        # Completed
        body.append('<div class="status-group">')
        body.append(
            f'<div class="status-group-header completed">'
            f'Completed <span class="group-count">{len(completed)}</span>'
            f"</div>"
        )
        if completed:
            body.append(render_grouped_items_html(completed, items_lookup=items_lookup))
        else:
            body.append('<p class="empty">No items completed</p>')
        body.append("</div>")

        body.append("</div></details>")

    # Footer
    body.append(
        "<footer>"
        "Data from GitHub Projects V2 GraphQL API. "
        "Status timestamps reflect the most recent change to each item's Status field."
        "</footer>"
    )

    # Filtering JS
    body.append("""
<script>
(function() {
  var repoSelect = document.getElementById('filter-repo');
  var assigneeInput = document.getElementById('filter-assignee');
  var resetBtn = document.getElementById('filter-reset');
  var debounceTimer = null;

  function parseAssignees(raw) {
    // Accept comma or space separated, with or without @ prefix
    return raw.split(/[,\\s]+/)
      .map(function(s) { return s.replace(/^@/, '').trim().toLowerCase(); })
      .filter(function(s) { return s.length > 0; });
  }

  function applyFilters() {
    var repo = repoSelect.value;
    var filterAssignees = parseAssignees(assigneeInput.value);

    // Highlight active filters
    repoSelect.classList.toggle('filter-active', repo !== '');
    assigneeInput.classList.toggle('filter-active', filterAssignees.length > 0);

    // Show/hide individual items
    document.querySelectorAll('.item').forEach(function(el) {
      var itemRepo = el.dataset.repo || '';
      var itemAssignees = (el.dataset.assignees || '').toLowerCase();
      var assigneeList = itemAssignees ? itemAssignees.split(',') : [];

      var repoMatch = !repo || itemRepo === repo;
      var assigneeMatch = filterAssignees.length === 0 || filterAssignees.some(function(fa) {
        return assigneeList.some(function(ia) { return ia.indexOf(fa) !== -1; });
      });

      if (repoMatch && assigneeMatch) {
        el.classList.remove('hidden');
      } else {
        el.classList.add('hidden');
      }
    });

    // Update epic groups: hide if all items hidden, update count
    document.querySelectorAll('.epic-group').forEach(function(group) {
      var visible = group.querySelectorAll('.item:not(.hidden)');
      var countBadge = group.querySelector('.epic-group-header .group-count');

      if (visible.length === 0) {
        group.classList.add('hidden');
      } else {
        group.classList.remove('hidden');
        if (countBadge) countBadge.textContent = visible.length;
      }
    });

    // Update status group counts
    document.querySelectorAll('.status-group').forEach(function(sg) {
      var visible = sg.querySelectorAll('.item:not(.hidden)');
      var countBadge = sg.querySelector('.status-group-header .group-count');
      if (countBadge) countBadge.textContent = visible.length;
    });

    // Update week header counts
    document.querySelectorAll('.week-section').forEach(function(week) {
      var weekBody = week.querySelector('.week-body');
      if (!weekBody) return;
      var groups = weekBody.querySelectorAll('.status-group');

      var startedGroup = groups[0];
      var completedGroup = groups[1];

      var startedCount = startedGroup
        ? startedGroup.querySelectorAll('.item:not(.hidden)').length : 0;
      var completedCount = completedGroup
        ? completedGroup.querySelectorAll('.item:not(.hidden)').length : 0;

      var wcStarted = week.querySelector('.wc-started');
      var wcCompleted = week.querySelector('.wc-completed');
      if (wcStarted) wcStarted.textContent = startedCount + ' started';
      if (wcCompleted) wcCompleted.textContent = completedCount + ' completed';
    });

    // Update stale section count
    var staleSection = document.querySelector('.stale-section');
    if (staleSection) {
      var visible = staleSection.querySelectorAll('.item:not(.hidden)');
      var countBadge = staleSection.querySelector('summary .group-count');
      if (countBadge) countBadge.textContent = visible.length;
    }
  }

  repoSelect.addEventListener('change', applyFilters);

  // Debounce text input so it filters as you type without thrashing
  assigneeInput.addEventListener('input', function() {
    clearTimeout(debounceTimer);
    debounceTimer = setTimeout(applyFilters, 200);
  });

  resetBtn.addEventListener('click', function() {
    repoSelect.value = '';
    assigneeInput.value = '';
    applyFilters();
  });
})();
</script>""")

    html_content = HTML_TEMPLATE.format(body="\n".join(body))

    with open(output_path, "w", encoding="utf-8") as f:
        f.write(html_content)

    print(f"Report written to {output_path}")


# ---------------------------------------------------------------------------
# SQLite snapshots (for Grafana)
# ---------------------------------------------------------------------------

SNAPSHOT_SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    snapshot_ts  TEXT NOT NULL,
    repo         TEXT,
    issue_number INTEGER,
    title        TEXT,
    status       TEXT,
    status_updated_ts TEXT,
    issue_type   TEXT,
    assignees    TEXT,
    parent_repo  TEXT,
    parent_number INTEGER,
    parent_title TEXT,
    url          TEXT,
    is_draft     INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_snapshot_ts ON snapshots(snapshot_ts);
CREATE INDEX IF NOT EXISTS idx_status ON snapshots(status);
"""


def run_snapshot(items: list, db_path: str):
    """Write current board state as a snapshot to the SQLite database."""
    snapshot_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(SNAPSHOT_SCHEMA)

        rows = []
        for item in items:
            rows.append((
                snapshot_ts,
                item["repo"],
                item["number"],
                item["title"],
                item["status"],
                item["status_updated"].strftime("%Y-%m-%dT%H:%M:%S") if item["status_updated"] else None,
                item["issue_type"],
                ",".join(item["assignees"]) if item["assignees"] else None,
                item["parent_repo"],
                item["parent_number"],
                item["parent_title"],
                item["url"],
                1 if item["is_draft"] else 0,
            ))

        conn.executemany(
            "INSERT INTO snapshots VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
        conn.commit()
        print(f"Snapshot written: {len(rows)} items at {snapshot_ts}")
        print(f"Database: {db_path}")
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Token loading
# ---------------------------------------------------------------------------

def load_token() -> str | None:
    token_file = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "github_token.txt"
    )
    if os.path.isfile(token_file):
        with open(token_file, "r") as f:
            token = f.read().strip()
            if token:
                return token

    return os.environ.get("GITHUB_TOKEN")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Board analytics for Home Assistant project #45"
    )
    parser.add_argument(
        "--weeks",
        type=int,
        default=4,
        help="Number of calendar weeks to display (default: 4)",
    )
    parser.add_argument(
        "--stale-days",
        type=int,
        default=14,
        help="Days without status change before an In Progress item is flagged stale (default: 14)",
    )
    parser.add_argument(
        "--html",
        nargs="?",
        const="board_report.html",
        default=None,
        metavar="FILE",
        help="Write an HTML report (default: board_report.html)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output all parsed items as JSON",
    )
    parser.add_argument(
        "--snapshot",
        nargs="?",
        const="/var/lib/grafana/board_analytics.db",
        default=None,
        metavar="DB_PATH",
        help="Write a snapshot to a SQLite database (default: /var/lib/grafana/board_analytics.db)",
    )
    args = parser.parse_args()

    token = load_token()
    if not token:
        print(
            "Error: No GitHub token found.\n"
            "Either create github_token.txt in the same folder as this script,\n"
            "or set the GITHUB_TOKEN environment variable.\n\n"
            "The token needs read:project and public_repo scopes.",
            file=sys.stderr,
        )
        sys.exit(1)

    print(f"Fetching items from {ORG}/projects/{PROJECT_NUMBER} ...\n")
    raw_nodes = fetch_all_items(token)
    items = [p for node in raw_nodes if (p := parse_item(node)) is not None]
    print(f"Retrieved {len(items)} items ({len(raw_nodes)} raw nodes)\n")

    if args.json:
        for item in items:
            if item["status_updated"]:
                item["status_updated"] = item["status_updated"].isoformat()
        json.dump(items, sys.stdout, indent=2)
        print()
    elif args.snapshot is not None:
        run_snapshot(items, db_path=args.snapshot)
    elif args.html is not None:
        run_html_report(
            items,
            num_weeks=args.weeks,
            stale_days=args.stale_days,
            output_path=args.html,
        )
    else:
        run_text_report(items, num_weeks=args.weeks, stale_days=args.stale_days)


if __name__ == "__main__":
    main()
