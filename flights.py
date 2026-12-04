"""Közvetlen repülőjárat ár Google Flightsról (oda-vissza, összes utasra)."""
import base64, re

FL = "https://www.google.com/travel/flights?tfs={t}&hl=en&gl=hu&curr=HUF"
PRICE = re.compile(r"([\d\s  ,]{3,})\s*HUF")


def _v(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _f(num, val):
    if isinstance(val, int):
        return _v(num << 3) + _v(val)
    if isinstance(val, str):
        val = val.encode()
    return _v(num << 3 | 2) + _v(len(val)) + val


def _leg(day, a, b):
    return _f(2, day) + _f(5, 0) + _f(13, _f(1, 1) + _f(2, a)) + _f(14, _f(1, 1) + _f(2, b))


def url(org, dst, ci, co, adults=2, children=2):
    t = _f(3, _leg(ci.isoformat(), org, dst)) + _f(3, _leg(co.isoformat(), dst, org))
    for p in [1] * adults + [2] * children:
        t += _f(8, p)
    t += _f(9, 1) + _f(19, 1)
    return FL.format(t=base64.urlsafe_b64encode(t).decode().rstrip("="))


async def cheapest(pg, org, dst, ci, co, adults=2, children=2):
    """(ár, légitársaság, url) vagy None, ha nincs közvetlen járat."""
    u = url(org, dst, ci, co, adults, children)
    await pg.goto(u, wait_until="networkidle")
    if "consent.google" in pg.url:
        await pg.get_by_role("button", name="Reject all").first.click()
        await pg.wait_for_load_state("networkidle")
    await pg.wait_for_timeout(2500)
    items = await pg.evaluate("""() => [...document.querySelectorAll('li')].map(li => li.innerText)""")
    best = None
    for t in items:
        if "Nonstop" not in t:
            continue
        m = PRICE.search(t)
        if not m:
            continue
        p = int(re.sub(r"\\D", "", m.group(1)))
        lines = [l for l in t.split("\n") if l.strip()]
        air = next((l for l in lines if re.search(r"[A-Za-z]", l) and not re.search(r"AM|PM|hr|min|Nonstop|HUF|CO2|emissions|round trip|kg", l)), "")
        if not best or p < best[0]:
            best = (p, air, u)
    return best


if __name__ == "__main__":
    import asyncio
    from datetime import date
    from playwright.async_api import async_playwright

    async def _t():
        async with async_playwright() as p:
            b = await p.chromium.launch()
            pg = await (await b.new_context(locale="en-US")).new_page()
            for o, d in [("BUD", "BCN"), ("BUD", "CFU"), ("DEB", "BCN"), ("BUD", "LIS")]:
                r = await cheapest(pg, o, d, date(2027, 1, 15), date(2027, 1, 19))
                t = await pg.inner_text("body")
                print(o, d, r, t[t.find("Search results"):][:300].replace("\n", " | "))
    asyncio.run(_t())
