"""Котировки Московской биржи через публичный ISS API (без ключей)."""

import ssl

import aiohttp

ISS = "https://iss.moex.com/iss"
BOARD = "TQBR"  # акции, основной режим

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE


class Quote:
    __slots__ = ("ticker", "name", "last", "change", "value")

    def __init__(self, ticker: str, name: str, last: float | None, change: float | None, value: float):
        self.ticker = ticker
        self.name = name
        self.last = last
        self.change = change
        self.value = value

    def __repr__(self) -> str:
        return f"Quote({self.ticker}, {self.last}, {self.change})"


async def fetch_quotes(session: aiohttp.ClientSession) -> list[Quote]:
    url = (
        f"{ISS}/engines/stock/markets/shares/boards/{BOARD}/securities.json"
        "?iss.meta=off&iss.only=securities,marketdata"
    )
    async with session.get(url, ssl=CTX, timeout=aiohttp.ClientTimeout(total=25)) as r:
        data = await r.json(content_type=None)

    sec_rows = data["securities"]["data"]
    sec_cols = data["securities"]["columns"]
    md_rows = data["marketdata"]["data"]
    md_cols = data["marketdata"]["columns"]

    i_ticker = sec_cols.index("SECID")
    i_name = sec_cols.index("SHORTNAME")
    i_type = sec_cols.index("SECTYPE")

    m_ticker = md_cols.index("SECID")
    i_last = md_cols.index("LAST")
    i_chg = md_cols.index("LASTTOPREVPRICE")
    i_val = md_cols.index("VALTODAY")

    names = {row[i_ticker]: row[i_name] for row in sec_rows}
    stocks = {row[i_ticker] for row in sec_rows if row[i_type] in ("1", "2")}

    quotes: list[Quote] = []
    for row in md_rows:
        ticker = row[m_ticker]
        if ticker not in stocks:
            continue
        last = row[i_last]
        chg = row[i_chg]
        if last is None or chg is None:
            continue
        quotes.append(Quote(ticker, names.get(ticker, ticker), float(last), float(chg), float(row[i_val] or 0)))

    return quotes


def movers(quotes: list[Quote], direction: str, threshold: float, limit: int) -> list[Quote]:
    """direction: 'down' — падение не меньше threshold; 'up' — рост не меньше threshold."""
    if direction == "down":
        picked = [q for q in quotes if q.change <= -abs(threshold)]
        picked.sort(key=lambda q: q.change)
    else:
        picked = [q for q in quotes if q.change >= abs(threshold)]
        picked.sort(key=lambda q: -q.change)
    return picked[:limit]


def by_turnover(quotes: list[Quote], limit: int) -> list[Quote]:
    return sorted(quotes, key=lambda q: -q.value)[:limit]


def find(quotes: list[Quote], ticker: str) -> Quote | None:
    ticker = ticker.strip().upper()
    for q in quotes:
        if q.ticker == ticker:
            return q
    return None


def search(quotes: list[Quote], query: str, limit: int = 6) -> list[Quote]:
    """Ищет по точному тикеру, префиксу тикера и подстроке в названии компании."""
    q = (query or "").strip().upper()
    if not q:
        return []

    exact = [x for x in quotes if x.ticker == q]
    if exact:
        return exact[:1]

    pref = [x for x in quotes if x.ticker.startswith(q)]
    by_name = [x for x in quotes if q in (x.name or "").upper()]

    out: list[Quote] = []
    seen: set[str] = set()
    for x in exact + pref + by_name:
        if x.ticker in seen:
            continue
        seen.add(x.ticker)
        out.append(x)
    return out[:limit]


def fmt_change(pct: float) -> str:
    sign = "+" if pct > 0 else ""
    return f"{sign}{pct:.2f}%"


def fmt_quote(q: Quote) -> str:
    arrow = "🔺" if (q.change or 0) > 0 else "🔻"
    price = f"{q.last:.2f} ₽" if q.last is not None else "—"
    return f"{arrow} {q.ticker}  {fmt_change(q.change)}  ·  {price}  ·  {q.name}"


def fmt_list(quotes: list[Quote], title: str, threshold: float, direction: str) -> str:
    if not quotes:
        word = "упавших" if direction == "down" else "выросших"
        return f"{title}\n\nНет акций, {word} на {abs(threshold):g}% и сильнее за сегодня."
    lines = [f"{title}", ""]
    lines += [fmt_quote(q) for q in quotes]
    lines.append("")
    lines.append("Данные Мосбиржи, режим TQBR. Не инвестиционная рекомендация.")
    return "\n".join(lines)
