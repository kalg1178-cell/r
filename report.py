#!/usr/bin/env python3
"""One-off sales report for a group, posted to that group's Discord webhook.

Reads the group's full sales history and its catalog, then posts:
  - a summary embed (revenue, sales, buyers, best day/weekday/hour, trend)
  - an embed with every item: units, revenue, days live, revenue per day
  - CSV files: items.csv, daily.csv, sales.csv

Env: the same secrets as notifier.py, plus
  REPORT_GROUP   group name (or part of it) or id, e.g. "MilkyPack"
"""
import csv
import io
import json
import os
import statistics
import sys
import time
import urllib.parse
import urllib.request
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timedelta

import notifier as N

WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def parse_time(iso):
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(N.TZ)
    except (AttributeError, ValueError):
        return None


def find_group(query):
    q = (query or "").strip().lower()
    for g in N.GROUPS:
        name = N.group_name(g["id"])
        if q in (g["id"], name.lower()) or (q and q in name.lower()):
            return g, name
    return None, None


def catalog_items(gid):
    """Every catalog item the group has listed: {key: item}."""
    out, cursor = {}, ""
    for extra in ("&IncludeNotForSale=true", ""):
        try:
            for _ in range(50):
                url = ("https://catalog.roblox.com/v2/search/items/details?CreatorType=Group"
                       f"&CreatorTargetId={gid}&Limit=120&SortType=3{extra}")
                if cursor:
                    url += "&Cursor=" + urllib.parse.quote(cursor)
                res = N.http(url) or {}
                for it in res.get("data") or []:
                    key = ("B" if it.get("itemType") == "Bundle" else "A") + str(it.get("id"))
                    out[key] = it
                cursor = res.get("nextPageCursor")
                if not cursor:
                    break
                time.sleep(1)
            return out
        except Exception as e:  # retry once without the optional filter
            print(f"catalog read failed ({e!r}){', retrying' if extra else ''}")
            out, cursor = {}, ""
    return out


def to_csv(rows, header):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    return ("\ufeff" + buf.getvalue()).encode("utf-8")  # BOM so Excel reads emoji/Hebrew


def post_with_files(webhook, payload, files):
    """POST a webhook message with file attachments (multipart)."""
    boundary = uuid.uuid4().hex
    parts = []

    def add(headers, data):
        parts.append(f"--{boundary}\r\n{headers}\r\n\r\n".encode() + data + b"\r\n")

    payload = dict(payload, allowed_mentions={"parse": []})
    add('Content-Disposition: form-data; name="payload_json"\r\nContent-Type: application/json',
        json.dumps(payload).encode())
    for i, (name, data) in enumerate(files):
        add(f'Content-Disposition: form-data; name="files[{i}]"; filename="{name}"\r\n'
            "Content-Type: text/csv", data)
    body = b"".join(parts) + f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(webhook, data=body, method="POST", headers={
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "User-Agent": "group-sales-notifier/1.0"})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                r.read()
            return
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(float(json.loads(e.read() or b"{}").get("retry_after", 2)) + 0.5)
                continue
            raise


def money(n):
    return f"R$ {round(n):,}"


def build_report(gname, gid, sales, more, catalog, now=None):
    now = now or N.now_local()
    today = now.date()
    items = {}
    buyers = Counter()
    buyer_names = {}
    daily = defaultdict(lambda: [0, 0])
    by_weekday = defaultdict(lambda: [0, 0])
    by_hour = defaultdict(lambda: [0, 0])
    sale_rows = []

    for s in sorted(sales, key=lambda s: s.get("created") or ""):
        d = s.get("details") or {}
        a = s.get("agent") or {}
        amt = int((s.get("currency") or {}).get("amount") or 0)
        t = parse_time(s.get("created")) or now
        key = N.item_key(s)
        it = items.setdefault(key, {"name": d.get("name") or "Unknown item",
                                    "type": "Bundle" if key[0] == "B" else "Asset",
                                    "units": 0, "rev": 0, "pending": 0, "first": t, "last": t,
                                    "buyers": Counter(), "u7": 0, "r7": 0, "u_prev7": 0})
        it["units"] += 1
        it["rev"] += amt
        it["pending"] += amt if s.get("isPending") else 0
        it["last"] = t
        bid = str(a.get("id") or "")
        if bid:
            it["buyers"][bid] += 1
            buyers[bid] += 1
            buyer_names[bid] = a.get("name") or bid
        age = (today - t.date()).days
        if age < 7:
            it["u7"] += 1
            it["r7"] += amt
        elif age < 14:
            it["u_prev7"] += 1
        daily[t.date().isoformat()][0] += 1
        daily[t.date().isoformat()][1] += amt
        by_weekday[t.weekday()][0] += 1
        by_weekday[t.weekday()][1] += amt
        by_hour[t.hour][0] += 1
        by_hour[t.hour][1] += amt
        sale_rows.append([t.strftime("%Y-%m-%d %H:%M"), it["name"], it["type"], key[1:], amt,
                          "yes" if s.get("isPending") else "no", a.get("name") or "", bid])

    # catalog: price, created date, favorites, and items that never sold
    for key, c in catalog.items():
        it = items.setdefault(key, {"name": c.get("name") or "Unknown item",
                                    "type": c.get("itemType") or "Asset", "units": 0, "rev": 0,
                                    "pending": 0, "first": None, "last": None,
                                    "buyers": Counter(), "u7": 0, "r7": 0, "u_prev7": 0})
        it["price"] = c.get("price")
        it["favorites"] = c.get("favoriteCount")
        it["created"] = parse_time(c.get("itemCreatedUtc"))
        it["name"] = c.get("name") or it["name"]

    total_rev = sum(i["rev"] for i in items.values())
    total_units = sum(i["units"] for i in items.values())
    rows = []
    for key, it in items.items():
        live_from = it.get("created") or it["first"]
        days_live = max((now - live_from).total_seconds() / 86400, 1 / 24) if live_from else None
        to_first = ((it["first"] - it["created"]).total_seconds() / 3600
                    if it.get("created") and it["first"] else None)
        repeat = sum(1 for c in it["buyers"].values() if c > 1)
        it.update(key=key, days_live=days_live, to_first_h=to_first, repeat=repeat,
                  per_day=(it["rev"] / days_live) if days_live else 0,
                  units_per_day=(it["units"] / days_live) if days_live else 0,
                  share=(it["rev"] * 100 / total_rev) if total_rev else 0,
                  since_last=((now - it["last"]).total_seconds() / 86400) if it["last"] else None)
        rows.append(it)
    rows.sort(key=lambda r: (r["rev"], r["units"]), reverse=True)

    def f1(x):
        return "" if x is None else round(x, 1)

    items_csv = to_csv([[
        r["name"], r["type"], r["key"][1:], r.get("price", ""), r["units"], r["rev"], r["pending"],
        f1(r["share"]),
        r["created"].strftime("%Y-%m-%d %H:%M") if r.get("created") else "",
        r["first"].strftime("%Y-%m-%d %H:%M") if r["first"] else "",
        r["last"].strftime("%Y-%m-%d %H:%M") if r["last"] else "",
        f1(r["days_live"]), f1(r["per_day"]), round(r["units_per_day"], 2),
        f1(r["to_first_h"]), f1(r["since_last"]), r["u7"], r["r7"],
        len(r["buyers"]), r["repeat"], r.get("favorites", ""),
        f1(r["units"] * 100 / r["favorites"]) if r.get("favorites") else "",
        N.item_link(r["key"]),
    ] for r in rows], [
        "item", "type", "id", "price", "units_sold", "revenue", "revenue_pending", "revenue_share_%",
        "created", "first_sale", "last_sale", "days_live", "revenue_per_day", "units_per_day",
        "hours_to_first_sale", "days_since_last_sale", "units_last_7d", "revenue_last_7d",
        "unique_buyers", "repeat_buyers", "favorites", "sales_per_100_favorites", "link"])

    first_day = min(daily) if daily else today.isoformat()
    day_rows, d = [], datetime.fromisoformat(first_day).date()
    while d <= today:
        c, r = daily.get(d.isoformat(), [0, 0])
        day_rows.append([d.isoformat(), WEEKDAYS[d.weekday()], c, r])
        d += timedelta(days=1)
    daily_csv = to_csv(day_rows, ["date", "weekday", "sales", "revenue"])
    sales_csv = to_csv(sale_rows, ["time", "item", "type", "id", "earned", "pending", "buyer", "buyer_id"])

    # ---- summary embed
    n_days = len(day_rows)
    returning = sum(1 for c in buyers.values() if c > 1)
    last7 = sum(r[3] for r in day_rows[-7:])
    prev7 = sum(r[3] for r in day_rows[-14:-7])
    best_day = max(day_rows, key=lambda r: r[3]) if day_rows else None
    best_wd = max(by_weekday.items(), key=lambda kv: kv[1][1]) if by_weekday else None
    best_hr = max(by_hour.items(), key=lambda kv: kv[1][1]) if by_hour else None
    sold = [r for r in rows if r["units"]]
    unsold = [r for r in rows if not r["units"]]
    median_rev = statistics.median([r["rev"] for r in sold]) if sold else 0
    top_buyer = buyers.most_common(1)[0] if buyers else None
    bundles = [r for r in sold if r["type"] == "Bundle"]
    trend = (f"{'▲' if last7 >= prev7 else '▼'} {abs(round((last7 - prev7) * 100 / prev7))}% vs the week before"
             if prev7 and n_days >= 14 else "no full week before it to compare yet")

    fields = [
        {"name": "Revenue", "value": f"**{money(total_rev)}** from **{total_units:,}** sales"
                                     f" (avg {money(total_rev / total_units if total_units else 0)} per sale)", "inline": False},
        {"name": "Per day", "value": f"{money(total_rev / n_days if n_days else 0)}/day over {n_days} days"
                                     f" since the first sale", "inline": False},
        {"name": "Last 7 days", "value": f"{money(last7)} · {trend}", "inline": False},
        {"name": "Buyers", "value": f"{len(buyers):,} buyers · {returning:,} bought more than once"
                                    f" ({round(returning * 100 / len(buyers)) if buyers else 0}%)", "inline": False},
        {"name": "Items", "value": f"{len(sold)} sold at least once · {len(unsold)} with no sales yet"
                                   f" · median {money(median_rev)} per selling item", "inline": False},
    ]
    if bundles and len(bundles) != len(sold):
        brev = sum(r["rev"] for r in bundles)
        fields.append({"name": "Bundles vs other items", "inline": False,
                       "value": f"Bundles {money(brev)} ({round(brev * 100 / total_rev)}%) · "
                                f"other {money(total_rev - brev)}"})
    if best_day:
        fields.append({"name": "Best day", "inline": True,
                       "value": f"{N.nice_day(best_day[0])}\n{money(best_day[3])} · {best_day[2]} sales"})
    if best_wd:
        fields.append({"name": "Best weekday", "inline": True,
                       "value": f"{WEEKDAYS[best_wd[0]]}\n{money(best_wd[1][1])} total"})
    if best_hr:
        fields.append({"name": "Best hour (Israel)", "inline": True,
                       "value": f"{best_hr[0]:02d}:00–{(best_hr[0] + 1) % 24:02d}:00\n{money(best_hr[1][1])} total"})
    if top_buyer:
        bid, c = top_buyer
        fields.append({"name": "Top buyer", "inline": False,
                       "value": f"[{buyer_names[bid]}](https://www.roblox.com/users/{bid}/profile) — {c} items"})
    note = (" Roblox stopped returning older history, so the oldest sales may be missing." if more else "")
    summary = {"title": f"📈 Sales report · {gname}", "color": N.SUMMARY_COLOR,
               "description": f"All sales up to {now.strftime('%d %b %Y %H:%M')} (Israel time). "
                              "Revenue is what the group earns, after Roblox's cut. "
                              "Days live counts from when each item was created." + note,
               "fields": fields}

    # ---- items embeds (every item, ~25 per embed)
    lines = []
    for i, r in enumerate(rows, 1):
        live = f"{r['days_live']:.1f}d live" if r["days_live"] else "?"
        if r["units"]:
            lines.append(f"**{i}. [{r['name'][:45]}]({N.item_link(r['key'])})**\n"
                         f"{r['units']} sold · {money(r['rev'])} ({r['share']:.0f}%) · {live} · "
                         f"{money(r['per_day'])}/day")
        else:
            lines.append(f"**{i}. [{r['name'][:45]}]({N.item_link(r['key'])})**\nno sales · {live}")
    item_embeds, chunk = [], []
    for line in lines:
        if sum(len(x) + 1 for x in chunk) + len(line) > 3900:
            item_embeds.append(chunk)
            chunk = []
        chunk.append(line)
    if chunk:
        item_embeds.append(chunk)
    item_embeds = [{"title": "🧸 Items" + (f" ({n + 1}/{len(item_embeds)})" if len(item_embeds) > 1 else ""),
                    "color": N.EMBED_COLOR, "description": "\n".join(c)}
                   for n, c in enumerate(item_embeds)]
    files = [("items.csv", items_csv), ("daily.csv", daily_csv), ("sales.csv", sales_csv)]
    return summary, item_embeds, files


def main():
    query = os.environ.get("REPORT_GROUP", "")
    if not N.COOKIE or not N.GROUPS:
        sys.exit("Missing ROBLOX_COOKIE or GROUPS")
    g, gname = find_group(query)
    if not g:
        sys.exit(f"No configured group matches {query!r}")
    print(f"Report for {gname} ({g['id']})")
    sales, more = N.fetch_sales(g["id"], set(), max_pages=N.REBUILD_MAX_PAGES)
    uniq = list({N.sale_key(s): s for s in sales}.values())
    print(f"{len(uniq)} sales{' (history cut off)' if more else ''}")
    catalog = catalog_items(g["id"])
    print(f"{len(catalog)} catalog items")
    summary, item_embeds, files = build_report(gname, g["id"], uniq, more, catalog)
    post_with_files(g["webhook"], {"embeds": [summary]}, files)
    for i in range(0, len(item_embeds), 10):
        time.sleep(1)
        N.post_discord(g["webhook"], {"embeds": item_embeds[i:i + 10]})
    print("Report posted")


if __name__ == "__main__":
    main()
