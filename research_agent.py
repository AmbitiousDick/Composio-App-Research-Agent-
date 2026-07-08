"""
Composio App-Research Agent
============================
Given a list of {name, hint} apps, this script drives Claude (with the
web_search tool switched on) through a two-pass research loop:

  PASS 1 - RESEARCH
    For each app, ask Claude to find: category, one-line description,
    auth method(s), self-serve vs gated, API surface, MCP status,
    a buildability verdict + blocker, and an evidence URL.
    Claude uses real web_search / web_fetch calls, not memory alone,
    for anything niche, fast-moving, or unfamiliar (MCP availability,
    pricing-tier gating, recently-changed auth flows).

  PASS 2 - VERIFY (spot-check)
    A random sample (default 15%) of the pass-1 rows is re-researched
    independently, blind to the pass-1 answer, and diffed against it.
    Disagreements are logged as `corrections` and the row is flagged
    `verified` if the two passes agree, `revised` if pass 2 changed
    something material.

Requires: ANTHROPIC_API_KEY in the environment, and (for real runs)
the Claude API's built-in web_search tool enabled on your key.

This is the same loop that was run interactively (via Claude's chat
web-search tool rather than this standalone script) to produce
data/apps.json for the case study — see README.md for what was
automated vs. what needed a human in the loop.
"""

import os
import json
import time
import random
import argparse
from dataclasses import dataclass, asdict

import anthropic

MODEL = "claude-sonnet-4-6"

SCHEMA_INSTRUCTIONS = """You are researching software vendor APIs for an AI agent-toolkit
company (Composio). For the app named "{name}" (hint: {hint}), use web_search /
web_fetch to find CURRENT, real information — do not guess from memory if you are not
confident, especially about auth flows, pricing-gated API access, or MCP server
availability, since these change often. Then answer ONLY with a JSON object,
no prose, no markdown fences, matching this exact schema:

{{
  "category": "<one of: CRM & Sales, Support & Helpdesk, Communications,
      Marketing/Ads/Social, Ecommerce, Data/SEO/Scraping, Dev/Infra/Data,
      Productivity/PM, Finance/Fintech, AI/Research/Media>",
  "blurb": "<one line: what it does>",
  "auth": "<auth method(s), e.g. 'OAuth2', 'API key', 'Basic', 'OAuth2 + API key'>",
  "gate": "<one of: 'Self-serve (<how>)', 'Partial (<how>)', 'Gated (<why>)',
      'Partner-gated (<why>)' — always include the reason in parens>",
  "api": "<what the API surface looks like: REST/GraphQL/gRPC, rough breadth>",
  "mcp": "<'Native (<name>)' | 'Third-party (<name>)' | 'Announced' | 'None found'>",
  "build": "<one of: Ready, Partial, Blocked>",
  "blocker": "<the main blocker if build != Ready, else '-'>",
  "evidence": "<the docs URL you actually found this on>"
}}"""


@dataclass
class Row:
    name: str
    category: str = ""
    blurb: str = ""
    auth: str = ""
    gate: str = ""
    api: str = ""
    mcp: str = ""
    build: str = ""
    blocker: str = ""
    evidence: str = ""


def research_one(client: anthropic.Anthropic, name: str, hint: str) -> dict:
    """Pass-1 research call: Claude + web_search -> structured JSON row."""
    resp = client.messages.create(
        model=MODEL,
        max_tokens=1024,
        tools=[{"type": "web_search_20250305", "name": "web_search"}],
        messages=[{
            "role": "user",
            "content": SCHEMA_INSTRUCTIONS.format(name=name, hint=hint),
        }],
    )
    # Concatenate all text blocks (search results interleave tool_use blocks)
    text = "".join(b.text for b in resp.content if b.type == "text")
    text = text.strip().strip("`").replace("json\n", "", 1)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # Human-in-the-loop trigger: the agent couldn't produce clean JSON,
        # usually because the app defeated it (no docs found, paywalled, etc).
        return {"category": "UNPARSEABLE", "evidence": text[:300]}


def verify_sample(client: anthropic.Anthropic, rows: list[dict], apps: list[dict],
                   sample_rate: float = 0.15, seed: int = 7) -> list[dict]:
    """Pass-2: independently re-research a random sample and diff against pass 1."""
    random.seed(seed)
    idx_by_name = {a["name"]: a for a in apps}
    sample = random.sample(rows, max(1, int(len(rows) * sample_rate)))
    report = []
    for row in sample:
        app = idx_by_name[row["name"]]
        redo = research_one(client, app["name"], app["hint"])
        diffs = {
            k: (row.get(k), redo.get(k))
            for k in ("gate", "auth", "mcp", "build")
            if row.get(k) != redo.get(k)
        }
        report.append({
            "name": row["name"],
            "status": "verified" if not diffs else "revised",
            "diffs": diffs,
        })
        time.sleep(0.5)  # be polite to the search backend
    return report


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apps", default="apps_input.json",
                     help="JSON list of {name, hint} objects (the 100-app list)")
    ap.add_argument("--out", default="apps_researched.json")
    ap.add_argument("--verify-report", default="verification_report.json")
    ap.add_argument("--sample-rate", type=float, default=0.15)
    args = ap.parse_args()

    client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    apps = json.load(open(args.apps))

    rows = []
    unparsed = []
    for app in apps:
        print(f"Researching {app['name']}...")
        r = research_one(client, app["name"], app["hint"])
        r["name"] = app["name"]
        if r.get("category") == "UNPARSEABLE":
            unparsed.append(app["name"])
        rows.append(r)
        time.sleep(0.5)

    json.dump(rows, open(args.out, "w"), indent=2)
    print(f"\nWrote {len(rows)} rows -> {args.out}")
    if unparsed:
        print(f"HUMAN NEEDED: {len(unparsed)} apps defeated the agent on pass 1: {unparsed}")

    print(f"\nRunning verification pass on {args.sample_rate:.0%} sample...")
    report = verify_sample(client, rows, apps, sample_rate=args.sample_rate)
    json.dump(report, open(args.verify_report, "w"), indent=2)
    agree = sum(1 for r in report if r["status"] == "verified")
    print(f"Verification: {agree}/{len(report)} agreed on re-research "
          f"({agree/len(report):.0%} first-pass accuracy on sample)")
    print(f"Full diff report -> {args.verify_report}")


if __name__ == "__main__":
    main()
