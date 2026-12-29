#!/usr/bin/env python3
"""Roblox group sales -> Discord notifier.

Each run fetches the latest sales of every configured group, posts new ones
to Discord, keeps sales stats, and sends milestones, trending alerts and
daily/weekly summaries. State lives in a JSON file (STATE_FILE).

Runs either once per call (GitHub Actions: `python3 notifier.py`) or in a
loop from railway_bot.py.

Env vars:
  ROBLOX_COOKIE    .ROBLOSECURITY of a bot/alt account that can view sales
                   in every group listed
  GROUPS           one line per group: <group id> <webhook url> [ping]
                     602962540 https://discord.com/api/webhooks/aaa ping
                     12345678  https://discord.com/api/webhooks/bbb
                   "ping" = tag DISCORD_USER_ID on that group's sales,
                   milestones and trending alerts.
  GROUPS_EXTRA     (optional) more lines like GROUPS, so a group can be added
                   without retyping the whole GROUPS secret
  GAMES            (optional) "<universe id>:<group id>" per game: posts new
                   visits and players online to that group's webhook, no ping,
                   no player names
  GROUP_ID         (old way, used only when GROUPS is empty)
  DISCORD_WEBHOOK  default Discord webhook URL
  DISCORD_USER_ID  (optional) your Discord user id
  BACKFILL         (optional) resend the last N sales (max 1000)
  BACKFILL_GROUP   (optional) only backfill / rebuild this group id
  REBUILD_STATS    (optional) "true" = rebuild stats from the sales history
  TIMEZONE         (optional) for days and summaries, default Asia/Jerusalem
  STATE_FILE       (optional) path of the state file, default state.json
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo(os.environ.get("TIMEZONE") or "Asia/Jerusalem")
except Exception:
    TZ = timezone(timedelta(hours=2))

STATE_FILE = os.environ.get("STATE_FILE") or "state.json"
MAX_PAGES = 3            # up to 300 sales per group per run
REBUILD_MAX_PAGES = 300  # up to 30,000 sales when rebuilding stats
KEEP_SEEN = 1000         # how many sale ids to remember per group
KEEP_DAYS = 60           # days of daily stats to keep
GAME_EVERY = 600         # at most one visits message per game every 10 minutes
EMBED_COLOR = 0xFF8FC7
SUMMARY_COLOR = 0x8FD3FF
SUMMARY_AFTER_MIN = 10   # send yesterday's summary from 00:10 (late sales land first)

TREND_DAYS = 14          # baseline window for "trending"
TREND_MIN = 5            # an item needs at least this many sales today
TREND_X = 3              # ...and this many times its usual daily sales
ITEM_MS = [10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000, 25000, 50000, 100000]
TOTAL_MS = [100, 250, 500, 1000, 2500, 5000, 10000, 25000, 50000, 100000, 250000, 500000]
DAY_ROBUX_MS = [100, 250, 500, 1000, 2500, 5000, 10000, 25000, 50000, 100000]

COOKIE = os.environ.get("ROBLOX_COOKIE", "").strip()
if COOKIE.startswith(".ROBLOSECURITY="):
    COOKIE = COOKIE[len(".ROBLOSECURITY="):]
WEBHOOK = os.environ.get("DISCORD_WEBHOOK", "").strip()
USER_ID = "".join(ch for ch in os.environ.get("DISCORD_USER_ID", "") if ch.isdigit())


def parse_groups():
    """[{id, webhook, ping}] from GROUPS, falling back to GROUP_ID."""
    groups, ids = [], set()
    text = os.environ.get("GROUPS", "") + "\n" + os.environ.get("GROUPS_EXTRA", "")
    for line in text.splitlines():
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
REBUILD = os.environ.get("REBUILD_STATS", "").strip().lower() in ("1", "true", "yes")


# ---------------------------------------------------------------- helpers

def http(url, method="GET", body=None, headers=None):
    h = {"User-Agent": "group-sales-notifier/1.0", "Accept": "application/json"}
    if headers:
        h.update(headers)
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    attempts = 6 if method == "GET" else 1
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
                # back off hard: quick retries just extend Roblox's limit window
                wait = min(max(wait, 10 * 2 ** attempt), 90)  # 10, 20, 40, 80, 90s
                print(f"rate limited by {urllib.parse.urlparse(url).netloc}, waiting {wait:.0f}s")
                time.sleep(wait)
                continue
            raise


def now_local():
    return datetime.now(TZ)


def today_str():
    return now_local().date().isoformat()


def day_of(iso):
    """Local calendar day (YYYY-MM-DD) of a Roblox timestamp."""
    if iso:
        try:
            return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(TZ).date().isoformat()
        except ValueError:
            pass
    return today_str()


def shift(day, n):
    return (date.fromisoformat(day) + timedelta(days=n)).isoformat()


def nice_day(day):
    return date.fromisoformat(day).strftime("%a %d %b").replace(" 0", " ")


def highest(thresholds, value):
    best = 0
    for t in thresholds:
        if value >= t:
            best = t
    return best


def ordinal(n):
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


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
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, separators=(",", ":"))
    os.replace(tmp, STATE_FILE)


def sale_key(s):
    return str(s.get("idHash") or s.get("id"))


def item_key(s):
    d = s.get("details") or {}
    kind = {"Bundle": "B", "GamePass": "P"}.get(d.get("type"), "A")
    return kind + str(d.get("id") or "0")


def item_link(key):
    kind, item_id = key[0], key[1:]
    if kind == "P":
        return f"https://www.roblox.com/game-pass/{item_id}"
    return (f"https://www.roblox.com/bundles/{item_id}" if kind == "B"
            else f"https://www.roblox.com/catalog/{item_id}")


def group_name(gid):
    try:
        return (http(f"https://groups.roblox.com/v1/groups/{gid}") or {}).get("name") or f"Group {gid}"
    except Exception:
        return f"Group {gid}"


# ---------------------------------------------------------------- Roblox

def fetch_sales(gid, seen, max_pages=MAX_PAGES):
    """Newest first. Returns (sales, more_history_left)."""
    sales, cursor = [], ""
    # long reads (rebuild / big backfill) go slowly so Roblox doesn't rate-limit
    gap = 2 if max_pages <= MAX_PAGES else 8
    for page_no in range(max_pages):
        if page_no:
            time.sleep(gap)
        url = (f"https://economy.roblox.com/v2/groups/{gid}/transactions"
               f"?transactionType=Sale&limit=100&sortOrder=Desc")
        if cursor:
            url += "&cursor=" + urllib.parse.quote(cursor)
        try:
            res = http(url, headers={"Cookie": f".ROBLOSECURITY={COOKIE}"}) or {}
        except urllib.error.HTTPError as e:
            # deep pages can be refused (old history / expired cursor):
            # keep what we already have instead of failing the whole run
            if page_no and e.code in (400, 429, 500, 503):
                print(f"[{gid}] stopped paging at page {page_no + 1} (HTTP {e.code}), "
                      f"keeping {len(sales)} sales")
                return sales, True
            raise
        if page_no and page_no % 10 == 0:
            print(f"[{gid}] read {len(sales)} sales so far…")
        page = res.get("data") or []
        sales.extend(page)
        cursor = res.get("nextPageCursor")
        # stop once this page reaches sales we already know
        if not cursor or any(sale_key(s) in seen for s in page):
            break
    return sales, bool(cursor)


def thumbnails(sales):
    """{(type, id): imageUrl} for the items in these sales."""
    out = {}
    groups = {"Asset": set(), "Bundle": set(), "GamePass": set()}
    for s in sales:
        d = s.get("details") or {}
        t = d.get("type") if d.get("type") in groups else "Asset"
        if d.get("id"):
            groups[t].add(str(d["id"]))
    endpoints = {
        "Asset": "https://thumbnails.roblox.com/v1/assets?assetIds={}&size=150x150&format=Png",
        "Bundle": "https://thumbnails.roblox.com/v1/bundles/thumbnails?bundleIds={}&size=150x150&format=Png",
        "GamePass": "https://thumbnails.roblox.com/v1/game-passes?gamePassIds={}&size=150x150&format=Png",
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


def headshots(sales):
    """{user id: avatar headshot url} for the buyers of these sales."""
    ids = sorted({str((s.get("agent") or {}).get("id")) for s in sales
                  if (s.get("agent") or {}).get("id")})
    out = {}
    for i in range(0, len(ids), 100):
        try:
            res = http("https://thumbnails.roblox.com/v1/users/avatar-headshot?userIds="
                       + ",".join(ids[i:i + 100]) + "&size=48x48&format=Png&isCircular=true") or {}
            for item in res.get("data") or []:
                if item.get("imageUrl"):
                    out[str(item.get("targetId"))] = item["imageUrl"]
        except Exception as e:  # avatars are optional
            print(f"headshot fetch failed: {e}")
    return out


# ---------------------------------------------------------------- stats

def new_stats():
    return {"daily": {}, "items": {}, "buyers": {}, "total": {"c": 0, "r": 0},
            "since": today_str(), "full_history": False,
            "ms_item": {}, "ms_total": 0, "ms_day": {}, "trend": {}}


def count_sale(st, s):
    """Add one sale to the stats. Returns (buyer's purchase number, milestones)."""
    d = s.get("details") or {}
    a = s.get("agent") or {}
    amt = int((s.get("currency") or {}).get("amount") or 0)
    day_key = day_of(s.get("created"))
    day = st["daily"].setdefault(day_key, {"c": 0, "r": 0, "items": {}, "buyers": {}})
    day["c"] += 1
    day["r"] += amt
    k = item_key(s)
    it = day["items"].setdefault(k, [0, 0])
    it[0] += 1
    it[1] += amt

    info = st["items"].setdefault(k, {"n": "Unknown item", "c": 0, "r": 0})
    info["n"] = d.get("name") or info["n"]
    info["c"] += 1
    info["r"] += amt

    events = []
    t = highest(ITEM_MS, info["c"])
    if t > st["ms_item"].get(k, 0):
        st["ms_item"][k] = t
        events.append(("item", k, t))
    st["total"]["c"] += 1
    st["total"]["r"] += amt
    t = highest(TOTAL_MS, st["total"]["c"])
    if t > st["ms_total"]:
        st["ms_total"] = t
        events.append(("total", None, t))

    purchase_no = None
    bid = str(a.get("id") or "")
    if bid:
        day["buyers"][bid] = day["buyers"].get(bid, 0) + 1
        b = st["buyers"].setdefault(bid, {"n": a.get("name") or "?", "c": 0, "f": day_key})
        b["c"] += 1
        b["n"] = a.get("name") or b["n"]
        purchase_no = b["c"]
    return purchase_no, events


def prune(st):
    cutoff = shift(today_str(), -KEEP_DAYS)
    st["daily"] = {d: v for d, v in st["daily"].items() if d >= cutoff}
    short = shift(today_str(), -7)
    st["ms_day"] = {d: v for d, v in st["ms_day"].items() if d >= short}
    st["trend"] = {d: v for d, v in st["trend"].items() if d >= short}


def period_totals(st, days):
    out = {"c": 0, "r": 0, "items": {}, "buyers": {}}
    for d in days:
        day = st["daily"].get(d)
        if not day:
            continue
        out["c"] += day["c"]
        out["r"] += day["r"]
        for k, (c, r) in day["items"].items():
            it = out["items"].setdefault(k, [0, 0])
            it[0] += c
            it[1] += r
        for bid, c in day["buyers"].items():
            out["buyers"][bid] = out["buyers"].get(bid, 0) + c
    return out


def period_days(period, today=None):
    """(days, previous days, title, comparison label) for a named period."""
    today = today or today_str()
    yday = shift(today, -1)
    if period == "today":
        return [today], [yday], f"Today · {nice_day(today)}", "vs yesterday"
    if period == "yesterday":
        return [yday], [shift(today, -2)], f"Daily summary · {nice_day(yday)}", "vs the day before"
    if period == "week":  # last 7 days including today
        days = [shift(today, -i) for i in range(6, -1, -1)]
        prev = [shift(today, -i) for i in range(13, 6, -1)]
        return days, prev, f"Last 7 days · {nice_day(days[0])} – {nice_day(days[-1])}", "vs the 7 days before"
    if period == "month":
        days = [shift(today, -i) for i in range(29, -1, -1)]
        prev = [shift(today, -i) for i in range(59, 29, -1)]
        return days, prev, f"Last 30 days · {nice_day(days[0])} – {nice_day(days[-1])}", "vs the 30 days before"
    raise ValueError(period)


def week_days(last_sat):
    days = [shift(last_sat, -i) for i in range(6, -1, -1)]
    prev = [shift(last_sat, -i) for i in range(13, 6, -1)]
    return days, prev, f"Weekly summary · {nice_day(days[0])} – {nice_day(days[-1])}", "vs last week"


def top_items(st, totals, n=5):
    rows = sorted(totals["items"].items(), key=lambda kv: (kv[1][1], kv[1][0]), reverse=True)[:n]
    return [(st["items"].get(k, {}).get("n", "Unknown item"), k, c, r) for k, (c, r) in rows]


def top_buyers(st, totals, n=5):
    rows = sorted(totals["buyers"].items(), key=lambda kv: kv[1], reverse=True)[:n]
    return [(st["buyers"].get(bid, {}).get("n", "?"), bid, c) for bid, c in rows]


def summary_embed(st, gname, days, prev, title, vs):
    cur = period_totals(st, days)
    old = period_totals(st, prev)
    has_prev = st.get("since", "9999") <= prev[0]

    def delta(a, b):
        if not has_prev:
            return ""
        if b == 0:
            return "  ·  new" if a else ""
        p = round((a - b) * 100 / b)
        return f"  ·  {'▲' if p >= 0 else '▼'} {abs(p)}% {vs}"

    returning = sum(1 for bid in cur["buyers"]
                    if st["buyers"].get(bid, {}).get("f", "9999") < days[0])
    fields = [
        {"name": "Sales", "value": f"**{cur['c']:,}**{delta(cur['c'], old['c'])}", "inline": False},
        {"name": "Earned", "value": f"**R$ {cur['r']:,}**{delta(cur['r'], old['r'])}", "inline": False},
        {"name": "Buyers", "value": f"{len(cur['buyers']):,} ({returning:,} returning)", "inline": False},
    ]
    items = top_items(st, cur)
    if items:
        fields.append({"name": "Top items", "inline": False, "value": "\n".join(
            f"{i}. [{name}]({item_link(k)}) — {c} sold · R$ {r:,}"
            for i, (name, k, c, r) in enumerate(items, 1))[:1024]})
    buyers = top_buyers(st, cur, 3)
    if buyers:
        fields.append({"name": "Top buyers", "inline": False, "value": "\n".join(
            f"{i}. [{name}](https://www.roblox.com/users/{bid}/profile) — {c} item{'s' if c != 1 else ''}"
            for i, (name, bid, c) in enumerate(buyers, 1))})
    embed = {"title": f"📊 {title}", "color": SUMMARY_COLOR,
             "author": {"name": gname}, "fields": fields}
    if cur["c"] == 0:
        embed["description"] = "No sales in this period."
    if st.get("since", "") > days[0]:
        embed["footer"] = {"text": f"Stats start {nice_day(st['since'])}"}
    return embed


def due_summaries(st, gname):
    """Embeds for a daily/weekly summary that is due now."""
    now = now_local()
    today = now.date().isoformat()
    yday = shift(today, -1)
    since_midnight = now.hour * 60 + now.minute
    out = []

    if "last_daily" not in st:
        st["last_daily"] = yday  # start from tomorrow's summary
    elif st["last_daily"] < yday and since_midnight >= SUMMARY_AFTER_MIN:
        days, prev, title, vs = period_days("yesterday", today)
        out.append(summary_embed(st, gname, days, prev, title, vs))
        st["last_daily"] = yday

    # weeks run Sunday-Saturday; the weekly summary goes out on Sunday
    days_since_sat = (now.weekday() - 5) % 7
    last_sat = shift(today, -(days_since_sat or 7))
    if "last_weekly" not in st:
        st["last_weekly"] = last_sat
    elif st["last_weekly"] < last_sat and (days_since_sat > 1 or since_midnight >= SUMMARY_AFTER_MIN):
        days, prev, title, vs = week_days(last_sat)
        out.append(summary_embed(st, gname, days, prev, title, vs))
        st["last_weekly"] = last_sat
    return out


def live_alerts(st, gname, events):
    """Milestone, daily-robux and trending lines for this run."""
    lines = []
    partial = "" if st.get("full_history") else f" (counted since {nice_day(st['since'])})"
    for kind, k, t in events:
        if kind == "item":
            name = st["items"].get(k, {}).get("n", "An item")
            lines.append(f"🏆 **[{name}]({item_link(k)})** just hit **{t:,} sales**!{partial}")
        else:
            lines.append(f"🎉 **{gname}** just passed **{t:,} total sales**!{partial}")

    today = today_str()
    day = st["daily"].get(today)
    if not day:
        return lines

    t = highest(DAY_ROBUX_MS, day["r"])
    if t > st["ms_day"].get(today, 0):
        st["ms_day"][today] = t
        lines.append(f"💰 **R$ {t:,}** earned today in **{gname}**!")

    prev_days = [shift(today, -i) for i in range(1, TREND_DAYS + 1)]
    known = [d for d in prev_days if d >= st.get("since", today)]
    if len(known) < 3:  # not enough history to know what "usual" is
        return lines
    alerted = st["trend"].setdefault(today, [])
    for k, (c, _r) in day["items"].items():
        if k in alerted:
            continue
        base = sum(st["daily"].get(d, {}).get("items", {}).get(k, [0, 0])[0] for d in known) / len(known)
        if c >= max(TREND_MIN, TREND_X * base):
            alerted.append(k)
            name = st["items"].get(k, {}).get("n", "An item")
            if base < 0.5:
                lines.append(f"🚀 **[{name}]({item_link(k)})** is taking off: **{c} sales today**")
            else:
                lines.append(f"🔥 **[{name}]({item_link(k)})** is trending: **{c} sales today**, "
                             f"{c / base:.1f}× its usual {base:.1f}/day")
    return lines


# ---------------------------------------------------------------- Discord

def build_embed(s, thumbs, avatars, gname, purchase_no=None):
    d = s.get("details") or {}
    agent = s.get("agent") or {}
    cur = s.get("currency") or {}
    t = d.get("type") if d.get("type") in ("Asset", "Bundle", "GamePass") else "Asset"
    item_id = str(d.get("id") or "")
    name = d.get("name") or "Unknown item"
    buyer = agent.get("name") or "Unknown buyer"
    embed = {
        "title": f"💸 {name}",
        "color": EMBED_COLOR,
        "author": {"name": buyer},
        "fields": [{"name": "Earned", "value": f"R$ {cur.get('amount', '?')}", "inline": True}],
        "footer": {"text": f"{gname} · {'Pending' if s.get('isPending') else 'Sale'}"},
    }
    if agent.get("id"):
        bid = str(agent["id"])
        embed["author"]["url"] = f"https://www.roblox.com/users/{bid}/profile"
        if avatars.get(bid):
            embed["author"]["icon_url"] = avatars[bid]
    if purchase_no:
        embed["fields"].append({"name": "Buyer", "inline": True, "value":
                                "✨ First purchase" if purchase_no == 1
                                else f"🔁 {ordinal(purchase_no)} purchase"})
    if item_id:
        # Discord merges embeds that share a URL into one, so two sales of the
        # same item would show as a single card. A per-sale query keeps them apart.
        link = item_link(item_key(s))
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


def ping_payload(g, payload, extra_text=None):
    ping = USER_ID if g["ping"] else ""
    text = " ".join(x for x in (f"<@{ping}>" if ping else "", extra_text or "") if x)
    if text:
        payload["content"] = text
    payload["allowed_mentions"] = {"users": [ping] if ping else []}
    return payload


def post_sales(g, sales, gname, header=None, purchase_nos=None):
    purchase_nos = purchase_nos or {}
    thumbs = thumbnails(sales)
    avatars = headshots(sales)
    embeds = [build_embed(s, thumbs, avatars, gname, purchase_nos.get(sale_key(s))) for s in sales]
    for i in range(0, len(embeds), 10):  # Discord max 10 embeds/message
        payload = {"embeds": embeds[i:i + 10]}
        if i == 0:  # one ping per group per run, not per message
            ping_payload(g, payload, header)
        post_discord(g["webhook"], payload)
        time.sleep(1)


# ---------------------------------------------------------------- main flow

def process_group(g, gstate, backfill=0, rebuild=False):
    """Returns True if the group was read successfully."""
    gid = g["id"]
    gname = group_name(gid)
    gstate["name"] = gname
    seen_list = gstate.get("seen", [])
    seen = set(seen_list)
    st = gstate.get("stats") or new_stats()

    try:
        if rebuild:
            sales, more = fetch_sales(gid, set(), max_pages=REBUILD_MAX_PAGES)
        elif backfill:
            sales, more = fetch_sales(gid, set(), max_pages=(backfill + 99) // 100)
        else:
            sales, more = fetch_sales(gid, seen)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            # cookie expired or no permission: tell Discord once, not every run
            if not gstate.get("auth_alerted"):
                post_discord(g["webhook"], {"content": f"⚠️ Sales bot can't read sales of **{gname}** "
                              f"(HTTP {e.code}). The Roblox cookie probably expired, or "
                              "the bot account doesn't have permission to view this "
                              "group's sales. Fix it and update ROBLOX_COOKIE if needed."})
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
    oldest_first = sorted(uniq, key=lambda s: s.get("created") or "")

    header, purchase_nos, events, to_post = None, {}, [], []
    if rebuild:
        st = new_stats()
        for s in oldest_first:
            purchase_nos[sale_key(s)], _ = count_sale(st, s)  # no milestone spam for history
        st["since"] = day_of(oldest_first[0].get("created")) if oldest_first else today_str()
        st["full_history"] = not more
        today = today_str()
        if today in st["daily"]:
            st["ms_day"][today] = highest(DAY_ROBUX_MS, st["daily"][today]["r"])
            st["trend"][today] = list(st["daily"][today]["items"])
        st["last_daily"] = shift(today, -1)
        st.pop("last_weekly", None)
        if gstate.get("initialized") and seen:
            # only sales newer than the newest one we already know; older ones
            # fell out of the "seen" list long ago and must not be re-posted
            for s in uniq:  # newest first
                if sale_key(s) in seen:
                    break
                to_post.append(s)
            to_post.reverse()
        note = "full history" if not more else f"only the last {len(uniq):,} sales were loaded"
        post_discord(g["webhook"], {"content":
                     f"✅ Stats rebuilt for **{gname}**: {st['total']['c']:,} sales, "
                     f"R$ {st['total']['r']:,} since {nice_day(st['since'])} ({note})."})
    else:
        new = [s for s in oldest_first if sale_key(s) not in seen]
        if not gstate.get("initialized"):
            # first run for this group: remember existing sales without spamming
            new = []
            post_discord(g["webhook"], {"content": f"✅ Sales bot connected to **{gname}** ({gid}). "
                          "New sales will show up here."})
            print(f"[{gid}] Initialized with {len(uniq)} existing sales")
        for s in new:  # only sales never counted before
            purchase_nos[sale_key(s)], ev = count_sale(st, s)
            events.extend(ev)
        if backfill:
            to_post = list(reversed(uniq[:backfill]))  # oldest first
            header = f"📜 Last {len(to_post)} sale(s) of **{gname}**:"
        else:
            to_post = new

    if to_post:
        post_sales(g, to_post, gname, header, purchase_nos)
    elif backfill:
        post_discord(g["webhook"], {"content": f"📜 No sales found for **{gname}** ({gid})."})

    if not rebuild:
        lines = live_alerts(st, gname, events)
        if lines:
            post_discord(g["webhook"], ping_payload(g, {}, "\n".join(lines)[:1900]))

    summaries = due_summaries(st, gname)
    for i in range(0, len(summaries), 10):
        post_discord(g["webhook"], {"embeds": summaries[i:i + 10]})

    prune(st)
    gstate["stats"] = st
    gstate["initialized"] = True
    merged, mkeys = [], set()
    for k in [sale_key(s) for s in uniq] + seen_list:
        if k not in mkeys:
            mkeys.add(k)
            merged.append(k)
    gstate["seen"] = merged[:KEEP_SEEN]
    print(f"[{gid}] Posted {len(to_post)} sale(s), {len(events)} milestone(s), "
          f"{len(summaries)} summary(ies)")
    return True


def watch_games(state):
    """Post new visits and players online. Optional: must never stop the sales."""
    for uid, gid in re.findall(r"(\d+):(\d+)", os.environ.get("GAMES", "")):
        g = next((x for x in GROUPS if x["id"] == gid), None)
        if not g:
            continue
        try:
            rows = (http(f"https://games.roblox.com/v1/games?universeIds={uid}") or {}).get("data")
            if not rows:
                continue
            visits, playing = int(rows[0]["visits"]), int(rows[0]["playing"])
            old = state.setdefault("games", {}).get(uid)
            if old and (visits <= old["visits"] or time.time() - old["at"] < GAME_EVERY):
                continue
            name = rows[0].get("name") or "Game"
            if old:
                n = visits - old["visits"]
                text = (f"⛵ **{name}**: {n:,} new visit{'s' if n != 1 else ''} · "
                        f"{playing:,} playing now · {visits:,} in total")
            else:
                text = f"✅ Watching **{name}**: {visits:,} visits so far."
            post_discord(g["webhook"], {"content": text})
            state["games"][uid] = {"visits": visits, "at": int(time.time())}
        except Exception as e:
            print(f"[game {uid}] {e!r}")


def run_once(backfill=None, backfill_group=None, rebuild=None):
    """One pass over every group. Returns the ids of groups that failed."""
    backfill = BACKFILL if backfill is None else backfill
    backfill_group = BACKFILL_GROUP if backfill_group is None else backfill_group
    rebuild = REBUILD if rebuild is None else rebuild

    state = load_state()
    failed = []
    for n, g in enumerate(GROUPS):
        if n:
            time.sleep(3)  # space out requests to Roblox between groups
        gid = g["id"]
        targeted = not backfill_group or backfill_group == gid
        gstate = state["groups"].setdefault(gid, {})
        try:
            if not process_group(g, gstate, backfill if targeted else 0, rebuild and targeted):
                failed.append(gid)
        except Exception as e:  # one broken group shouldn't stop the others
            print(f"[{gid}] error: {e!r}")
            failed.append(gid)
        save_state(state)
    if not backfill and not rebuild:
        watch_games(state)
        save_state(state)
    return failed


def main():
    missing = [n for n, v in (("ROBLOX_COOKIE", COOKIE), ("GROUPS or GROUP_ID", GROUPS)) if not v]
    missing += [f"webhook for group {g['id']}" for g in GROUPS if not g["webhook"]]
    if missing:
        sys.exit(f"Missing secrets: {', '.join(missing)}")
    print("Groups:", ", ".join(f"{g['id']} (ping={g['ping']})"
                               for g in GROUPS))
    if BACKFILL or REBUILD:
        print(f"Backfill {BACKFILL}, rebuild {REBUILD}, for group: {BACKFILL_GROUP or 'all'}")
    failed = run_once()
    if failed:
        sys.exit(f"Failed groups: {', '.join(failed)}")


if __name__ == "__main__":
    main()
