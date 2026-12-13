#!/usr/bin/env python3
"""Roblox group sales -> Discord notifier.

Runs on a schedule (GitHub Actions). Each run fetches the latest sales of
every configured group, posts any new ones to a Discord webhook, and saves
what it has seen in state.json so nothing is sent twice.

Env vars (set as GitHub repository secrets):
  ROBLOX_COOKIE    .ROBLOSECURITY of a bot/alt account that can view sales
                   in every group listed
  GROUPS           one line per group: <group id> <webhook url> [ping]
                   e.g.
                     602962540 https://discord.com/api/webhooks/aaa ping
                     12345678  https://discord.com/api/webhooks/bbb
                   "ping" = tag DISCORD_USER_ID on that group's sales.
                   A line without a webhook uses DISCORD_WEBHOOK.
  GROUP_ID         (old way, used only when GROUPS is empty) comma separated
                   ids that all post to DISCORD_WEBHOOK and all ping
  DISCORD_WEBHOOK  default Discord webhook URL
  DISCORD_USER_ID  (optional) your Discord user id, to be pinged on sales
  BACKFILL         (optional) resend the last N sales of each group (max 1000)
  BACKFILL_GROUP   (optional) only backfill this group id (empty = all groups)
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

STATE_FILE = "state.json"
MAX_PAGES = 3          # up to 300 sales per group per run
KEEP_SEEN = 1000       # how many sale ids to remember per group
EMBED_COLOR = 0xFF8FC7

COOKIE = os.environ.get("ROBLOX_COOKIE", "").strip()
if COOKIE.startswith(".ROBLOSECURITY="):
    COOKIE = COOKIE[len(".ROBLOSECURITY="):]
WEBHOOK = os.environ.get("DISCORD_WEBHOOK", "").strip()
USER_ID = "".join(ch for ch in os.environ.get("DISCORD_USER_ID", "") if ch.isdigit())


def parse_groups():
    """[{id, webhook, ping}] from GROUPS, falling back to GROUP_ID."""
    groups, ids = [], set()
    for line in os.environ.get("GROUPS", "").splitlines():
        tokens = re.split(r"[\s,]+", line.strip())
        gid = next((t for t in tokens if t.isdigit()), None)
        if not gid or gid in ids:
            continue
        hook = next((t for t in tokens if t.startswith("http")), WEBHOOK)
        ping = any(t.lower() == "ping" for t in tokens)
        ids.add(gid)
        groups.append({"id": gid, "webhook": hook, "ping": ping})
    if not groups:
        for gid in dict.fromkeys(re.findall(r"\d+", os.environ.get("GROUP_ID", ""))):
            groups.append({"id": gid, "webhook": WEBHOOK, "ping": True})
    return groups


GROUPS = parse_groups()
GROUP_IDS = [g["id"] for g in GROUPS]
try:
    BACKFILL = max(0, min(1000, int(os.environ.get("BACKFILL") or 0)))
except ValueError:
    BACKFILL = 0
BACKFILL_GROUP = "".join(ch for ch in os.environ.get("BACKFILL_GROUP", "") if ch.isdigit())


def http(url, method="GET", body=None, headers=None):
    h = {"User-Agent": "group-sales-notifier/1.0", "Accept": "application/json"}
    if headers:
        h.update(headers)
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    attempts = 5 if method == "GET" else 1
    for attempt in range(attempts):
        req = urllib.request.Request(url, data=data, headers=h, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            # Roblox rate limit: wait and retry instead of failing the run
            if e.code == 429 and attempt < attempts - 1:
                try:
                    wait = float(e.headers.get("Retry-After") or 0)
                except (TypeError, ValueError):
                    wait = 0
                wait = min(max(wait, 5 * 2 ** attempt), 60)  # 5, 10, 20, 40s
                print(f"rate limited by {urllib.parse.urlparse(url).netloc}, waiting {wait:.0f}s")
                time.sleep(wait)
                continue
            raise


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        state = {}
    state.setdefault("groups", {})
    # migrate the old single-group format into the first group
    if "seen" in state or "initialized" in state:
        if GROUP_IDS:
            g = state["groups"].setdefault(GROUP_IDS[0], {})
            g.setdefault("seen", state.get("seen", []))
            g.setdefault("initialized", state.get("initialized", False))
        for k in ("seen", "initialized", "auth_alerted"):
            state.pop(k, None)
    return state


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=0)


def sale_key(s):
    return str(s.get("idHash") or s.get("id"))


def group_name(gid):
    try:
        return (http(f"https://groups.roblox.com/v1/groups/{gid}") or {}).get("name") or f"Group {gid}"
    except Exception:
        return f"Group {gid}"


def fetch_sales(gid, seen, max_pages=MAX_PAGES):
    sales, cursor = [], ""
    for page_no in range(max_pages):
        if page_no:
            time.sleep(2)  # don't hammer Roblox when paging through many sales
        url =(f"https://economy.roblox.com/v2/groups/{gid}/transactions"
               f"?transactionType=Sale&limit=100&sortOrder=Desc")
        if cursor:
            url += "&cursor=" + urllib.parse.quote(cursor)
        res = http(url, headers={"Cookie": f".ROBLOSECURITY={COOKIE}"}) or {}
        page = res.get("data") or []
        sales.extend(page)
        cursor = res.get("nextPageCursor")
        # stop once this page reaches sales we already know
        if not cursor or any(sale_key(s) in seen for s in page):
            break
    return sales


def thumbnails(sales):
    """Return {(type, id): imageUrl} for the items in these sales."""
    out = {}
    groups = {"Asset": set(), "Bundle": set()}
    for s in sales:
        d = s.get("details") or {}
        t = d.get("type") if d.get("type") in groups else "Asset"
        if d.get("id"):
            groups[t].add(str(d["id"]))
    endpoints = {
        "Asset": "https://thumbnails.roblox.com/v1/assets?assetIds={}&size=150x150&format=Png",
        "Bundle": "https://thumbnails.roblox.com/v1/bundles/thumbnails?bundleIds={}&size=150x150&format=Png",
    }
    for t, ids in groups.items():
        ids = list(ids)
        for i in range(0, len(ids), 50):
            try:
                res = http(endpoints[t].format(",".join(ids[i:i + 50]))) or {}
                for item in res.get("data") or []:
                    if item.get("imageUrl"):
                        out[(t, str(item.get("targetId")))] = item["imageUrl"]
            except Exception as e:  # thumbnails are optional
                print(f"thumbnail fetch failed: {e}")
    return out


def build_embed(s, thumbs, gname=None, gid=None):
    d = s.get("details") or {}
    agent = s.get("agent") or {}
    cur = s.get("currency") or {}
    t = d.get("type") if d.get("type") in ("Asset", "Bundle") else "Asset"
    item_id = str(d.get("id") or "")
    name = d.get("name") or "Unknown item"
    link = (f"https://www.roblox.com/bundles/{item_id}" if t == "Bundle"
            else f"https://www.roblox.com/catalog/{item_id}") if item_id else None
    buyer = agent.get("name") or "Unknown"
    buyer_val = (f"[{buyer}](https://www.roblox.com/users/{agent['id']}/profile)"
                 if agent.get("id") else buyer)
    embed = {
        "title": f"💸 {name}",
        "color": EMBED_COLOR,
        "fields": [
            {"name": "Buyer", "value": buyer_val, "inline": True},
            {"name": "Earned", "value": f"R$ {cur.get('amount', '?')}", "inline": True},
        ],
        "footer": {"text": "Pending" if s.get("isPending") else "Sale"},
    }
    if gname:
        embed["author"] = {"name": gname}
        if gid:
            embed["author"]["url"] = f"https://www.roblox.com/communities/{gid}"
    if link:
        # Discord merges embeds that share a URL into one, so two sales of the
        # same item would show as a single card. A per-sale query keeps them apart.
        embed["url"] = f"{link}?sale={urllib.parse.quote(sale_key(s), safe='')}"
    if s.get("created"):
        embed["timestamp"] = s["created"]
    img = thumbs.get((t, item_id))
    if img:
        embed["thumbnail"] = {"url": img}
    return embed


def post_discord(webhook, payload):
    payload.setdefault("allowed_mentions", {"parse": []})
    for attempt in range(5):
        try:
            http(webhook, method="POST", body=payload)
            return
        except urllib.error.HTTPError as e:
            if e.code == 429:
                try:
                    wait = float(json.loads(e.read()).get("retry_after", 2))
                except Exception:
                    wait = 2
                time.sleep(wait + 0.5)
                continue
            raise
    raise RuntimeError("Discord kept rate-limiting")


def post_sales(g, sales, gname, header=None):
    gid = g["id"]
    ping = USER_ID if g["ping"] else ""
    thumbs = thumbnails(sales)
    embeds = [build_embed(s, thumbs, gname, gid) for s in sales]
    for i in range(0, len(embeds), 10):  # Discord max 10 embeds/message
        payload = {"embeds": embeds[i:i + 10]}
        if i == 0:  # one ping per group per run, not per message
            text = " ".join(x for x in (f"<@{ping}>" if ping else "", header or "") if x)
            if text:
                payload["content"] = text
            payload["allowed_mentions"] = {"users": [ping] if ping else []}
        post_discord(g["webhook"], payload)
        time.sleep(1)


def process_group(g, gstate):
    """Returns True if the group was read successfully."""
    gid = g["id"]
    backfill = BACKFILL if (not BACKFILL_GROUP or BACKFILL_GROUP == gid) else 0
    gname = group_name(gid)
    seen_list = gstate.get("seen", [])
    seen = set(seen_list)

    try:
        if backfill:
            sales = fetch_sales(gid, set(), max_pages=(backfill + 99) // 100)
        else:
            sales = fetch_sales(gid, seen)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            # cookie expired or no permission: tell Discord once, not every run
            if not gstate.get("auth_alerted"):
                post_discord(g["webhook"], {"content": f"⚠️ Sales bot can't read sales of **{gname}** "
                              f"(HTTP {e.code}). The Roblox cookie probably expired, or "
                              "the bot account doesn't have permission to view this "
                              "group's sales. Fix it and update the ROBLOX_COOKIE "
                              "secret on GitHub if needed."})
                gstate["auth_alerted"] = True
            print(f"[{gid}] Roblox auth error {e.code}")
            return False
        raise

    gstate["auth_alerted"] = False

    # dedupe (the API can repeat/reorder items); list stays newest first
    uniq, keys = [], set()
    for s in sales:
        k = sale_key(s)
        if k not in keys:
            keys.add(k)
            uniq.append(s)

    header = None
    if backfill:
        to_post = uniq[:backfill]
        header = f"📜 Last {len(to_post)} sale(s) of **{gname}**:"
    elif not gstate.get("initialized"):
        # first run for this group: remember existing sales without spamming
        to_post = []
        post_discord(g["webhook"], {"content": f"✅ Sales bot connected to **{gname}** ({gid}). "
                      "New sales will show up here."})
        print(f"[{gid}] Initialized with {len(uniq)} existing sales")
    else:
        to_post = [s for s in uniq if sale_key(s) not in seen]

    to_post.sort(key=lambda s: s.get("created") or "")  # oldest first
    if to_post:
        post_sales(g, to_post, gname, header)
    elif backfill:
        post_discord(g["webhook"], {"content": f"📜 No sales found for **{gname}** ({gid})."})

    gstate["initialized"] = True
    merged, mkeys = [], set()
    for k in [sale_key(s) for s in uniq] + seen_list:
        if k not in mkeys:
            mkeys.add(k)
            merged.append(k)
    gstate["seen"] = merged[:KEEP_SEEN]
    print(f"[{gid}] Posted {len(to_post)} sale(s)")
    return True


def main():
    missing = [n for n, v in (("ROBLOX_COOKIE", COOKIE), ("GROUPS or GROUP_ID", GROUPS)) if not v]
    missing += [f"webhook for group {g['id']}" for g in GROUPS if not g["webhook"]]
    if missing:
        sys.exit(f"Missing secrets: {', '.join(missing)}")

    state = load_state()
    print("Groups:", ", ".join(f"{g['id']} (ping={g['ping']}, webhook=...{g['webhook'][-6:]})"
                               for g in GROUPS))
    if BACKFILL:
        print(f"Backfill {BACKFILL} for group: {BACKFILL_GROUP or 'all'}")
    failed = []
    for n, g in enumerate(GROUPS):
        if n:
            time.sleep(3)  # space out requests to Roblox between groups
        gid = g["id"]
        gstate = state["groups"].setdefault(gid, {})
        try:
            if not process_group(g, gstate):
                failed.append(gid)
        except Exception as e:  # one broken group shouldn't stop the others
            print(f"[{gid}] error: {e}")
            failed.append(gid)
        save_state(state)

    if failed:
        sys.exit(f"Failed groups: {', '.join(failed)}")


if __name__ == "__main__":
    main()
