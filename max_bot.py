import asyncio
import json
import logging
import os
import ssl
from datetime import datetime, timedelta, timezone

import aiohttp
from aiohttp import web
from dotenv import load_dotenv

import markets
import moex
from monetization import (
    active_user_ids,
    add_alert,
    all_alerts,
    any_active_access,
    count_users,
    count_closed_requests,
    create_order,
    deactivate_alert,
    delete_alert,
    delete_all_alerts,
    expiring_access,
    get_alert,
    get_baselines,
    get_order,
    get_payment,
    get_payment_by_order,
    get_request,
    latest_request_by_user,
    grant_access,
    has_active_access,
    init_alert_hits,
    init_alerts,
    init_db,
    init_payments,
    init_requests,
    list_alerts,
    list_requests,
    list_users,
    mark_access_notified,
    mark_alert_sent,
    mark_hit,
    mark_paid,
    mark_request_answered,
    recent_hits,
    record_trial,
    register_user,
    save_payment,
    save_request,
    set_baselines,
    set_payment_status,
    trial_used,
)

_PLATFORM_PORT = os.getenv("PORT")
load_dotenv(override=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("max_bot.log", encoding="utf-8"),
    ],
)
log = logging.getLogger("max_bot")

API = "https://platform-api2.max.ru"
TOKEN = os.getenv("MAX_BOT_TOKEN", "")
PUBLIC_URL = os.getenv("PUBLIC_URL", "").rstrip("/")
PORT = int(_PLATFORM_PORT or os.getenv("PORT", "8080"))

PRICE_3D = int(os.getenv("PRICE_3D", "99"))
PRICE_7D = int(os.getenv("PRICE_7D", "199"))
PRICE_30D = int(os.getenv("PRICE_30D", "499"))
YOOKASSA_SHOP_ID = os.getenv("YOOKASSA_SHOP_ID", "")
YOOKASSA_SECRET_KEY = os.getenv("YOOKASSA_SECRET_KEY", "")
YOOKASSA_API = "https://api.yookassa.ru/v3"
APP_VERSION = "2026-12-21-users"
ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID", "")

DB = init_db()
init_alerts(DB)
init_requests(DB)
init_alert_hits(DB)
init_payments(DB)

SSL_CTX = ssl.create_default_context()
SSL_CTX.check_hostname = False
SSL_CTX.verify_mode = ssl.CERT_NONE

SESSION: aiohttp.ClientSession | None = None
PENDING: dict[int, dict] = {}
COOLDOWN = timedelta(minutes=60)
MARKET_HIT_COOLDOWN = timedelta(hours=6)

PLANS = {
    "3": ("3 дня", PRICE_3D, 3),
    "7": ("7 дней", PRICE_7D, 7),
    "30": ("30 дней", PRICE_30D, 30),
}
DAYS_BY_PLAN = {"3 дня": 3, "7 дней": 7, "30 дней": 30}

DIRECTIONS = {"down": "падение", "up": "рост"}


def keyboard(rows: list[list[dict]]) -> dict:
    return {"type": "inline_keyboard", "payload": {"buttons": rows}}


def btn(text: str, payload: str) -> dict:
    return {"type": "callback", "text": text, "payload": payload}


def main_menu() -> dict:
    return keyboard([
        [btn("📈 Мониторинг цен", "mon:menu")],
        [btn("Тарифы", "tariffs")],
        [btn("Купить доступ", "buy")],
        [btn("Задать вопрос", "ask")],
    ])


def monitor_menu() -> dict:
    return keyboard([
        [btn("🌍 Рынки", "mkt:menu")],
        [btn("🔻 Падают сегодня", "mon:all:down")],
        [btn("🔺 Растут сегодня", "mon:all:up")],
        [btn("🔔 Мои оповещения", "alert:list")],
        [btn("➕ Добавить оповещение", "alert:add")],
        [btn("Назад", "menu")],
    ])


def market_menu() -> dict:
    return keyboard([
        [btn("💹 Акции Мосбиржи", "mkt:stock")],
        [btn("🪙 Криптовалюты", "mkt:crypto")],
        [btn("🥇 Драгоценные металлы", "mkt:metal")],
        [btn("🌍 Весь рынок", "mkt:all")],
        [btn("Назад", "mon:menu")],
    ])


def threshold_menu(direction: str, market: str = "all") -> dict:
    d = direction
    return keyboard([
        [btn("3%", f"mon:{market}:{d}:3"), btn("5%", f"mon:{market}:{d}:5")],
        [btn("10%", f"mon:{market}:{d}:10"), btn("20%", f"mon:{market}:{d}:20")],
        [btn("Свой процент", f"mon:{market}:{d}:custom")],
        [btn("Назад", "mkt:menu")],
    ])


def pricing_text() -> str:
    return (
        "Тарифы:\n"
        f"• 3 дня — {PRICE_3D} ₽\n"
        f"• 7 дней — {PRICE_7D} ₽\n"
        f"• 30 дней — {PRICE_30D} ₽\n\n"
        "Первый раз — 3 дня бесплатно.\n"
        "Подписка открывает полный список инструментов и оповещения по порогам."
    )


async def api(method: str, path: str, **kw) -> dict | None:
    global SESSION
    if SESSION is None or SESSION.closed:
        SESSION = aiohttp.ClientSession()
    try:
        async with SESSION.request(method, f"{API}{path}", headers={"Authorization": TOKEN}, ssl=SSL_CTX, **kw) as r:
            body = await r.text()
            log.info("API %s %s -> %s %s", method, path, r.status, body[:200])
            if r.status >= 400:
                return None
            try:
                return json.loads(body)
            except Exception:
                return {"raw": body}
    except Exception as e:
        log.error("API error %s %s: %s", method, path, e)
        return None


async def send(chat_id: int, text: str, kb: dict | None = None) -> None:
    payload = {"text": text}
    if kb:
        payload["attachments"] = [kb]
    await api("POST", f"/messages?chat_id={chat_id}", json=payload)


async def get_quotes() -> list[moex.Quote]:
    global SESSION
    if SESSION is None or SESSION.closed:
        SESSION = aiohttp.ClientSession()
    try:
        return await moex.fetch_quotes(SESSION)
    except Exception as e:
        log.error("MOEX error: %s", e)
        return []


async def get_assets(market: str = "all") -> list[markets.Asset]:
    global SESSION
    if SESSION is None or SESSION.closed:
        SESSION = aiohttp.ClientSession()
    try:
        if market == "all":
            return await markets.fetch_all(SESSION)
        return await markets.fetch_market(SESSION, market)
    except Exception as e:
        log.error("market %s error: %s", market, e)
        return []


async def on_start(chat_id: int, user_id: int, name: str | None) -> None:
    register_user(DB, user_id, None, name)
    await send(
        chat_id,
        f"Привет{', ' + name if name else ''}! Это «Пульс Рынка» — мониторинг рынка.\n"
        "Акции Мосбиржи, криптовалюты и драгоценные металлы: смотрите, что падает "
        "или растёт за сутки, и ставьте оповещения по своему порогу.\n\nВыберите действие:",
        main_menu(),
    )


async def on_movers(
    chat_id: int,
    user_id: int,
    direction: str,
    threshold: float,
    page: int = 0,
    market: str = "all",
) -> None:
    assets = await get_assets(market)
    market_name = markets.MARKET_NAMES.get(market, "Рынок")
    if not assets:
        await send(chat_id, "Не удалось получить данные. Попробуйте позже.", monitor_menu())
        return

    paid = any_active_access(DB, user_id)
    limit = 250 if paid else 5
    picked = markets.movers(assets, direction, threshold, limit)
    word = "Упали" if direction == "down" else "Выросли"
    arrow = "🔻" if direction == "down" else "🔺"
    title = f"{arrow} {word} на {abs(threshold):g}% и сильнее · {market_name}"
    if not picked:
        await send(
            chat_id,
            f"{title}\n\nНет инструментов с таким движением за сутки.",
            monitor_menu(),
        )
        return

    per_page = 25 if paid else 5
    total = len(picked)
    start = page * per_page
    chunk = picked[start:start + per_page]

    lines = [title, f"Всего: {total}", ""]
    lines += [markets.fmt_asset(a) for a in chunk]
    if total > start + per_page:
        lines.append("")
        lines.append(f"Показаны {start + 1}–{start + len(chunk)} из {total}")
    if not paid and total >= limit:
        lines.append("\nПолный список — по подписке.")
    lines.append("")
    lines.append("Данные: Мосбиржа, CoinGecko, ЦБ РФ. Не инвестиционная рекомендация.")

    btns = []
    if paid and total > start + per_page:
        btns.append([btn("Дальше", f"monp:{market}:{direction}:{threshold:g}:{page + 1}")])
    btns.append([btn("Назад", "mkt:menu")])
    await send(chat_id, "\n".join(lines), keyboard(btns))


async def on_alert_list(chat_id: int, user_id: int) -> None:
    rows = list_alerts(DB, user_id)
    if not rows:
        await send(chat_id, "Оповещений пока нет. Добавьте первое.", monitor_menu())
        return
    lines = ["🔔 Ваши оповещения:", ""]
    btns = []
    for alert_id, ticker, direction, threshold, kind, price_level, active in rows:
        name = "Любая акция" if ticker == "*" else ticker
        if kind == "price":
            word = "ниже" if direction == "below" else "выше"
            label = f"цена {word} {price_level:.2f}"
        else:
            label = ("падение" if direction == "down" else "рост") + f" на {threshold:g}%"
        if not active:
            label += " — отработало"
        lines.append(f"• {name} — {label}")
        btns.append([btn(f"Удалить {name}", f"alert:del:{alert_id}")])
    btns.append([btn("Удалить все", "alert:clear")])
    btns.append([btn("Назад", "mon:menu")])
    await send(chat_id, "\n".join(lines), keyboard(btns))


async def on_alert_add(chat_id: int, user_id: int, market: str | None = None) -> None:
    if not any_active_access(DB, user_id):
        await send(
            chat_id,
            "Оповещения доступны по подписке.\n"
            f"Тарифы: 3 дня — {PRICE_3D} ₽, 7 дней — {PRICE_7D} ₽, 30 дней — {PRICE_30D} ₽.",
            keyboard([[btn("Купить доступ", "buy")], [btn("Назад", "mon:menu")]]),
        )
        return
    if market is None:
        await send(
            chat_id,
            "По какому рынку нужно оповещение?",
            keyboard([
                [btn("💹 Акции Мосбиржи", "alertmkt:stock")],
                [btn("🪙 Криптовалюты", "alertmkt:crypto")],
                [btn("🥇 Драгоценные металлы", "alertmkt:metal")],
                [btn("Назад", "mon:menu")],
            ]),
        )
        return
    assets = await get_assets(market)
    if not assets:
        await send(chat_id, "Не удалось получить список инструментов. Попробуйте позже.", monitor_menu())
        return
    if market == "stock":
        top = markets.by_volume(assets, 30)
        hint = "топ-30 по обороту сегодня"
    elif market == "crypto":
        top = assets[:25]
        hint = "топ-25 по капитализации"
    else:
        top = assets
        hint = "все металлы"
    rows: list[list[dict]] = []
    pair: list[dict] = []
    for a in top:
        pair.append(btn(a.ticker, f"alert:pick:{a.ticker}"))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)
    if market == "stock":
        rows.append([btn("🔻 Любая акция падает", "alert:any:down")])
        rows.append([btn("🔺 Любая акция растёт", "alert:any:up")])
    rows.append([btn("Ввести тикер или название", "alert:search")])
    rows.append([btn("Назад", "mon:menu")])
    name = markets.MARKET_NAMES.get(market, "Рынок")
    await send(chat_id, f"{name}: выберите инструмент ({hint}):", keyboard(rows))


async def on_alert_pick(chat_id: int, user_id: int, ticker: str) -> None:
    assets = await get_assets("all")
    if not assets:
        await send(chat_id, "Не удалось получить данные. Попробуйте позже.", monitor_menu())
        return
    a = markets.find(assets, ticker)
    if a is None:
        await send(
            chat_id,
            f"Инструмента «{ticker}» нет ни на Мосбирже, ни в крипте, ни в металлах — "
            "оповещение не создано.\nПроверьте тикер или введите название.",
            keyboard([[btn("Искать снова", "alert:search")], [btn("Назад", "mon:menu")]]),
        )
        return
    PENDING[chat_id] = {"kind": "confirm", "ticker": a.ticker, "name": a.name}
    await send(
        chat_id,
        f"Вы имели в виду этот инструмент?\n\n{a.ticker} — {a.name} ({markets.MARKET_NAMES.get(a.market, '')})\n"
        f"Текущая цена: {markets.fmt_price(a)} ({markets.fmt_change(a.change)})",
        keyboard([
            [btn("Да, этот инструмент", f"alert:dirpick:{a.ticker}")],
            [btn("Нет, искать заново", "alert:search")],
            [btn("Назад", "mon:menu")],
        ]),
    )


async def on_alert_dirpick(chat_id: int, ticker: str) -> None:
    await send(
        chat_id,
        f"{ticker}: что отслеживаем?",
        keyboard([
            [btn("Падение на %", f"alert:dir:{ticker}:down")],
            [btn("Рост на %", f"alert:dir:{ticker}:up")],
            [btn("Цена ниже уровня", f"alert:price:{ticker}:below")],
            [btn("Цена выше уровня", f"alert:price:{ticker}:above")],
            [btn("Назад", "mon:menu")],
        ]),
    )


async def on_alert_price(chat_id: int, ticker: str, direction: str) -> None:
    PENDING[chat_id] = {"kind": "price_alert", "ticker": ticker, "direction": direction}
    word = "ниже" if direction == "below" else "выше"
    await send(
        chat_id,
        f"{ticker}: введите цену в рублях, {word} которой должно приходить уведомление.\n"
        "Например: 250 или 92.5",
        keyboard([[btn("Назад", "mon:menu")]]),
    )


async def on_alert_dir(chat_id: int, ticker: str, direction: str) -> None:
    PENDING.pop(chat_id, None)
    rows = [
        [btn("3%", f"alert:pct:{ticker}:{direction}:3"), btn("5%", f"alert:pct:{ticker}:{direction}:5")],
        [btn("10%", f"alert:pct:{ticker}:{direction}:10"), btn("20%", f"alert:pct:{ticker}:{direction}:20")],
        [btn("50%", f"alert:pct:{ticker}:{direction}:50")],
        [btn("Свой процент", f"alert:custom:{ticker}:{direction}")],
        [btn("Назад", "mon:menu")],
    ]
    word = "падение" if direction == "down" else "рост"
    subject = "любых акций" if ticker == "*" else ticker
    await send(chat_id, f"{subject}: порог {word}?", keyboard(rows))


async def on_price_save(chat_id: int, user_id: int, ticker: str, direction: str, level: float) -> None:
    if not any_active_access(DB, user_id):
        await send(chat_id, "Оповещения доступны по подписке.", keyboard([[btn("Купить доступ", "buy")]]))
        return
    quotes = await get_assets("all")
    if not quotes:
        await send(chat_id, "Не удалось получить данные рынка. Попробуйте позже.", monitor_menu())
        return
    q = markets.find(quotes, ticker)
    if q is None:
        await send(chat_id, f"Инструмента «{ticker}» нет на рынке — оповещение не создано.", monitor_menu())
        return
    if q.last is None:
        await send(chat_id, f"По {ticker} нет текущей цены. Попробуйте позже.", monitor_menu())
        return

    hit_now = q.last <= level if direction == "below" else q.last >= level
    add_alert(DB, user_id, chat_id, ticker, direction, 0.0, q.last, kind="price", price_level=level)
    alert_id = DB.execute(
        "SELECT alert_id FROM alerts WHERE user_id=? AND ticker=? AND direction=?",
        (user_id, ticker.upper(), direction),
    ).fetchone()[0]

    word = "ниже" if direction == "below" else "выше"
    if hit_now:
        await send(
            chat_id,
            f"✅ Оповещение создано: {ticker} — цена {word} {level:.2f} {q.unit}.\n"
            f"Условие уже выполнено: сейчас {markets.fmt_price(q)}. "
            "Следующее уведомление — при повторном заходе за уровень.",
            monitor_menu(),
        )
        mark_alert_sent(DB, alert_id)
        return

    await send(
        chat_id,
        f"✅ Оповещение создано: {ticker} — цена {word} {level:.2f} {q.unit}.\n"
        f"Сейчас: {markets.fmt_price(q)}. Проверяю раз в минуту.",
        monitor_menu(),
    )


async def on_alert_save(chat_id: int, user_id: int, ticker: str, direction: str, threshold: float) -> None:
    if not any_active_access(DB, user_id):
        await send(chat_id, "Оповещения доступны по подписке.", keyboard([[btn("Купить доступ", "buy")]]))
        return

    assets = await get_assets("all")
    base_price: float | None = None
    base_unit = "₽"

    if ticker != "*":
        if not assets:
            await send(chat_id, "Не удалось получить данные рынка. Попробуйте позже.", monitor_menu())
            return
        a = markets.find(assets, ticker)
        if a is None:
            await send(
                chat_id,
                f"Инструмента «{ticker}» нет на рынке — оповещение не создано.",
                keyboard([[btn("Искать снова", "alert:search")], [btn("Назад", "mon:menu")]]),
            )
            return
        base_price = a.price
        base_unit = a.unit

    add_alert(DB, user_id, chat_id, ticker, direction, threshold, base_price)
    alert_id = DB.execute(
        "SELECT alert_id FROM alerts WHERE user_id=? AND ticker=? AND direction=?",
        (user_id, ticker.upper(), direction),
    ).fetchone()[0]

    if ticker == "*":
        stocks = [a for a in assets if a.market == "stock"]
        if stocks:
            set_baselines(DB, alert_id, {a.ticker: a.price for a in stocks if a.price})
        text = (
            f"✅ Оповещение создано: любая акция, {('падение' if direction == 'down' else 'рост')} на {threshold:g}% "
            "от цены на момент настройки.\n"
            "Сравниваю с зафиксированными ценами, проверяю раз в минуту."
        )
    else:
        text = (
            f"✅ Оповещение создано: {ticker} — {('падение' if direction == 'down' else 'рост')} на {threshold:g}% "
            f"от {base_price:.2f} {base_unit} (цена на момент настройки).\n"
            "Проверяю цены каждую минуту."
        )
    await send(chat_id, text, monitor_menu())


async def on_tariffs(chat_id: int) -> None:
    await send(chat_id, pricing_text(), main_menu())


async def on_buy(chat_id: int, user_id: int) -> None:
    rows = [
        [btn(f"3 дня — {PRICE_3D} ₽", "plan:3")],
        [btn(f"7 дней — {PRICE_7D} ₽", "plan:7")],
        [btn(f"30 дней — {PRICE_30D} ₽", "plan:30")],
    ]
    if not trial_used(DB, user_id):
        rows.append([btn("🎁 3 дня бесплатно", "trial")])
    rows.append([btn("Назад", "menu")])
    await send(chat_id, "Выберите тариф:", keyboard(rows))


async def on_trial(chat_id: int, user_id: int) -> None:
    if trial_used(DB, user_id):
        await send(
            chat_id,
            "Пробный период уже использован — он даётся один раз на аккаунт.\n"
            f"Тарифы: 3 дня — {PRICE_3D} ₽, 7 дней — {PRICE_7D} ₽, 30 дней — {PRICE_30D} ₽.",
            keyboard([[btn("Купить доступ", "buy")], [btn("В меню", "menu")]]),
        )
        return
    record_trial(DB, user_id)
    grant_access(DB, user_id, "3 дня", 3, chat_id=chat_id)
    await send(
        chat_id,
        "🎁 Пробный доступ на 3 дня активирован.\n"
        "Доступны полный список бумаг и оповещения. Повторно пробный период не выдаётся.",
        main_menu(),
    )


async def yookassa_request(
    method: str,
    path: str,
    payload: dict | None = None,
    idempotence: str | None = None,
) -> dict | None:
    if not YOOKASSA_SHOP_ID or not YOOKASSA_SECRET_KEY:
        log.error("YooKassa: не заданы YOOKASSA_SHOP_ID / YOOKASSA_SECRET_KEY")
        return None
    headers = {"Content-Type": "application/json"}
    if idempotence:
        headers["Idempotence-Key"] = idempotence
    auth = aiohttp.BasicAuth(YOOKASSA_SHOP_ID, YOOKASSA_SECRET_KEY)
    async with aiohttp.ClientSession(auth=auth) as session:
        try:
            async with session.request(
                method,
                YOOKASSA_API + path,
                json=payload,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                data = await resp.json(content_type=None)
                if resp.status >= 400:
                    log.error("YooKassa %s %s -> %s %s", method, path, resp.status, data)
                    return None
                return data
        except Exception as e:
            log.error("YooKassa %s %s error: %s", method, path, e)
            return None


async def create_yookassa_payment(
    chat_id: int,
    user_id: int,
    order_id: int,
    plan_name: str,
    amount_rub: int,
) -> str | None:
    body = {
        "amount": {"value": f"{amount_rub}.00", "currency": "RUB"},
        "capture": True,
        "confirmation": {
            "type": "redirect",
            "return_url": f"{PUBLIC_URL}/paid" if PUBLIC_URL else "https://bothost.tech/paid",
        },
        "description": f"Пульс Рынка — доступ {plan_name}",
        "metadata": {"order_id": str(order_id), "user_id": str(user_id), "chat_id": str(chat_id)},
    }
    data = await yookassa_request("POST", "/payments", body, idempotence=f"order-{order_id}")
    if not data:
        return None
    payment_id = data.get("id")
    url = (data.get("confirmation") or {}).get("confirmation_url")
    if not payment_id:
        return None
    save_payment(DB, payment_id, order_id, user_id, chat_id, amount_rub, url)
    return url


def activate_payment(payment_id: str) -> tuple[int, int, str] | None:
    row = get_payment(DB, payment_id)
    if not row:
        log.error("activate_payment: платёж %s не найден", payment_id)
        return None
    _, order_id, user_id, chat_id, amount_rub, status = row
    if status == "succeeded":
        return None
    order = get_order(DB, order_id)
    if not order:
        log.error("activate_payment: заказ %s не найден", order_id)
        return None
    if order[1] != user_id or order[3] != amount_rub:
        log.error("activate_payment: заказ %s не совпадает с платежом %s", order_id, payment_id)
        return None
    plan_name = order[2]
    days = DAYS_BY_PLAN.get(plan_name, 30)
    set_payment_status(DB, payment_id, "succeeded")
    mark_paid(DB, order_id)
    grant_access(DB, user_id, plan_name, days, chat_id=chat_id)
    return user_id, chat_id, plan_name


async def on_plan(chat_id: int, user_id: int, key: str) -> None:
    name, amount, days = PLANS[key]
    order_id = create_order(DB, user_id, name, amount)
    url = await create_yookassa_payment(chat_id, user_id, order_id, name, amount)
    if not url:
        await send(
            chat_id,
            "Оплата временно недоступна. Попробуйте позже или напишите через «Задать вопрос».",
            keyboard([[btn("Назад", "buy")]]),
        )
        return
    await send(
        chat_id,
        f"Заказ #{order_id}\nТариф: {name}\nСумма: {amount} ₽\n\n"
        f"Оплатить: {url}\n\nПосле оплаты нажмите «Я оплатил».",
        keyboard([[btn("Я оплатил", f"check:{order_id}")], [btn("Назад", "buy")]]),
    )


async def on_check(chat_id: int, user_id: int, order_id: int) -> None:
    order = get_order(DB, order_id)
    if not order:
        await send(chat_id, "Заказ не найден.", main_menu())
        return
    if order[1] != user_id:
        await send(chat_id, "Этот заказ оформлен другим пользователем.", main_menu())
        return
    if order[4] == "paid":
        await send(chat_id, "Этот заказ уже оплачен.", main_menu())
        return
    row = get_payment_by_order(DB, order_id)
    if not row:
        await send(
            chat_id,
            "Платёж по этому заказу не найден. Выберите тариф заново.",
            keyboard([[btn("Купить доступ", "buy")]]),
        )
        return
    payment_id = row[0]
    data = await yookassa_request("GET", f"/payments/{payment_id}")
    state = (data or {}).get("status")
    if state == "succeeded":
        activated = activate_payment(payment_id)
        if activated:
            plan_name = order[2]
            days = DAYS_BY_PLAN.get(plan_name, 30)
            await send(chat_id, f"✅ Оплата получена. Доступ открыт на {days} {days_word(days)}.", main_menu())
        else:
            await send(chat_id, "Этот заказ уже оплачен.", main_menu())
        return
    if state == "canceled":
        await send(
            chat_id,
            "Платёж отменён или не прошёл. Можно попробовать ещё раз.",
            keyboard([[btn("Купить доступ", "buy")]]),
        )
        return
    await send(
        chat_id,
        "Оплата ещё не поступила. Если вы только что заплатили, подождите минуту и нажмите «Я оплатил» снова.",
        keyboard([[btn("Я оплатил", f"check:{order_id}")], [btn("Назад", "buy")]]),
    )


async def on_admin_users(chat_id: int, show_all: bool = False) -> None:
    total = count_users(DB)
    if not total:
        await send(chat_id, "Пользователей пока нет.")
        return
    rows = list_users(DB, None if show_all else 30)
    active = active_user_ids(DB)
    lines = [f"👥 Пользователей: {total} · с активным доступом: {len(active)}", ""]
    for user_id, username, first_name, created_at in rows:
        name = (first_name or "—").strip()
        uname = f" @{username}" if username else ""
        mark = "✅" if user_id in active else "•"
        lines.append(f"{mark} {user_id} · {name}{uname} · {fmt_msk(created_at)}")
    if not show_all and total > len(rows):
        lines.append("")
        lines.append(f"Показаны последние {len(rows)}. Все: /users all")
    text = "\n".join(lines)
    while text:
        chunk, text = text[:3500], text[3500:]
        await send(chat_id, chunk)


async def on_ask(chat_id: int) -> None:
    PENDING[chat_id] = {"kind": "question"}
    await send(chat_id, "Напишите ваш вопрос одним сообщением.", keyboard([[btn("Назад", "menu")]]))


async def on_question(chat_id: int, user_id: int, text: str) -> None:
    request_id = save_request(DB, user_id, chat_id, text)
    log.info("Заявка #%s от %s (chat %s): %s", request_id, user_id, chat_id, text)
    if ADMIN_CHAT_ID:
        await send(
            int(ADMIN_CHAT_ID),
            f"Заявка #{request_id} от {user_id} ({fmt_msk(datetime.utcnow().isoformat())} МСК):\n{text}\n\n"
            f"Ответить: /reply {request_id} текст",
        )
    await send(chat_id, f"Заявка #{request_id} принята. Ответим в течение рабочего дня.", main_menu())


async def on_text(chat_id: int, user_id: int, text: str) -> None:
    state = PENDING.pop(chat_id, None)
    if not state:
        await send(
            chat_id,
            "Я понимаю кнопки меню. Выберите действие — или нажмите «Задать вопрос», "
            "если хотите написать администратору.",
            main_menu(),
        )
        return

    kind = state.get("kind")
    if kind == "question":
        await on_question(chat_id, user_id, text)
        return

    if kind == "search":
        assets = await get_assets("all")
        if not assets:
            await send(chat_id, "Не удалось получить данные рынка. Попробуйте позже.", monitor_menu())
            return
        found = markets.search(assets, text)
        if not found:
            await send(
                chat_id,
                f"По запросу «{text.strip()}» ничего не найдено.\n"
                "Введите тикер (SBER, BTC, XAU) или часть названия — акции, крипта и металлы.",
                keyboard([[btn("Искать снова", "alert:search")], [btn("Назад", "mon:menu")]]),
            )
            return
        if len(found) == 1:
            await on_alert_pick(chat_id, user_id, found[0].ticker)
            return
        rows = []
        for a in found:
            rows.append([btn(f"{a.ticker} — {a.name}"[:60], f"alert:pick:{a.ticker}")])
        rows.append([btn("Назад", "mon:menu")])
        await send(chat_id, f"Нашёл {len(found)} вариант(ов). Выберите нужный:", keyboard(rows))
        return

    if kind == "price_alert":
        raw = text.strip().replace("₽", "").replace(",", ".").replace(" ", "")
        try:
            level = float(raw)
        except ValueError:
            await send(chat_id, "Нужна цена числом, например 250 или 92.5", monitor_menu())
            return
        if level <= 0:
            await send(chat_id, "Цена должна быть больше нуля.", monitor_menu())
            return
        await on_price_save(chat_id, user_id, state["ticker"], state["direction"], level)
        return

    if kind in ("pct_movers", "pct_alert"):
        raw = text.strip().replace("%", "").replace(",", ".").replace("−", "-")
        try:
            value = abs(float(raw))
        except ValueError:
            await send(chat_id, "Нужен число, например 5 или 12.5", monitor_menu())
            return
        if value <= 0 or value > 99:
            await send(chat_id, "Порог — от 0.1 до 99%.", monitor_menu())
            return
            if kind == "pct_movers":
                await on_movers(
                    chat_id,
                    user_id,
                    state["direction"],
                    value,
                    market=state.get("market", "all"),
                )
        else:
            await on_alert_save(chat_id, user_id, state["ticker"], state["direction"], value)
        return


def ids_of(update: dict) -> tuple[int | None, int | None]:
    t = update.get("update_type")
    if t == "bot_started":
        return (update.get("user") or {}).get("user_id"), update.get("chat_id")
    if t == "message_created":
        msg = update.get("message") or {}
        uid = (msg.get("sender") or {}).get("user_id")
        cid = (msg.get("recipient") or {}).get("chat_id")
        return uid, cid
    if t == "message_callback":
        cb = update.get("callback") or {}
        uid = (cb.get("user") or {}).get("user_id")
        cid = ((update.get("message") or {}).get("recipient") or {}).get("chat_id")
        return uid, cid
    return None, None


async def handle_callback(chat_id: int, user_id: int, payload: str) -> None:
    parts = payload.split(":")

    if payload == "menu":
        await send(chat_id, "Выберите действие:", main_menu())
    elif payload == "mon:menu":
        await send(chat_id, "📈 Мониторинг рынка:", monitor_menu())
    elif payload == "mkt:menu":
        await send(chat_id, "Выберите рынок:", market_menu())
    elif len(parts) == 2 and parts[0] == "mkt":
        market = parts[1]
        name = markets.MARKET_NAMES.get(market, "Рынок")
        await send(
            chat_id,
            f"{name}: что показывать?",
            keyboard([
                [btn("🔻 Падают сегодня", f"mon:{market}:down")],
                [btn("🔺 Растут сегодня", f"mon:{market}:up")],
                [btn("Назад", "mkt:menu")],
            ]),
        )
    elif len(parts) == 3 and parts[0] == "mon" and parts[1] in ("down", "up"):
        direction = parts[1]
        value = parts[2]
        if value == "custom":
            PENDING[chat_id] = {"kind": "pct_movers", "direction": direction, "market": "all"}
            await send(chat_id, "Введите порог в процентах, например 7 или 12.5")
        else:
            await on_movers(chat_id, user_id, direction, float(value))
    elif len(parts) == 3 and parts[0] == "mon" and parts[2] in ("down", "up"):
        market, direction = parts[1], parts[2]
        word = "падения" if direction == "down" else "роста"
        await send(chat_id, f"Порог {word} за сутки:", threshold_menu(direction, market))
    elif len(parts) == 4 and parts[0] == "mon" and parts[2] in ("down", "up"):
        market, direction, value = parts[1], parts[2], parts[3]
        if value == "custom":
            PENDING[chat_id] = {"kind": "pct_movers", "direction": direction, "market": market}
            await send(chat_id, "Введите порог в процентах, например 7 или 12.5")
        else:
            await on_movers(chat_id, user_id, direction, float(value), market=market)
    elif payload == "alert:list":
        await on_alert_list(chat_id, user_id)
    elif payload == "alert:add":
        await on_alert_add(chat_id, user_id)
    elif len(parts) == 2 and parts[0] == "alertmkt":
        await on_alert_add(chat_id, user_id, parts[1])
    elif payload == "alert:search":
        PENDING[chat_id] = {"kind": "search"}
        await send(
            chat_id,
            "Введите тикер или название компании — например SBER, Газпром или Сбербанк.",
            keyboard([[btn("Назад", "mon:menu")]]),
        )
    elif parts[0] == "hit" and len(parts) == 4 and parts[1] == "all":
        await on_show_all(chat_id, user_id, int(parts[2]), int(parts[3]))
    elif parts[0] == "alert" and len(parts) == 3 and parts[1] == "any":
        await on_alert_dir(chat_id, "*", parts[2])
    elif parts[0] == "alert" and len(parts) == 3 and parts[1] == "pick":
        await on_alert_pick(chat_id, user_id, parts[2])
    elif parts[0] == "alert" and len(parts) == 3 and parts[1] == "dirpick":
        await on_alert_dirpick(chat_id, parts[2])
    elif parts[0] == "alert" and len(parts) == 4 and parts[1] == "dir":
        await on_alert_dir(chat_id, parts[2], parts[3])
    elif parts[0] == "alert" and len(parts) == 4 and parts[1] == "price":
        await on_alert_price(chat_id, parts[2], parts[3])
    elif parts[0] == "monp" and len(parts) == 5:
        await on_movers(chat_id, user_id, parts[2], float(parts[3]), int(parts[4]), market=parts[1])
    elif parts[0] == "alert" and len(parts) == 4 and parts[1] == "custom":
        PENDING[chat_id] = {"kind": "pct_alert", "ticker": parts[2], "direction": parts[3]}
        await send(chat_id, "Введите порог в процентах, например 7 или 12.5")
    elif parts[0] == "alert" and len(parts) == 5 and parts[1] == "pct":
        await on_alert_save(chat_id, user_id, parts[2], parts[3], float(parts[4]))
    elif parts[0] == "alert" and len(parts) == 3 and parts[1] == "del":
        delete_alert(DB, user_id, int(parts[2]))
        await on_alert_list(chat_id, user_id)
    elif payload == "alert:clear":
        delete_all_alerts(DB, user_id)
        await send(chat_id, "Все оповещения удалены.", monitor_menu())
    elif payload == "tariffs":
        await on_tariffs(chat_id)
    elif payload == "buy":
        await on_buy(chat_id, user_id)
    elif payload == "trial":
        await on_trial(chat_id, user_id)
    elif parts[0] == "plan" and len(parts) == 2 and parts[1] in PLANS:
        await on_plan(chat_id, user_id, parts[1])
    elif parts[0] == "check" and len(parts) == 2:
        await on_check(chat_id, user_id, int(parts[1]))
    elif payload == "ask":
        await on_ask(chat_id)


async def handle_update(update: dict) -> None:
    t = update.get("update_type")
    uid, cid = ids_of(update)
    log.info("Update %s user=%s chat=%s", t, uid, cid)
    if not cid or not uid:
        return

    if t == "bot_started":
        await on_start(cid, uid, (update.get("user") or {}).get("name"))
    elif t == "message_created":
        msg = update.get("message") or {}
        body = msg.get("body") or {}
        text = (body.get("text") or "").strip()
        chat_type = (msg.get("recipient") or {}).get("chat_type")
        if text.lower() in ("/chatid", "chatid", "/id", "/гдечат"):
            await send(
                cid,
                f"chat_id: {cid}\nuser_id: {uid}\nтип чата: {chat_type}",
            )
        elif text.lower() in ("/users", "users", "/пользователи") and str(cid) == ADMIN_CHAT_ID:
            await on_admin_users(cid, show_all=False)
        elif text.lower() in ("/users all", "users all", "/пользователи все") and str(cid) == ADMIN_CHAT_ID:
            await on_admin_users(cid, show_all=True)
        elif text.lower() in ("/requests", "requests", "/заявки") and str(cid) == ADMIN_CHAT_ID:
            rows = list_requests(DB, 10, only_open=True)
            closed = count_closed_requests(DB)
            if not rows:
                tail = f"\nЗакрытых заявок: {closed}. Показать все: /requests all" if closed else ""
                await send(cid, f"Открытых заявок нет.{tail}")
            else:
                lines = ["Открытые заявки:", ""]
                for rid, ruid, rtext, rcreated, rstatus in rows:
                    lines.append(f"🆕 #{rid} · {ruid} · {fmt_msk(rcreated)} МСК")
                    lines.append(f"   {rtext[:120]}")
                lines.append("")
                lines.append("Ответ: /reply <номер> текст")
                if closed:
                    lines.append(f"Закрытых заявок: {closed}. Показать все: /requests all")
                await send(cid, "\n".join(lines))
        elif text.lower() in ("/requests all", "requests all", "/заявки все") and str(cid) == ADMIN_CHAT_ID:
            rows = list_requests(DB, 20, only_open=False)
            if not rows:
                await send(cid, "Заявок нет.")
            else:
                lines = ["Все заявки:", ""]
                for rid, ruid, rtext, rcreated, rstatus in rows:
                    mark = "🔒" if rstatus == "closed" else "🆕"
                    lines.append(f"{mark} #{rid} · {ruid} · {fmt_msk(rcreated)} МСК · {rstatus}")
                    lines.append(f"   {rtext[:120]}")
                await send(cid, "\n".join(lines))
        elif text.lower().startswith(("/reply", "/ответ")) and str(cid) == ADMIN_CHAT_ID:
            parts = text.split(maxsplit=2)
            if len(parts) < 3 or not parts[1].isdigit():
                await send(
                    cid,
                    "Формат: /reply 4 Текст ответа\n"
                    "Где 4 — номер заявки из списка /requests (можно и user_id).",
                )
            else:
                target = int(parts[1])
                req = get_request(DB, target)
                if not req:
                    req = latest_request_by_user(DB, target)
                if not req:
                    await send(cid, f"Заявка #{parts[1]} не найдена. Посмотрите номера командой /requests.")
                else:
                    rid, ruid, rchat, rtext, rcreated, rstatus = req
                    await send(rchat, f"Ответ по заявке #{rid}:\n{parts[2]}")
                    mark_request_answered(DB, rid)
                    await send(cid, f"✅ Ответ по заявке #{rid} отправлен пользователю {ruid}. Заявка закрыта.")
        elif text.lower() in ("/start", "start", "старт", "начать"):
            if chat_type == "dialog":
                await on_start(cid, uid, None)
        elif text:
            if chat_type == "dialog":
                await on_text(cid, uid, text)
    elif t == "message_callback":
        payload = (update.get("callback") or {}).get("payload") or ""
        chat_type = ((update.get("message") or {}).get("recipient") or {}).get("chat_type")
        if chat_type in (None, "dialog"):
            await handle_callback(cid, uid, payload)


async def webhook(request: web.Request) -> web.Response:
    try:
        update = await request.json()
    except Exception:
        return web.Response(text="bad json", status=400)
    log.info("IN %s", json.dumps(update, ensure_ascii=False)[:500])
    try:
        await handle_update(update)
    except Exception as e:
        log.exception("handle_update failed: %s", e)
    return web.Response(text="ok")


async def diag_page(request: web.Request) -> web.Response:
    data = None
    if YOOKASSA_SHOP_ID and YOOKASSA_SECRET_KEY:
        data = await yookassa_request("GET", "/me")
    info = {
        "version": APP_VERSION,
        "shop_id_set": bool(YOOKASSA_SHOP_ID),
        "shop_id": YOOKASSA_SHOP_ID,
        "secret_set": bool(YOOKASSA_SECRET_KEY),
        "secret_len": len(YOOKASSA_SECRET_KEY),
        "secret_has_star": "*" in YOOKASSA_SECRET_KEY,
        "public_url": PUBLIC_URL,
        "yookassa_ok": bool(data),
        "yookassa_account": (data or {}).get("account_id"),
        "yookassa_test": (data or {}).get("test"),
        "yookassa_status": (data or {}).get("status"),
        "yookassa_is_payout_key": bool((data or {}).get("payout_balance")),
    }
    return web.json_response(info, dumps=lambda o: json.dumps(o, ensure_ascii=False))


async def health(request: web.Request) -> web.Response:
    return web.Response(text=f"ok {APP_VERSION}")


async def yookassa_webhook(request: web.Request) -> web.Response:
    try:
        update = await request.json()
    except Exception:
        return web.Response(text="bad json", status=400)
    log.info("YooKassa %s", json.dumps(update, ensure_ascii=False)[:500])
    event = update.get("event")
    obj = update.get("object") or {}
    payment_id = obj.get("id")
    if not payment_id:
        return web.Response(text="OK")
    if event == "payment.succeeded":
        data = await yookassa_request("GET", f"/payments/{payment_id}")
        if not data or data.get("status") != "succeeded":
            log.warning("YooKassa: событие %s не подтверждено API", payment_id)
            return web.Response(text="OK")
        row = get_payment(DB, payment_id)
        amount_value = (data.get("amount") or {}).get("value")
        try:
            paid_amount = float(amount_value)
        except (TypeError, ValueError):
            paid_amount = -1.0
        if not row or paid_amount != float(row[4]):
            log.warning("YooKassa: сумма платежа %s не совпадает с заказом", payment_id)
            return web.Response(text="OK")
        activated = activate_payment(payment_id)
        if activated:
            user_id, chat_id, plan_name = activated
            days = DAYS_BY_PLAN.get(plan_name, 30)
            await send(
                chat_id,
                f"✅ Оплата получена. Доступ к «Пульс Рынка» открыт на {days} {days_word(days)}.",
                main_menu(),
            )
        else:
            log.warning("YooKassa: платёж %s уже обработан или не найден", payment_id)
    elif event == "payment.canceled":
        set_payment_status(DB, payment_id, "canceled")
    return web.Response(text="OK")


async def paid_page(request: web.Request) -> web.Response:
    html = (
        "<!doctype html><html lang=\"ru\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        "<title>Оплата принята</title></head>"
        "<body style=\"margin:0;font-family:-apple-system,Segoe UI,Roboto,sans-serif;"
        "background:#0f172a;color:#e2e8f0;display:flex;align-items:center;"
        "justify-content:center;min-height:100vh\">"
        "<div style=\"max-width:420px;padding:32px;text-align:center\">"
        "<h1 style=\"font-size:24px;margin:0 0 16px\">Спасибо за оплату</h1>"
        "<p style=\"line-height:1.5;margin:0 0 24px\">Платёж принят. "
        "Вернитесь в мессенджер MAX — доступ откроется автоматически "
        "после подтверждения от ЮKassa.</p>"
        "<p style=\"line-height:1.5;margin:0;opacity:.7\">Если доступ не появился "
        "через минуту, нажмите в боте «Я оплатил».</p>"
        "</div></body></html>"
    )
    return web.Response(text=html, content_type="text/html")


def trading_time() -> bool:
    """Проверяем всегда: у Мосбиржи есть вечерняя сессия, а застывшие цены
    сами по себе новых срабатываний не создают."""
    return True


async def notify_expiring() -> None:
    rows = expiring_access(DB)
    for user_id, plan, expires, chat_id in rows:
        if not chat_id:
            row = DB.execute(
                "SELECT chat_id FROM payments WHERE user_id=? ORDER BY created_at DESC LIMIT 1",
                (user_id,),
            ).fetchone()
            chat_id = row[0] if row else None
        if not chat_id:
            continue
        mark_access_notified(DB, user_id, plan, expires)
        await send(
            chat_id,
            f"⏳ Доступ к «Пульс Рынка» (тариф «{plan}») закончится через сутки.\n"
            "Продлить можно в разделе «Купить доступ».",
            keyboard([[btn("Купить доступ", "buy")], [btn("В меню", "menu")]]),
        )


async def alerts_loop(app: web.Application) -> None:
    await asyncio.sleep(10)
    while True:
        try:
            if trading_time():
                await check_alerts()
            await notify_expiring()
        except Exception as e:
            log.exception("alerts loop: %s", e)
        await asyncio.sleep(60)


MSK = timezone(timedelta(hours=3))


def fmt_msk(iso: str) -> str:
    try:
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(MSK).strftime("%d.%m %H:%M")
    except Exception:
        return iso[:16].replace("T", " ")


def plural(n: int, one: str, few: str, many: str) -> str:
    n10, n100 = n % 10, n % 100
    if n10 == 1 and n100 != 11:
        return one
    if 2 <= n10 <= 4 and not 12 <= n100 <= 14:
        return few
    return many


def days_word(n: int) -> str:
    return plural(n, "день", "дня", "дней")


def since_base_pct(price: float, base: float) -> float:
    return (price - base) / base * 100 if base else 0.0


def market_rows(quotes: list[moex.Quote], baselines: dict[str, float], direction: str, threshold: float):
    """Пары (quote, pct_since_base) для бумаг, прошедших порог от зафиксированной цены."""
    out = []
    for q in quotes:
        base = baselines.get(q.ticker)
        if not base or q.last is None:
            continue
        pct = since_base_pct(q.last, base)
        hit = pct <= -abs(threshold) if direction == "down" else pct >= abs(threshold)
        if hit:
            out.append((q, pct))
    out.sort(key=lambda x: x[1])
    return out


async def on_show_all(chat_id: int, user_id: int, alert_id: int, page: int) -> None:
    alert = get_alert(DB, alert_id)
    if not alert or alert[1] != user_id:
        await send(chat_id, "Оповещение не найдено.", monitor_menu())
        return
    if not any_active_access(DB, user_id):
        await send(
            chat_id,
            "Полный список доступен по подписке.\n"
            f"Тарифы: 3 дня — {PRICE_3D} ₽, 7 дней — {PRICE_7D} ₽, 30 дней — {PRICE_30D} ₽.",
            keyboard([[btn("Купить доступ", "buy")]]),
        )
        return
    _, _, _, ticker, direction, threshold, base_price, kind, price_level = alert
    quotes = await get_assets("all")
    if not quotes:
        await send(chat_id, "Не удалось получить данные рынка.", monitor_menu())
        return

    if kind == "price":
        q = markets.find(quotes, ticker)
        if not q:
            await send(chat_id, f"{ticker} сейчас нет в списке.", monitor_menu())
            return
        word = "ниже" if direction == "below" else "выше"
        await send(
            chat_id,
            f"{ticker}: {markets.fmt_price(q)}\nУровень: {word} {price_level:.2f} {q.unit}",
            keyboard([[btn("Назад", "alert:list")]]),
        )
        return

    if ticker == "*":
        baselines = get_baselines(DB, alert_id)
        rows = market_rows(quotes, baselines, direction, threshold)
        head = (
            f"🔻 Упали на {abs(threshold):g}% и сильнее от цены настройки"
            if direction == "down"
            else f"🔺 Выросли на {abs(threshold):g}% и сильнее от цены настройки"
        )
        items = [
            f"{markets.fmt_asset(q)}  ({pct:+.2f}% с настройки)"
            for q, pct in rows
        ]
    else:
        q = markets.find(quotes, ticker)
        if not q:
            await send(chat_id, f"{ticker} сейчас нет в списке.", monitor_menu())
            return
        pct = since_base_pct(q.last, base_price) if base_price else 0.0
        head = f"{ticker}: порог {abs(threshold):g}% от {base_price:.2f} {q.unit}" if base_price else ticker
        items = [f"{markets.fmt_asset(q)}  ({pct:+.2f}% с настройки)"]

    per_page = 25
    total = len(items)
    start = page * per_page
    chunk = items[start:start + per_page]
    text = head + f"\nНайдено: {total}\n\n" + "\n".join(chunk)
    if total > start + per_page:
        text += f"\n\n…показаны {start + 1}–{start + len(chunk)} из {total}"
    text += "\n\nДанные Мосбиржи, режим TQBR. Не инвестиционная рекомендация."

    btns = []
    if total > start + per_page:
        btns.append([btn("Показать ещё", f"hit:all:{alert_id}:{page + 1}")])
    btns.append([btn("Назад", "alert:list")])
    await send(chat_id, text, keyboard(btns))


async def check_alerts() -> None:
    rows = all_alerts(DB)
    if not rows:
        return
    quote_list = await get_assets("all")
    if not quote_list:
        return
    quotes = {q.ticker: q for q in quote_list}
    now = datetime.utcnow()

    for alert_id, user_id, chat_id, ticker, direction, threshold, last_sent, base_price, kind, price_level, active in rows:
        if not active:
            continue

        if kind == "price":
            q = quotes.get(ticker)
            if q is None or q.last is None or not price_level:
                continue
            hit = q.last <= price_level if direction == "below" else q.last >= price_level
            if not hit:
                continue
            if last_sent:
                try:
                    if now - datetime.fromisoformat(last_sent) < COOLDOWN:
                        continue
                except ValueError:
                    pass
            if not any_active_access(DB, user_id):
                continue
            word = "ниже" if direction == "below" else "выше"
            await send(
                chat_id,
                f"🔔 {ticker}: {markets.fmt_price(q)} — {word} вашего уровня {price_level:.2f} {q.unit}\n\n{q.name}",
            )
            mark_alert_sent(DB, alert_id)
            deactivate_alert(DB, alert_id)
            continue

        if ticker == "*":
            if not any_active_access(DB, user_id):
                continue
            baselines = get_baselines(DB, alert_id)
            if not baselines:
                set_baselines(DB, alert_id, {q.ticker: q.last for q in quote_list if q.last})
                continue
            missing = {q.ticker: q.last for q in quote_list if q.last and q.ticker not in baselines}
            if missing:
                set_baselines(DB, alert_id, missing)

            matched = market_rows(quote_list, baselines, direction, threshold)
            if not matched:
                continue
            since = (now - MARKET_HIT_COOLDOWN).isoformat()
            already = recent_hits(DB, alert_id, since)
            fresh = [(q, pct) for q, pct in matched if q.ticker not in already]
            if not fresh:
                continue
            verb = "упали" if direction == "down" else "выросли"
            word = plural(len(fresh), "инструмент", "инструмента", "инструментов")
            lines = [f"🔔 {len(fresh)} {word} {verb} на {abs(threshold):g}% и сильнее от цены настройки:", ""]
            lines += [f"{markets.fmt_asset(q)}  ({pct:+.2f}% с настройки)" for q, pct in fresh[:7]]
            extra = len(fresh) - 7
            if extra > 0:
                lines.append(f"…и ещё {extra}")
            lines.append("")
            lines.append("Данные Мосбиржи, режим TQBR. Не инвестиционная рекомендация.")
            kb = None
            if extra > 0:
                kb = keyboard([[btn(f"Показать все ({len(fresh)})", f"hit:all:{alert_id}:0")]])
            await send(chat_id, "\n".join(lines), kb)
            for q, _ in fresh:
                mark_hit(DB, alert_id, q.ticker, now.isoformat())
            mark_alert_sent(DB, alert_id)
            deactivate_alert(DB, alert_id)
            continue

        q = quotes.get(ticker)
        if q is None or q.last is None:
            continue
        base = base_price
        if not base:
            continue
        pct = since_base_pct(q.last, base)
        hit = pct <= -abs(threshold) if direction == "down" else pct >= abs(threshold)
        if not hit:
            continue
        if last_sent:
            try:
                if now - datetime.fromisoformat(last_sent) < COOLDOWN:
                    continue
            except ValueError:
                pass
        if not any_active_access(DB, user_id):
            continue
        word = "упал" if direction == "down" else "вырос"
        await send(
            chat_id,
            f"🔔 {ticker} {word} на {abs(pct):.2f}% с момента настройки — {markets.fmt_price(q)}\n"
            f"Было: {base:.2f} {q.unit} · Ваш порог: {threshold:g}%\n\n{q.name}",
        )
        mark_alert_sent(DB, alert_id)
        deactivate_alert(DB, alert_id)


async def on_startup(app: web.Application) -> None:
    app["alerts_task"] = asyncio.create_task(alerts_loop(app))


async def on_cleanup(app: web.Application) -> None:
    task = app.get("alerts_task")
    if task:
        task.cancel()
    if SESSION and not SESSION.closed:
        await SESSION.close()


def main() -> None:
    if not TOKEN:
        raise SystemExit("Задайте MAX_BOT_TOKEN в .env")
    app = web.Application()
    app.router.add_get("/webhook", health)
    app.router.add_post("/webhook", webhook)
    app.router.add_post("/yookassa", yookassa_webhook)
    app.router.add_get("/paid", paid_page)
    app.router.add_get("/diag", diag_page)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    log.info(
        "Запуск на 0.0.0.0:%d, публичный URL: %s, ADMIN_CHAT_ID: %s",
        PORT,
        PUBLIC_URL or "(не задан)",
        ADMIN_CHAT_ID or "(не задан)",
    )
    web.run_app(app, host="0.0.0.0", port=PORT)


if __name__ == "__main__":
    main()
