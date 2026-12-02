"""Hotelár-figyelő. Futtatás: python monitor.py [--city Budapest] [--days 5]"""
import argparse, asyncio, json, os, random, smtplib, ssl, sys, urllib.request
from datetime import date, timedelta
from email.message import EmailMessage
from pathlib import Path
from playwright.async_api import async_playwright
import gh

ROOT = Path(__file__).parent
CFG = json.loads((ROOT / "config.json").read_text())
STATE = ROOT / "state"
STATE.mkdir(exist_ok=True)


def load(name, default):
    f = STATE / name
    return json.loads(f.read_text()) if f.exists() else default


def save(name, data):
    (STATE / name).write_text(json.dumps(data, ensure_ascii=False, indent=1))


def notify(items):
    lines = [f"{i['hotel']} ({i['city']}): {i['checkin']} → {i['checkout']}, {i['nights']} éj, "
             f"{i['price']:,} Ft/éj".replace(",", " ") for i in items]
    title = f"Hotel ár {CFG['max_price_per_night']:,} Ft alatt: {len(items)} találat".replace(",", " ")
    body = "\n".join(lines)
    topic = os.environ.get("NTFY_TOPIC")
    if topic:
        req = urllib.request.Request(f"https://ntfy.sh/{topic}", data=body.encode(),
                                     headers={"Title": title.encode().decode("latin-1", "ignore") or "Hotel",
                                              "Click": items[0]["url"]})
        urllib.request.urlopen(req, timeout=30)
    user, pw = os.environ.get("GMAIL_USER"), os.environ.get("GMAIL_APP_PASSWORD")
    if user and pw:
        msg = EmailMessage()
        msg["Subject"], msg["From"], msg["To"] = title, user, os.environ.get("MAIL_TO") or user
        msg.set_content("\n\n".join(f"{l}\n{i['url']}" for l, i in zip(lines, items)))
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context()) as s:
            s.login(user, pw)
            s.send_message(msg)
    print(title + "\n" + body)


async def run_city(pg, city, days_limit=None):
    today = date.today()
    start = today + timedelta(days=CFG["window_start_days"])
    end = today + timedelta(days=CFG["window_end_days"])
    templates = load("templates.json", {})
    if city not in templates:
        templates[city] = await gh.build_template(pg, city, CFG["adults"], CFG["child_ages"], start, start + timedelta(days=1))
        save("templates.json", templates)
    tpl = templates[city]

    # 1) 1 éjszakás árak minden napra
    nightly = load(f"nightly_{city}.json", {})  # hotel -> {date: price}
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    if days_limit:
        days = days[:days_limit]
    for d in days:
        try:
            res = await gh.fetch(pg, gh.patch_url(tpl, d, d + timedelta(days=1)))
        except Exception as e:
            print("hiba", city, d, e, file=sys.stderr)
            continue
        for h in nightly.values():
            h.pop(d.isoformat(), None)
        for r in res:
            nightly.setdefault(r["name"], {})[d.isoformat()] = r["price"]
        await pg.wait_for_timeout(random.randint(1500, 4000))
    cutoff = start.isoformat()
    for h in nightly.values():
        for k in [k for k in h if k < cutoff]:
            del h[k]
    save(f"nightly_{city}.json", nightly)

    # 2) 3-7 éjszakás kombinációk kiszámolása
    limit = CFG["max_price_per_night"]
    cands = {}
    for hotel, prices in nightly.items():
        for d in days:
            for n in range(CFG["min_nights"], CFG["max_nights"] + 1):
                ks = [(d + timedelta(days=i)).isoformat() for i in range(n)]
                if all(k in prices for k in ks):
                    avg = sum(prices[k] for k in ks) / n
                    if avg < limit * CFG.get("precheck_margin", 1.1):
                        c = cands.setdefault((d, n), [avg, []])
                        c[0] = min(c[0], avg)
                        c[1].append(hotel)

    # 3) ellenőrzés a valódi több éjszakás lekérdezéssel
    alerted = load("alerted.json", {})
    hits = []
    fresh = [(k, v) for k, v in cands.items()
             if any(f"{city}|{h}|{k[0]}|{k[1]}" not in alerted for h in v[1])]
    fresh.sort(key=lambda kv: kv[1][0])
    print(f"{city}: {len(cands)} jelölt, {len(fresh)} új, ellenőrzök {min(len(fresh), CFG['verify_limit'])}-t")
    for (d, n), _ in fresh[:CFG["verify_limit"]]:
        co = d + timedelta(days=n)
        url = gh.patch_url(tpl, d, co)
        try:
            res = await gh.fetch(pg, url)
        except Exception as e:
            print("hiba", e, file=sys.stderr)
            continue
        for r in res:
            if r["price"] < limit:
                key = f"{city}|{r['name']}|{d}|{n}"
                if key in alerted and alerted[key] <= r["price"]:
                    continue
                alerted[key] = r["price"]
                hits.append({"city": city, "hotel": r["name"], "checkin": d.isoformat(), "checkout": co.isoformat(),
                             "nights": n, "price": r["price"], "url": url})
        await pg.wait_for_timeout(random.randint(1500, 4000))
    save("alerted.json", {k: v for k, v in alerted.items() if k.split("|")[2] >= today.isoformat()})
    return hits


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--city")
    ap.add_argument("--days", type=int)
    ap.add_argument("--no-notify", action="store_true")
    a = ap.parse_args()
    cities = [a.city] if a.city else CFG["cities"]
    hits = []
    async with async_playwright() as p:
        b = await p.chromium.launch()
        pg = await (await b.new_context(locale="en-US", viewport={"width": 1280, "height": 900})).new_page()
        for c in cities:
            try:
                hits += await run_city(pg, c, a.days)
            except Exception as e:
                print("város hiba", c, e, file=sys.stderr)
        await b.close()
    hits.sort(key=lambda h: h["price"])
    best = {}
    for h in hits:
        best.setdefault((h["city"], h["hotel"]), h)
    hits = list(best.values())
    if hits and not a.no_notify:
        notify(hits[:30])
    elif hits:
        print("\n".join(str(h) for h in hits[:30]))
    else:
        print("nincs új találat")


if __name__ == "__main__":
    asyncio.run(main())
