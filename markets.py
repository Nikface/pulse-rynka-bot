"""Рыночные данные: акции Мосбиржи, криптовалюты, драгоценные металлы."""

import ssl
import time
from datetime import datetime, timedelta

import aiohttp

import moex

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE

CRYPTO_URL = "https://api.coingecko.com/api/v3/coins/markets"
METALS_URL = "https://www.cbr.ru/scripts/xml_metall.asp"

METALS = {
    "1": ("XAU", "Золото", "₽/г"),
    "2": ("XAG", "Серебро", "₽/г"),
    "3": ("XPT", "Платина", "₽/г"),
    "4": ("XPD", "Палладий", "₽/г"),
}

CACHE_TTL = 120
_cache: dict[str, tuple[float, list]] = {}


class Asset:
    __slots__ = ("ticker", "name", "price", "change", "volume", "market", "unit")

    def __init__(
        self,
        ticker: str,
        name: str,
        price: float | None,
        change: float | None,
        volume: float = 0.0,
        market: str = "stock",
        unit: str = "₽",
    ):
        self.ticker = ticker
        self.name = name
        self.price = price
        self.change = change
        self.volume = volume
        self.market = market
        self.unit = unit

    def __repr__(self) -> str:
        return f"Asset({self.market}:{self.ticker}, {self.price}, {self.change})"

    @property
    def last(self) -> float | None:
        return self.price

    @property
    def value(self) -> float:
        return self.volume


def _cached(key: str, factory):
    now = time.time()
    hit = _cache.get(key)
    if hit and now - hit[0] < CACHE_TTL:
        return hit[1]
    return None


def _store(key: str, value):
    _cache[key] = (time.time(), value)
    return value


async def fetch_stocks(session: aiohttp.ClientSession) -> list[Asset]:
    cached = _cached("stock", None)
    if cached is not None:
        return cached
    quotes = await moex.fetch_quotes(session)
    assets = [
        Asset(q.ticker, q.name, q.last, q.change, q.value, "stock", "₽")
        for q in quotes
    ]
    return _store("stock", assets)


async def fetch_crypto(session: aiohttp.ClientSession, limit: int = 100) -> list[Asset]:
    cached = _cached("crypto", None)
    if cached is not None:
        return cached
    params = {
        "vs_currency": "usd",
        "order": "market_cap_desc",
        "per_page": str(limit),
        "page": "1",
        "price_change_percentage": "24h",
        "sparkline": "false",
    }
    async with session.get(
        CRYPTO_URL, params=params, ssl=CTX, timeout=aiohttp.ClientTimeout(total=25)
    ) as r:
        if r.status != 200:
            return []
        data = await r.json(content_type=None)
    assets: list[Asset] = []
    for row in data:
        symbol = (row.get("symbol") or "").upper()
        if not symbol:
            continue
        assets.append(
            Asset(
                symbol,
                row.get("name") or symbol,
                row.get("current_price"),
                row.get("price_change_percentage_24h"),
                float(row.get("total_volume") or 0),
                "crypto",
                "$",
            )
        )
    return _store("crypto", assets)


def _parse_metals(xml_text: str) -> list[Asset]:
    from xml.etree import ElementTree as ET

    root = ET.fromstring(xml_text)
    by_date: dict[str, dict[str, float]] = {}
    for rec in root.findall("Record"):
        code = rec.get("Code")
        date = rec.get("Date")
        buy = rec.findtext("Buy")
        if not code or not date or not buy:
            continue
        try:
            price = float(buy.replace(",", "."))
        except ValueError:
            continue
        by_date.setdefault(date, {})[code] = price

    dates = sorted(by_date, key=lambda d: datetime.strptime(d, "%d.%m.%Y"))
    if not dates:
        return []
    last = by_date[dates[-1]]
    prev = by_date[dates[-2]] if len(dates) > 1 else {}

    assets: list[Asset] = []
    for code, (ticker, name, unit) in METALS.items():
        price = last.get(code)
        if price is None:
            continue
        base = prev.get(code)
        change = ((price - base) / base * 100) if base else None
        assets.append(Asset(ticker, name, price, change, 0.0, "metal", unit))
    return assets


async def fetch_metals(session: aiohttp.ClientSession) -> list[Asset]:
    cached = _cached("metal", None)
    if cached is not None:
        return cached
    today = datetime.now()
    start = today - timedelta(days=5)
    params = {
        "date_req1": start.strftime("%d.%m.%Y"),
        "date_req2": today.strftime("%d.%m.%Y"),
    }
    async with session.get(
        METALS_URL, params=params, ssl=CTX, timeout=aiohttp.ClientTimeout(total=25)
    ) as r:
        if r.status != 200:
            return []
        raw = await r.read()
    try:
        text = raw.decode("cp1251")
    except UnicodeDecodeError:
        text = raw.decode("utf-8", "ignore")
    try:
        assets = _parse_metals(text)
    except Exception:
        return []
    if not assets:
        return []
    return _store("metal", assets)


async def fetch_market(session: aiohttp.ClientSession, market: str) -> list[Asset]:
    if market == "crypto":
        return await fetch_crypto(session)
    if market == "metal":
        return await fetch_metals(session)
    return await fetch_stocks(session)


async def fetch_all(session: aiohttp.ClientSession) -> list[Asset]:
    out: list[Asset] = []
    for market in ("stock", "crypto", "metal"):
        try:
            out.extend(await fetch_market(session, market))
        except Exception:
            continue
    return out


def movers(assets: list[Asset], direction: str, threshold: float, limit: int) -> list[Asset]:
    if direction == "down":
        picked = [a for a in assets if a.change is not None and a.change <= -abs(threshold)]
        picked.sort(key=lambda a: a.change)
    else:
        picked = [a for a in assets if a.change is not None and a.change >= abs(threshold)]
        picked.sort(key=lambda a: -a.change)
    return picked[:limit]


def by_volume(assets: list[Asset], limit: int) -> list[Asset]:
    return sorted(assets, key=lambda a: -(a.volume or 0))[:limit]


def find(assets: list[Asset], ticker: str) -> Asset | None:
    ticker = (ticker or "").strip().upper()
    for a in assets:
        if a.ticker == ticker:
            return a
    return None


def search(assets: list[Asset], query: str, limit: int = 6) -> list[Asset]:
    q = (query or "").strip().upper()
    if not q:
        return []
    exact = [a for a in assets if a.ticker == q]
    if exact:
        return exact[:1]
    pref = [a for a in assets if a.ticker.startswith(q)]
    by_name = [a for a in assets if q in (a.name or "").upper()]
    out: list[Asset] = []
    seen: set[str] = set()
    for a in exact + pref + by_name:
        if a.ticker in seen:
            continue
        seen.add(a.ticker)
        out.append(a)
    return out[:limit]


def fmt_change(pct: float | None) -> str:
    if pct is None:
        return "—"
    sign = "+" if pct > 0 else ""
    return f"{sign}{pct:.2f}%"


def fmt_price(a: Asset) -> str:
    if a.price is None:
        return "—"
    if a.market == "crypto":
        if a.price >= 1:
            return f"{a.price:,.2f} $".replace(",", " ")
        return f"{a.price:.6f} $"
    return f"{a.price:,.2f} {a.unit}".replace(",", " ")


def fmt_asset(a: Asset) -> str:
    arrow = "🔺" if (a.change or 0) > 0 else "🔻"
    return f"{arrow} {a.ticker}  {fmt_change(a.change)}  ·  {fmt_price(a)}  ·  {a.name}"


MARKET_NAMES = {
    "stock": "Акции Мосбиржи",
    "crypto": "Криптовалюты",
    "metal": "Драгоценные металлы",
    "all": "Весь рынок",
}
