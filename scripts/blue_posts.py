"""Blizzard's own posts in the WoW: Forever forum boards since a date: hotfix updates, tuning
announcements, news. For finding the patch notes that move prices, to add to events.csv by hand.

It reads the forum's public JSON (robots.txt allows it; the RSS feeds it disallows are not used),
one request a second: the Forever boards' topics bumped since the date, then, in the ones a
Blizzard account posted in, their posts newest first until they reach the date. Paging through
the topics players bumped is most of the time: about 3 minutes for two days, longer for a week. Blizzard's accounts are told apart by their forum group
(Community Manager, Blizzard News and the like); MVPs and Community Council members are not
Blizzard and are left out. Each post is printed with its link and its lines, the lines that name
items, professions or the economy marked with '>', ready to read for an events.csv line:

  day,kind,title,url,items
  2026-12-08,patch,"Hotfixes: ...",https://us.forums.blizzard.com/en/wow/t/2403040/21,Craftsman's Writ*

  python scripts/blue_posts.py                  # the last 7 days
  python scripts/blue_posts.py --since 2026-12-01
"""

import argparse
import datetime as dt
import html
import json
import re
import sys
import time
import urllib.request

BASE = "https://us.forums.blizzard.com/en/wow"
# The Forever boards' parent: its topic list holds every sub-board's topics too.
FOREVER = "/c/wow-forever/346"
# Forum groups of Blizzard's accounts. MVPs (cs-mvp) and the Community Council are players.
BLIZZARD_GROUPS = {"community-manager", "api_users", "blizzard", "blizzard-employees", "developers", "game-designers"}
# Lines worth a look for prices.
MARKET = re.compile(r"writ|crate|reputation|vendor|sell|profession|craft|recipe|pattern|schematic|formula|plans|"
                    r"drop|loot|bind|auction|gold|potion|flask|elixir|food|bandage|herb|ore|leather|cloth|enchant|"
                    r"reagent|price|economy|quest", re.I)
MST = dt.timezone(dt.timedelta(hours=-7))


def get(path):
    time.sleep(1.0)
    req = urllib.request.Request(BASE + path, headers={"User-Agent": "forever-market", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def when(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def is_blizzard(u):
    return (u.get("primary_group_name") or "") in BLIZZARD_GROUPS or bool(u.get("admin"))


def lines(cooked):
    c = re.sub(r"<li>", "\n- ", cooked)
    c = re.sub(r"</(p|h\d|li|ul|ol|blockquote)>", "\n", c)
    out = [re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", line))).strip() for line in c.split("\n")]
    return [line for line in out if line]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", help="YYYY-MM-DD; default 7 days ago")
    ap.add_argument("--all-lines", action="store_true", help="print every line, not only the marked ones")
    args = ap.parse_args()
    since = (dt.datetime.fromisoformat(args.since).replace(tzinfo=dt.timezone.utc) if args.since
             else dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=7))

    blizzard, topics = set(), {}
    for page in range(200):
        d = get(f"{FOREVER}/l/latest.json?page={page}")
        blizzard |= {u["id"] for u in d.get("users", []) if is_blizzard(u)}
        ts = d["topic_list"]["topics"]
        for t in ts:
            if when(t["bumped_at"]) >= since:
                topics[t["id"]] = (t["title"], [p["user_id"] for p in t["posters"]])
        unpinned = [t for t in ts if not t.get("pinned")]
        if not ts or (unpinned and all(when(t["bumped_at"]) < since for t in unpinned)) or not d["topic_list"].get("more_topics_url"):
            break
    print(f"{page + 1} pages of topics, {len(topics)} bumped since {since:%Y-%m-%d}", file=sys.stderr, flush=True)

    found = []
    for tid, (title, posters) in topics.items():
        if not blizzard & set(posters):
            continue
        # Newest posts first, 20 at a time, until a batch starts before the date.
        stream = get(f"/t/{tid}.json?print=false")["post_stream"]["stream"]
        posts = []
        for end in range(len(stream), 0, -20):
            batch = get(f"/t/{tid}/posts.json?" + "&".join(f"post_ids[]={x}" for x in stream[max(0, end - 20):end]))["post_stream"]["posts"]
            posts += batch
            if not batch or min(when(p["created_at"]) for p in batch) < since:
                break
        print(f"read {title[:70]}", file=sys.stderr, flush=True)
        for p in posts:
            if p["user_id"] in blizzard and when(p["created_at"]) >= since:
                found.append((when(p["created_at"]), p["username"], title, f"{BASE.replace('/en/wow', '')}/en/wow/t/{tid}/{p['post_number']}", lines(p["cooked"])))

    for at, who, title, url, ls in sorted(found):
        print(f"\n{at.astimezone(MST):%Y-%m-%d %H:%M} MST  {who}: {title}\n{url}")
        for line in ls:
            hit = MARKET.search(line)
            if hit or args.all_lines:
                print(f"  {'>' if hit else ' '} {line[:300]}")
    print(f"\n{len(found)} Blizzard posts since {since:%Y-%m-%d} in {len(topics)} topics read")


if __name__ == "__main__":
    main()
