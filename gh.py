"""Google Hotels lekérdezés Playwrighttal."""
import base64, re, urllib.parse
from datetime import date
from playwright.async_api import Page

BASE = "https://www.google.com/travel/search?q={q}&hl=en&gl=hu&curr=HUF"
NOT_HOTEL = re.compile(r"\b(apartments?|apartman\w*|apts?|aparthotel|villas?|studios?|rooms|guest ?house|house|home|hostel|b&b|bnb|residences?|flats?|cottage|chalet|camping|pension|vendégház|panzió)\b", re.I)
PRICE = re.compile(r"^([\d\s  ,]+)\s*HUF$")


def _varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _date_msg(d: date):
    body = b"\x08" + _varint(d.year) + b"\x10" + _varint(d.month) + b"\x18" + _varint(d.day)
    return body


def _date_block(ci: date, co: date):
    a, b = _date_msg(ci), _date_msg(co)
    return b"\x0a" + bytes([len(a)]) + a + b"\x12" + bytes([len(b)]) + b + b"\x18" + _varint((co - ci).days)


_BLOCK = re.compile(rb"\x0a\x07\x08..\x10.\x18.\x12\x07\x08..\x10.\x18.\x18.", re.S)


def patch_url(url: str, ci: date, co: date) -> str:
    """A sablon URL ts paraméterében kicseréli a dátumokat."""
    p = urllib.parse.urlparse(url)
    q = dict(urllib.parse.parse_qsl(p.query))
    raw = base64.urlsafe_b64decode(q["ts"] + "=" * (-len(q["ts"]) % 4))
    raw = re.sub(rb"\x3a\x03[A-Z]{3}", b"\x3a\x03HUF", raw)  # pénznem mindig forint
    new, n = _BLOCK.subn(lambda m: _date_block(ci, co), raw, count=1)
    if n != 1:
        raise ValueError("ts dátum blokk nem található")
    # a szülő üzenet hossza nem változik, mert a dátumblokk hossza fix
    q["ts"] = base64.urlsafe_b64encode(new).decode().rstrip("=")
    q.pop("ved", None)
    return urllib.parse.urlunparse(p._replace(query=urllib.parse.urlencode(q)))


def with_ts(link: str, url: str) -> str:
    """A hotel linkre ráteszi a keresés ts-ét (létszám, gyerekkor, dátum)."""
    if not link:
        return url
    lp, up = urllib.parse.urlparse(link), urllib.parse.urlparse(url)
    lq = dict(urllib.parse.parse_qsl(lp.query))
    lq["ts"] = dict(urllib.parse.parse_qsl(up.query))["ts"]
    lq.pop("ved", None)
    return urllib.parse.urlunparse(lp._replace(query=urllib.parse.urlencode(lq)))


async def _load(pg: Page, url: str, tries=4):
    for i in range(tries):
        await pg.goto(url, wait_until="networkidle")
        if "consent.google" in pg.url:
            await pg.get_by_role("button", name="Reject all").first.click()
            await pg.wait_for_load_state("networkidle")
        if await pg.get_by_placeholder("Check-in").count():
            return
        await pg.wait_for_timeout(5000 * (i + 1))
    raise RuntimeError("Google oldal nem töltött be")


def _visible(pg, text):
    return pg.locator("button:visible", has_text=re.compile(rf"^\s*{text}\s*$"))


async def build_template(pg: Page, city: str, adults: int, child_ages: list[int], ci: date, co: date, min_rating: str = "") -> str:
    """Egyszer végigkattintja a szűrőket, és visszaadja a beállított URL-t."""
    await _load(pg, BASE.format(q=urllib.parse.quote(f"hotels in {city}")))
    # dátum
    await pg.get_by_placeholder("Check-in").first.click()
    await pg.wait_for_timeout(700)
    a = pg.get_by_placeholder("Check-in").last
    await a.fill(ci.strftime("%b %-d, %Y")); await a.press("Enter")
    b = pg.get_by_placeholder("Check-out").last
    await b.fill(co.strftime("%b %-d, %Y")); await b.press("Enter")
    await pg.wait_for_timeout(500)
    await _visible(pg, "Done").first.click()
    await pg.wait_for_load_state("networkidle")
    # vendégek
    await pg.get_by_role("button", name=re.compile("Number of travelers")).first.click()
    await pg.wait_for_timeout(800)
    cur = int(re.search(r"(\d+)", await pg.locator("[role=dialog]:visible").last.inner_text()).group(1))
    for _ in range(adults - cur):
        await pg.get_by_role("button", name="Add adult").click()
    for _ in range(cur - adults):
        await pg.get_by_role("button", name="Remove adult").click()
    for n in range(1, len(child_ages) + 1):
        want = pg.locator(f"[role=listbox][aria-label='Age of child {n}']:visible")
        for _ in range(5):
            if await want.count():
                break
            await pg.get_by_role("button", name="Add child").click()
            await pg.wait_for_timeout(1000)
    for i, age in enumerate(child_ages, 1):
        lb = pg.locator(f"[role=listbox][aria-label='Age of child {i}']:visible").first
        try:
            await lb.wait_for(state="visible", timeout=20000)
        except Exception:
            await pg.screenshot(path=f"debug/{city}.png", full_page=True)
            raise
        await lb.click()
        await pg.wait_for_timeout(400)
        await pg.locator("[role=option]:visible", has_text=re.compile(rf"^\s*{age}\s*$")).first.click()
        await pg.wait_for_timeout(1200)
    await pg.locator("[role=dialog]:visible button:visible", has_text=re.compile(r"^\s*Done\s*$")).first.click()
    await pg.wait_for_load_state("networkidle")
    # 4-5 csillag
    chip = pg.locator("button:visible", has_text="4- or 5-star")
    if await chip.count():
        await chip.first.click()
    else:
        await pg.get_by_role("button", name=re.compile("^Hotel class")).first.click()
        await pg.wait_for_timeout(600)
        for n in ("4-star", "5-star"):
            await pg.get_by_role("checkbox", name=re.compile(n)).first.check()
        await pg.keyboard.press("Escape")
    await pg.wait_for_load_state("networkidle")
    # vendégértékelés
    if min_rating:
        await pg.get_by_role("button", name=re.compile("^Guest rating")).first.click()
        await pg.wait_for_timeout(600)
        await pg.get_by_role("radio", name=re.compile(re.escape(min_rating))).first.click()
        await pg.wait_for_load_state("networkidle")
        await pg.keyboard.press("Escape")
        await pg.wait_for_timeout(600)
    # legolcsóbb elöl
    await pg.get_by_role("button", name=re.compile("^Sort by")).first.click()
    await pg.wait_for_timeout(600)
    await pg.get_by_role("radio", name=re.compile("Lowest price")).first.click()
    await pg.wait_for_load_state("networkidle")
    await pg.wait_for_timeout(1500)
    if "ts=" not in pg.url:
        raise RuntimeError("nincs ts a URL-ben")
    return pg.url


NOT_MATCH = re.compile(r"Places that don.t exactly match", re.I)
STAR = re.compile(r"^(\d)-star hotel$")


def _parse(txt):
    m = re.search(r"\d[\d,.K]* results\n", txt)
    body = txt[m.end():] if m else txt
    cut = NOT_MATCH.search(body)  # alatta a Google nem a szűrőnek megfelelő helyeket mutat
    if cut:
        body = body[:cut.start()]
    lines = [l.strip() for l in body.split("\n")]
    out = []
    for i, l in enumerate(lines):
        pm = PRICE.match(l)
        if not (pm and i > 0 and lines[i - 1] and lines[i - 1] != "VACATION RENTAL" and not NOT_HOTEL.search(lines[i - 1])):
            continue
        stars = None
        for nxt in lines[i + 1:i + 40]:
            if nxt == "View prices" or PRICE.match(nxt):
                break
            sm = STAR.match(nxt)
            if sm:
                stars = int(sm.group(1))
                break
        if stars and stars >= 4:  # csak igazi, legalább 4 csillagos hotel
            out.append({"name": lines[i - 1], "price": int(re.sub(r"\D", "", pm.group(1))), "stars": stars})
    return out


async def _text(pg):
    return await pg.inner_text("main") if await pg.locator("main").count() else await pg.inner_text("body")


async def fetch(pg: Page, url: str, pages: int = 1) -> list[dict]:
    """Betölti az URL-t, és lapozva visszaadja a hoteleket és az éjszakánkénti árat."""
    await _load(pg, url)
    await pg.wait_for_timeout(1500)
    seen = {}
    for p in range(pages):
        txt = await _text(pg)
        links = dict(await pg.evaluate("""() => [...document.querySelectorAll('a[aria-label^="View prices for "]')]
            .map(a => [a.getAttribute('aria-label').slice(16), a.href])"""))
        for r in _parse(txt):
            r["link"] = links.get(r["name"])
            seen.setdefault(r["name"], r)
        if p == pages - 1:
            break
        nxt = pg.locator("button:visible", has_text=re.compile(r"^\s*Next\s*$"))
        if not await nxt.count():
            break
        mark = re.search(r"Showing results [\d,]+ - [\d,]+", txt)
        await nxt.first.click()
        for _ in range(20):
            await pg.wait_for_timeout(500)
            m2 = re.search(r"Showing results [\d,]+ - [\d,]+", await _text(pg))
            if m2 and (not mark or m2.group(0) != mark.group(0)):
                break
        await pg.wait_for_timeout(800)
    return list(seen.values())


DETAIL_PRICE = re.compile(r"HUF\s*([\d,  ]+\d)|(\d[\d  ,]*\d)\s*HUF")


async def detail_price(pg: Page, link: str) -> int | None:
    """A hotel saját Google oldaláról a legolcsóbb éjszakai ár (ugyanaz, amit a user lát)."""
    try:
        await _load(pg, link)
        await pg.wait_for_timeout(3000)
        txt = await pg.inner_text("body")
    except Exception:
        return None
    i = txt.find("Back to list of all results")
    if i < 0:
        return None
    body = txt[i:]
    for stop in ("Track this hotel", "Similar hotels", "Reviews\nReviews"):
        j = body.find(stop)
        if j > 0:
            body = body[:j]
    vals = [int(re.sub(r"\D", "", a or b)) for a, b in DETAIL_PRICE.findall(body)]
    vals = [v for v in vals if v > 1000]
    return min(vals) if vals else None
