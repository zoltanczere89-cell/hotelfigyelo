"""Hotelár-figyelő. Futtatás: python monitor.py [--city Budapest] [--days 5]"""
import argparse, asyncio, json, os, random, smtplib, ssl, sys, urllib.request
from datetime import date, timedelta
from email.message import EmailMessage
from pathlib import Path
from playwright.async_api import async_playwright
import flight, gh

ROOT = Path(__file__).parent
CFG = json.loads((ROOT / "config.json").read_text())
STATE = ROOT / "state"
STATE.mkdir(exist_ok=True)
(ROOT / "debug").mkdir(exist_ok=True)


def load(city, name, default):
    f = STATE / city / name
    return json.loads(f.read_text()) if f.exists() else default


def save(city, name, data):
    (STATE / city).mkdir(parents=True, exist_ok=True)
    (STATE / city / name).write_text(json.dumps(data, ensure_ascii=False, indent=1))


def baseline(prices):
    v = sorted(prices.values())
    return v[len(v) // 2] if len(v) >= 5 else None


def send(title, body, click=None):
    topic = os.environ.get("NTFY_TOPIC")
    if topic:
        h = {"Title": title}
        if click:
            h["Click"] = click
        urllib.request.urlopen(urllib.request.Request(f"https://ntfy.sh/{topic}", data=body.encode(), headers=h), timeout=30)
    user, pw = os.environ.get("GMAIL_USER"), os.environ.get("GMAIL_APP_PASSWORD")
    if user and pw:
        msg = EmailMessage()
        msg["Subject"], msg["From"], msg["To"] = title, user, os.environ.get("MAIL_TO") or user
        msg.set_content(body)
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context()) as s:
            s.login(user, pw)
            s.send_message(msg)
    print(title + "\n" + body)


def _fl(i):
    f = i["flight"]
    if f.get("price"):
        total = i["price"] * i["nights"] + f["price"]
        return (f"\n  repülő: {f['org']} → {f['airport']} ({f['km']} km), {f['airline']}, {f['price']:,} Ft oda-vissza 4 főre"
                f"\n  ÖSSZESEN: {total:,} Ft").replace(",", " ")
    return f", repülő: {'/'.join(f['from'])} → {f['airport']} ({f['km']} km)"


def notify(items):
    lines = [f"{i['hotel']}{' ' + '★' * i['stars'] if i.get('stars') else ''} ({i['city']}): {i['checkin']} → {i['checkout']}, {i['nights']} éj, "
             f"{i['price']:,} Ft/éj".replace(",", " ") + (f" (-{i['discount']}%)" if i.get("discount") else "")
             + (_fl(i) if i.get("flight") else "")
             for i in items]
    title = f"Hotel akcio: {len(items)} talalat"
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
        msg.set_content("\n\n".join(f"{l}\nHotel: {i['url']}" + "".join(
            f"\nRepülő {o}: {u}" for o, u in (i.get("flight") or {}).get("links", {}).items())
            for l, i in zip(lines, items)))
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context()) as s:
            s.login(user, pw)
            s.send_message(msg)
    print(title + "\n" + body)


async def run_city(pg, city, days_limit=None):
    today = date.today()
    start = today + timedelta(days=CFG["window_start_days"])
    end = today + timedelta(days=CFG["window_end_days"])
    tpl = load(city, "template.json", None)
    if not tpl:
        for i in range(4):
            try:
                tpl = await gh.build_template(pg, city, CFG["adults"], CFG["child_ages"], start,
                                              start + timedelta(days=1), CFG.get("min_rating", ""))
                break
            except Exception as e:
                print("sablon hiba, újra", city, i, e, file=sys.stderr)
                await pg.wait_for_timeout(5000)
                pg = await (await pg.context.browser.new_context(locale="en-US", viewport={"width": 1280, "height": 900})).new_page()
                pg.set_default_timeout(60000)
        else:
            raise RuntimeError("sablon nem készült el")
        save(city, "template.json", tpl)

    # 1) 1 éjszakás árak minden napra
    nightly = load(city, "nightly.json", {})  # hotel -> {date: price}
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    if days_limit:
        days = days[:days_limit]
    got = 0
    for d in days:
        try:
            res = await gh.fetch(pg, gh.patch_url(tpl, d, d + timedelta(days=1)), CFG.get("pages", 1))
        except Exception as e:
            print("hiba", city, d, e, file=sys.stderr)
            continue
        for h in nightly.values():
            h.pop(d.isoformat(), None)
        got += bool(res)
        for r in res:
            nightly.setdefault(r["name"], {})[d.isoformat()] = r["price"]
        await pg.wait_for_timeout(random.randint(1500, 4000))
    if not got and not nightly:
        raise RuntimeError("egy dátumra sem jött ár")
    if not got:
        print(city, "ma nem jött ár, kihagyom")
        return []
    cutoff = start.isoformat()
    for h in nightly.values():
        for k in [k for k in h if k < cutoff]:
            del h[k]
    save(city, "nightly.json", nightly)

    # 2) 3-7 éjszakás kombinációk kiszámolása
    limit = CFG["max_price_per_night"]
    disc = 1 - CFG.get("min_discount", 0)
    base = {h: baseline(p) for h, p in nightly.items()}
    cands = {}
    for hotel, prices in nightly.items():
        if disc < 1 and not base[hotel]:
            continue
        cap = min(limit, base[hotel] * disc) if disc < 1 else limit
        for d in days:
            for n in range(CFG["min_nights"], CFG["max_nights"] + 1):
                ks = [(d + timedelta(days=i)).isoformat() for i in range(n)]
                if all(k in prices for k in ks):
                    avg = sum(prices[k] for k in ks) / n
                    if avg < cap * CFG.get("precheck_margin", 1.1):
                        c = cands.setdefault((d, n), [avg, []])
                        c[0] = min(c[0], avg)
                        c[1].append(hotel)

    # 3) ellenőrzés a valódi több éjszakás lekérdezéssel
    alerted = load(city, "alerted.json", {})
    geo = load(city, "geo.json", {})
    fly = city in CFG.get("fly_cities", [])
    flight.load_cache(load(city, "flights.json", {}))
    if fly:
        # SerpApi havi keret (config: serp_monthly) szétosztva a repülős városok között, forgatva a napok között.
        fc = CFG["fly_cities"]
        per_day = CFG.get("serp_monthly", 250) * 0.8 / 30
        per_city = per_day / len(fc)
        i = fc.index(city)
        doy = date.today().timetuple().tm_yday
        flight.BUDGET["left"] = int(per_city) + (1 if (doy + i) % len(fc) < round((per_city % 1) * len(fc)) else 0)
    hits = []
    fresh = [(k, v) for k, v in cands.items()
             if any(f"{city}|{h}|{k[0]}|{k[1]}" not in alerted for h in v[1])]
    fresh.sort(key=lambda kv: kv[1][0])
    print(f"{city}: {len(cands)} jelölt, {len(fresh)} új, ellenőrzök {min(len(fresh), CFG['verify_limit'])}-t")
    for (d, n), _ in fresh[:CFG["verify_limit"]]:
        co = d + timedelta(days=n)
        url = gh.patch_url(tpl, d, co)
        try:
            res = await gh.fetch(pg, url, CFG.get("pages", 1))
        except Exception as e:
            print("hiba", e, file=sys.stderr)
            continue
        for r in res:
            b = base.get(r["name"])
            if disc < 1 and not b:
                continue
            if r["price"] < limit and (disc == 1 or r["price"] <= b * disc):
                # ellenőrzés a hotel saját oldalán: a lista ára néha hibás (pl. 2026-12-07)
                dp = await gh.detail_price(pg, gh.with_ts(r.get("link"), url)) if r.get("link") else None
                if dp is None or dp > r["price"] * 1.15:
                    print("árellenőrzés elbukott", r["name"], d, n, r["price"], "->", dp)
                    continue
                key = f"{city}|{r['name']}|{d}|{n}"
                if key in alerted and alerted[key] <= r["price"]:
                    continue
                fl = None
                if fly:
                    if r["name"] not in geo:
                        g = await flight.locate(pg, r["name"], city)
                        geo[r["name"]] = flight.airports_near(*g)[:3] if g else None
                        save(city, "geo.json", geo)
                    near = geo[r["name"]]
                    if not near:
                        continue
                    km, code, ap = near[0]
                    fl = {"airport": code, "km": km, "from": ap["from"],
                          "links": {o: flight.link(o, code, d, co) for o in ap["from"]}}
                    if os.environ.get("SERPAPI_KEY"):
                        offers, unknown = [], False
                        for o in ap["from"]:
                            try:
                                p = flight.price(o, code, d, co)
                            except Exception as e:
                                print("repülő ár hiba", o, code, e, file=sys.stderr)
                                p, unknown = None, True
                            if p:
                                offers.append((p[0], o, p[1]))
                        save(city, "flights.json", flight._CACHE)
                        if not offers and not unknown:
                            continue  # biztosan nincs közvetlen járat ezekre a napokra
                        if offers:
                            fl["price"], fl["org"], fl["airline"] = min(offers)
                alerted[key] = r["price"]
                hits.append({"city": city, "hotel": r["name"], "checkin": d.isoformat(), "checkout": co.isoformat(),
                             "nights": n, "price": r["price"], "url": gh.with_ts(r.get("link"), url),
                             "discount": round(100 * (1 - r["price"] / b)) if b else None, "median": b, "stars": r.get("stars"), "flight": fl})
        await pg.wait_for_timeout(random.randint(1500, 4000))
    save(city, "alerted.json", {k: v for k, v in alerted.items() if k.split("|")[2] >= today.isoformat()})
    return hits


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--city")
    ap.add_argument("--days", type=int)
    ap.add_argument("--no-notify", action="store_true")
    ap.add_argument("--hits-out")
    ap.add_argument("--notify-from")
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()
    if a.list:
        print(json.dumps(CFG["cities"], ensure_ascii=False))
        return
    if a.notify_from:
        files = list(Path(a.notify_from).glob("**/*.json"))
        hits = [h for f in files for h in json.loads(f.read_text())]
        done = {f.stem for f in files}
        finish(hits, False, len(done), [c for c in CFG["cities"] if c not in done])
        return
    cities = [a.city] if a.city else CFG["cities"]
    hits = []
    async with async_playwright() as p:
        b = await p.chromium.launch()
        pg = await (await b.new_context(locale="en-US", viewport={"width": 1280, "height": 900})).new_page()
        pg.set_default_timeout(60000)
        failed = []
        for c in cities:
            try:
                hits += await run_city(pg, c, a.days)
            except Exception as e:
                failed.append(c)
                print("város hiba", c, e, file=sys.stderr)
        await b.close()
    if a.hits_out:
        if failed:
            sys.exit(1)
        Path(a.hits_out).parent.mkdir(parents=True, exist_ok=True)
        Path(a.hits_out).write_text(json.dumps(hits, ensure_ascii=False))
        return
    finish(hits, a.no_notify)


def write_feed(hits, path=Path("deals.json")):
    """Az app akciólistája: a régi, még érvényes akciók + a mai újak. Nyilvános, csak hotel- és árinfó."""
    today = date.today().isoformat()
    old = json.loads(path.read_text()) if path.exists() else []
    new = []
    for h in hits:
        f = h.get("flight") or {}
        new.append({"hotel": h["hotel"], "stars": h.get("stars"), "place": h["city"], "checkin": h["checkin"], "nights": h["nights"],
                    "perNight": h["price"], "median": h.get("median") or h["price"], "link": h["url"],
                    "flight": f.get("price"), "airline": f.get("airline"), "airport": f.get("airport"),
                    "total": h["price"] * h["nights"] + f["price"] if f.get("price") else None,
                    "found": today})
    keep = {(d["hotel"], d["checkin"]): d for d in old if d["checkin"] > today}
    keep.update({(d["hotel"], d["checkin"]): d for d in new})
    feed = sorted(keep.values(), key=lambda d: d["perNight"])[:150]
    path.write_text(json.dumps(feed, ensure_ascii=False, indent=1))


def finish(hits, no_notify, done=None, failed=()):
    hits.sort(key=lambda h: (-(h.get("stars") or 0), h["price"]))
    best = {}
    for h in hits:
        best.setdefault((h["city"], h["hotel"]), h)
    hits = list(best.values())
    write_feed(hits)
    if hits and not no_notify:
        notify(hits[:30])
    elif hits:
        print("\n".join(str(h) for h in hits[:30]))
    elif not no_notify:
        body = f"Ma nincs új ajánlat. Átnézve: {done}/{len(CFG['cities'])} hely."
        if failed:
            body += "\nNem sikerült: " + ", ".join(failed)
        send("Hotel: ma nincs talalat", body)
    else:
        print("nincs új találat")


if __name__ == "__main__":
    asyncio.run(main())
