import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

def _db_path() -> Path:
    explicit = os.getenv("DB_PATH")
    if explicit:
        p = Path(explicit).expanduser()
    else:
        data_dir = os.getenv("DATA_DIR")
        p = (Path(data_dir).expanduser() / "max_bot.db") if data_dir else Path(__file__).with_name("max_bot.db")
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


DB = _db_path()


def init_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS orders (
            order_id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            plan TEXT NOT NULL,
            amount_rub INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL,
            expires_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS access (
            user_id INTEGER NOT NULL,
            plan TEXT NOT NULL,
            expires_at TEXT,
            PRIMARY KEY (user_id, plan)
        )
        """
    )
    for ddl in ("chat_id INTEGER", "notified_for TEXT"):
        try:
            conn.execute(f"ALTER TABLE access ADD COLUMN {ddl}")
        except sqlite3.OperationalError:
            pass
    conn.commit()
    return conn


def register_user(conn: sqlite3.Connection, user_id: int, username: str | None, first_name: str | None) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO users (user_id, username, first_name, created_at) VALUES (?, ?, ?, ?)",
        (user_id, username, first_name, datetime.utcnow().isoformat()),
    )
    conn.commit()


def create_order(conn: sqlite3.Connection, user_id: int, plan: str, amount_rub: int) -> int:
    cur = conn.execute(
        "INSERT INTO orders (user_id, plan, amount_rub, status, created_at) VALUES (?, ?, ?, 'pending', ?)",
        (user_id, plan, amount_rub, datetime.utcnow().isoformat()),
    )
    conn.commit()
    return cur.lastrowid


def mark_paid(conn: sqlite3.Connection, order_id: int) -> None:
    conn.execute("UPDATE orders SET status='paid' WHERE order_id=?", (order_id,))
    conn.commit()


def grant_access(
    conn: sqlite3.Connection,
    user_id: int,
    plan: str,
    days: int | None,
    chat_id: int | None = None,
) -> None:
    if days is None:
        expires = None
    else:
        now = datetime.utcnow()
        base = now
        forever = False
        for (exp,) in conn.execute("SELECT expires_at FROM access WHERE user_id=?", (user_id,)).fetchall():
            if exp is None:
                forever = True
                break
            try:
                dt = datetime.fromisoformat(exp)
            except ValueError:
                continue
            if dt > base:
                base = dt
        expires = None if forever else (base + timedelta(days=days)).isoformat()
    if chat_id is None:
        row = conn.execute(
            "SELECT chat_id FROM access WHERE user_id=? AND chat_id IS NOT NULL LIMIT 1", (user_id,)
        ).fetchone()
        if row:
            chat_id = row[0]
        else:
            try:
                row = conn.execute(
                    "SELECT chat_id FROM payments WHERE user_id=? ORDER BY created_at DESC LIMIT 1",
                    (user_id,),
                ).fetchone()
                if row:
                    chat_id = row[0]
            except sqlite3.OperationalError:
                pass
    conn.execute(
        "INSERT OR REPLACE INTO access (user_id, plan, expires_at, chat_id, notified_for) VALUES (?, ?, ?, ?, NULL)",
        (user_id, plan, expires, chat_id),
    )
    conn.commit()


def expiring_access(conn: sqlite3.Connection, within_hours: int = 24) -> list[tuple]:
    now = datetime.utcnow()
    limit = now + timedelta(hours=within_hours)
    out = []
    rows = conn.execute(
        "SELECT user_id, plan, expires_at, chat_id, notified_for FROM access WHERE expires_at IS NOT NULL"
    ).fetchall()
    for user_id, plan, expires, chat_id, notified_for in rows:
        try:
            dt = datetime.fromisoformat(expires)
        except ValueError:
            continue
        if now < dt <= limit and notified_for != expires:
            out.append((user_id, plan, expires, chat_id))
    return out


def mark_access_notified(conn: sqlite3.Connection, user_id: int, plan: str, expires_at: str) -> None:
    conn.execute(
        "UPDATE access SET notified_for=? WHERE user_id=? AND plan=?",
        (expires_at, user_id, plan),
    )
    conn.commit()


def has_active_access(conn: sqlite3.Connection, user_id: int, plan: str) -> bool:
    row = conn.execute(
        "SELECT expires_at FROM access WHERE user_id=? AND plan=?", (user_id, plan)
    ).fetchone()
    if row is None:
        return False
    expires = row[0]
    if expires is None:
        return True
    return datetime.fromisoformat(expires) > datetime.utcnow()


def count_users(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]


def list_users(conn: sqlite3.Connection, limit: int | None = 30) -> list[tuple]:
    sql = "SELECT user_id, username, first_name, created_at FROM users ORDER BY created_at DESC"
    if limit is not None:
        sql += f" LIMIT {int(limit)}"
    return conn.execute(sql).fetchall()


def active_user_ids(conn: sqlite3.Connection) -> set[int]:
    now = datetime.utcnow()
    out: set[int] = set()
    for user_id, expires_at in conn.execute("SELECT user_id, expires_at FROM access").fetchall():
        if expires_at is None:
            out.add(user_id)
            continue
        try:
            if datetime.fromisoformat(expires_at) > now:
                out.add(user_id)
        except ValueError:
            continue
    return out


def any_active_access(conn: sqlite3.Connection, user_id: int) -> bool:
    rows = conn.execute("SELECT expires_at FROM access WHERE user_id=?", (user_id,)).fetchall()
    now = datetime.utcnow()
    for (expires,) in rows:
        if expires is None or datetime.fromisoformat(expires) > now:
            return True
    return False


def list_pending_orders(conn: sqlite3.Connection) -> list[tuple[int, int, str, int]]:
    return conn.execute(
        "SELECT order_id, user_id, plan, amount_rub FROM orders WHERE status='pending' ORDER BY order_id DESC"
    ).fetchall()


def get_order(conn: sqlite3.Connection, order_id: int):
    return conn.execute(
        "SELECT order_id, user_id, plan, amount_rub, status FROM orders WHERE order_id=?",
        (order_id,),
    ).fetchone()


def init_payments(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS payments (
            payment_id TEXT PRIMARY KEY,
            order_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            amount_rub INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            confirmation_url TEXT,
            created_at TEXT NOT NULL,
            paid_at TEXT
        )
        """
    )
    conn.commit()


def save_payment(
    conn: sqlite3.Connection,
    payment_id: str,
    order_id: int,
    user_id: int,
    chat_id: int,
    amount_rub: int,
    confirmation_url: str | None,
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO payments "
        "(payment_id, order_id, user_id, chat_id, amount_rub, status, confirmation_url, created_at) "
        "VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)",
        (payment_id, order_id, user_id, chat_id, amount_rub, confirmation_url, datetime.utcnow().isoformat()),
    )
    conn.commit()


def get_payment(conn: sqlite3.Connection, payment_id: str):
    return conn.execute(
        "SELECT payment_id, order_id, user_id, chat_id, amount_rub, status FROM payments WHERE payment_id=?",
        (payment_id,),
    ).fetchone()


def get_payment_by_order(conn: sqlite3.Connection, order_id: int):
    return conn.execute(
        "SELECT payment_id, order_id, user_id, chat_id, amount_rub, status FROM payments "
        "WHERE order_id=? ORDER BY created_at DESC LIMIT 1",
        (order_id,),
    ).fetchone()


def set_payment_status(conn: sqlite3.Connection, payment_id: str, status: str) -> None:
    stamp = datetime.utcnow().isoformat() if status == "succeeded" else None
    conn.execute(
        "UPDATE payments SET status=?, paid_at=? WHERE payment_id=?",
        (status, stamp, payment_id),
    )
    conn.commit()


def init_alerts(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS alerts (
            alert_id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            ticker TEXT NOT NULL,
            direction TEXT NOT NULL,
            threshold REAL NOT NULL,
            created_at TEXT NOT NULL,
            last_sent_at TEXT,
            base_price REAL,
            base_at TEXT,
            UNIQUE (user_id, ticker, direction)
        )
        """
    )
    for ddl in (
        "base_price REAL",
        "base_at TEXT",
        "kind TEXT DEFAULT 'percent'",
        "price_level REAL",
        "active INTEGER DEFAULT 1",
    ):
        try:
            conn.execute(f"ALTER TABLE alerts ADD COLUMN {ddl}")
        except sqlite3.OperationalError:
            pass
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS trials (
            user_id INTEGER PRIMARY KEY,
            started_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS alert_baseline (
            alert_id INTEGER NOT NULL,
            ticker TEXT NOT NULL,
            price REAL NOT NULL,
            PRIMARY KEY (alert_id, ticker)
        )
        """
    )
    conn.commit()


def set_baselines(conn: sqlite3.Connection, alert_id: int, prices: dict[str, float]) -> None:
    conn.executemany(
        "INSERT OR REPLACE INTO alert_baseline (alert_id, ticker, price) VALUES (?, ?, ?)",
        [(alert_id, t, p) for t, p in prices.items()],
    )
    conn.commit()


def get_baselines(conn: sqlite3.Connection, alert_id: int) -> dict[str, float]:
    rows = conn.execute(
        "SELECT ticker, price FROM alert_baseline WHERE alert_id=?", (alert_id,)
    ).fetchall()
    return {t: p for t, p in rows}


def get_alert(conn: sqlite3.Connection, alert_id: int):
    return conn.execute(
        "SELECT alert_id, user_id, chat_id, ticker, direction, threshold, base_price, kind, price_level "
        "FROM alerts WHERE alert_id=?",
        (alert_id,),
    ).fetchone()


def add_alert(
    conn: sqlite3.Connection,
    user_id: int,
    chat_id: int,
    ticker: str,
    direction: str,
    threshold: float,
    base_price: float | None = None,
    kind: str = "percent",
    price_level: float | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO alerts (user_id, chat_id, ticker, direction, threshold, created_at,
                            base_price, base_at, kind, price_level)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id, ticker, direction)
        DO UPDATE SET threshold=excluded.threshold, chat_id=excluded.chat_id,
                      base_price=excluded.base_price, base_at=excluded.base_at,
                      kind=excluded.kind, price_level=excluded.price_level,
                      last_sent_at=NULL
        """,
        (
            user_id,
            chat_id,
            ticker.upper(),
            direction,
            float(threshold),
            datetime.utcnow().isoformat(),
            base_price,
            datetime.utcnow().isoformat(),
            kind,
            price_level,
        ),
    )
    conn.commit()


def list_alerts(conn: sqlite3.Connection, user_id: int) -> list[tuple]:
    return conn.execute(
        "SELECT alert_id, ticker, direction, threshold, kind, price_level, active FROM alerts "
        "WHERE user_id=? ORDER BY alert_id",
        (user_id,),
    ).fetchall()


def delete_alert(conn: sqlite3.Connection, user_id: int, alert_id: int) -> None:
    conn.execute("DELETE FROM alerts WHERE user_id=? AND alert_id=?", (user_id, alert_id))
    conn.execute("DELETE FROM alert_baseline WHERE alert_id=?", (alert_id,))
    conn.execute("DELETE FROM alert_hits WHERE alert_id=?", (alert_id,))
    conn.commit()


def delete_all_alerts(conn: sqlite3.Connection, user_id: int) -> None:
    ids = [r[0] for r in conn.execute("SELECT alert_id FROM alerts WHERE user_id=?", (user_id,)).fetchall()]
    conn.execute("DELETE FROM alerts WHERE user_id=?", (user_id,))
    for aid in ids:
        conn.execute("DELETE FROM alert_baseline WHERE alert_id=?", (aid,))
        conn.execute("DELETE FROM alert_hits WHERE alert_id=?", (aid,))
    conn.commit()


def all_alerts(conn: sqlite3.Connection) -> list[tuple]:
    return conn.execute(
        "SELECT alert_id, user_id, chat_id, ticker, direction, threshold, last_sent_at, "
        "base_price, kind, price_level, active FROM alerts"
    ).fetchall()


def mark_alert_sent(conn: sqlite3.Connection, alert_id: int) -> None:
    conn.execute("UPDATE alerts SET last_sent_at=? WHERE alert_id=?", (datetime.utcnow().isoformat(), alert_id))
    conn.commit()


def deactivate_alert(conn: sqlite3.Connection, alert_id: int) -> None:
    conn.execute("UPDATE alerts SET active=0 WHERE alert_id=?", (alert_id,))
    conn.commit()


def trial_used(conn: sqlite3.Connection, user_id: int) -> bool:
    row = conn.execute("SELECT 1 FROM trials WHERE user_id=?", (user_id,)).fetchone()
    return row is not None


def record_trial(conn: sqlite3.Connection, user_id: int) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO trials (user_id, started_at) VALUES (?, ?)",
        (user_id, datetime.utcnow().isoformat()),
    )
    conn.commit()


def init_requests(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS requests (
            request_id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            text TEXT NOT NULL,
            created_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'new'
        )
        """
    )
    conn.commit()


def save_request(conn: sqlite3.Connection, user_id: int, chat_id: int, text: str) -> int:
    cur = conn.execute(
        "INSERT INTO requests (user_id, chat_id, text, created_at) VALUES (?, ?, ?, ?)",
        (user_id, chat_id, text, datetime.utcnow().isoformat()),
    )
    conn.commit()
    return cur.lastrowid


def list_requests(conn: sqlite3.Connection, limit: int = 10, only_open: bool = True) -> list[tuple]:
    where = "WHERE status != 'closed'" if only_open else ""
    return conn.execute(
        f"SELECT request_id, user_id, text, created_at, status FROM requests {where} "
        "ORDER BY request_id DESC LIMIT ?",
        (limit,),
    ).fetchall()


def count_closed_requests(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM requests WHERE status='closed'").fetchone()[0]


def get_request(conn: sqlite3.Connection, request_id: int):
    return conn.execute(
        "SELECT request_id, user_id, chat_id, text, created_at, status FROM requests WHERE request_id=?",
        (request_id,),
    ).fetchone()


def mark_request_answered(conn: sqlite3.Connection, request_id: int) -> None:
    conn.execute("UPDATE requests SET status='closed' WHERE request_id=?", (request_id,))
    conn.commit()


def latest_request_by_user(conn: sqlite3.Connection, user_id: int):
    return conn.execute(
        "SELECT request_id, user_id, chat_id, text, created_at, status FROM requests "
        "WHERE user_id=? ORDER BY request_id DESC LIMIT 1",
        (user_id,),
    ).fetchone()


def init_alert_hits(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS alert_hits (
            alert_id INTEGER NOT NULL,
            ticker TEXT NOT NULL,
            sent_at TEXT NOT NULL,
            PRIMARY KEY (alert_id, ticker)
        )
        """
    )
    conn.commit()


def recent_hits(conn: sqlite3.Connection, alert_id: int, since_iso: str) -> set[str]:
    rows = conn.execute(
        "SELECT ticker FROM alert_hits WHERE alert_id=? AND sent_at>=?", (alert_id, since_iso)
    ).fetchall()
    return {r[0] for r in rows}


def mark_hit(conn: sqlite3.Connection, alert_id: int, ticker: str, ts: str) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO alert_hits (alert_id, ticker, sent_at) VALUES (?, ?, ?)",
        (alert_id, ticker, ts),
    )
    conn.commit()