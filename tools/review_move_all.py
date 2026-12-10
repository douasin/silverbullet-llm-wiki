"""Review: move everything on the weekly staging pages into place, oldest
staging page first, through the bridge's internal endpoint: kb pages go into
their category index, glossary entries into their category's table, tag
changes onto their category's line (after the pages, so a change also covers
the tags those pages brought). Stops at the first refusal.

usage: review_move_all.py [<proposed category>=<final category> ...]
The bridge URL (…/<MCP_PATH_SECRET>/mcp) comes from SILVERBULLET_MCP_URL.
"""
import asyncio
import os
import re
import sys

import httpx
from fastmcp import Client

sys.stdout.reconfigure(encoding="utf-8")
MCP_URL = os.environ["SILVERBULLET_MCP_URL"]
BASE = MCP_URL.rsplit("/mcp", 1)[0]
PAGE_ROW_RE = re.compile(r"^- \[\[kb/(?!glossary/)([^\]]+)\]\] #\S+ → (\S+)", re.M)
PAGE_RETIREMENT_RE = re.compile(r"^  ⇒ deprecate \[\[kb/([^\]]+)\]\]", re.M)
GLOSSARY_ROW_RE = re.compile(r"^- \[\[kb/glossary/[^\]]+\]\] #glossary → (\S+) 〔(.+?)〕 — ")
GLOSSARY_RETIREMENT_RE = re.compile(r"^  ⇒ deprecate 〔(.+?)〕 @ (\S+) — ")
TAGS_ROW_RE = re.compile(r"^- \[\[kb/index/([^\]]+)\]\] #tags — ")


def post_or_stop(operation, **arguments):
    r = httpx.post(f"{BASE}/internal/{operation}", json=arguments, timeout=120)
    print(f"--- {operation} {arguments}  [{r.status_code}]\n{r.text}")
    if r.status_code != 200:
        sys.exit("停在這裡，後面的沒搬")


async def main():
    async with Client(MCP_URL, timeout=120) as c:
        async def call(tool, **a):
            r = await c.call_tool(tool, a)
            return "\n".join(b.text for b in r.content if hasattr(b, "text"))

        listing = await call("list_pages", prefix="kb/index/week/")
        weeks = sorted(line.split()[-1][:-3] for line in listing.split("\n") if line.strip().endswith(".md"))
        retarget = dict(arg.split("=", 1) for arg in sys.argv[1:])
        names = []
        proposed_by_name = {}
        glossary_moves = []
        tag_moves = []
        for week in weeks:
            text = await call("read_page", path=week)
            for name, proposed in PAGE_ROW_RE.findall(text):
                proposed_by_name.setdefault(name, []).append(proposed)
                if name not in names:
                    names.append(name)
            names += [n for n in PAGE_RETIREMENT_RE.findall(text) if n not in names]
            for line in text.split("\n"):
                row = GLOSSARY_ROW_RE.match(line)
                if row:
                    glossary_moves.append({"index": row.group(1), "term": row.group(2),
                                           "final_index": retarget.get(row.group(1), "")})
                retirement = GLOSSARY_RETIREMENT_RE.match(line)
                if retirement:
                    glossary_moves.append({"index": retirement.group(2), "term": retirement.group(1)})
                tags_row = TAGS_ROW_RE.match(line)
                if tags_row:
                    tag_moves.append(tags_row.group(1))
        print(f"{len(names)} 頁、{len(glossary_moves)} 筆 glossary、{len(tag_moves)} 筆 tag 改動待搬")
        for name in names:
            final = {p: retarget[p] for p in proposed_by_name.get(name, []) if p in retarget}
            post_or_stop("kb_move_pending_to_index", name=name, final_index_by_proposed=final)
        for move in glossary_moves:
            post_or_stop("kb_move_pending_glossary", **move)
        for index in tag_moves:
            post_or_stop("kb_move_pending_tags", index=index)
        print("\n=== kb_index ===\n" + (await call("kb_index")).split("=== 現有分類")[1])
        print("=== week pages left ===\n" + await call("list_pages", prefix="kb/index/week/"))

asyncio.run(main())
