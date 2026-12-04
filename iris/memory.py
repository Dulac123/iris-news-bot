"""SQLite memorija: razgovor tekućeg dana, poslate priče, već skenirani linkovi, i meta (vremena poslednjih poslova)."""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime

from . import config


def danas() -> str:
    return datetime.now(config.TZ).date().isoformat()


def _db() -> sqlite3.Connection:
    con = sqlite3.connect(config.DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def init():
    with _db() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS messages(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                day TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL, ts REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS idx_msg_day ON messages(day, id);
            CREATE TABLE IF NOT EXISTS stories(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                day TEXT NOT NULL, url TEXT NOT NULL UNIQUE, title TEXT, topic TEXT,
                source TEXT, text TEXT, ts REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS idx_story_day ON stories(day, id);
            CREATE TABLE IF NOT EXISTS scanned(url TEXT PRIMARY KEY, ts REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
            """
        )
        now = time.time()
        c.execute("DELETE FROM messages WHERE ts < ?", (now - 3 * 86400,))
        c.execute("DELETE FROM stories WHERE ts < ?", (now - 7 * 86400,))
        c.execute("DELETE FROM scanned WHERE ts < ?", (now - 3 * 86400,))


# ---- meta -----------------------------------------------------------------
def get_meta(k: str, default: str = "") -> str:
    with _db() as c:
        r = c.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return r["v"] if r else default


def set_meta(k: str, v) -> None:
    with _db() as c:
        c.execute("INSERT INTO meta(k, v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))


def meta_ts(k: str) -> float:
    try:
        return float(get_meta(k, "0"))
    except ValueError:
        return 0.0


# ---- razgovor -------------------------------------------------------------
def add_message(role: str, content: str):
    with _db() as c:
        c.execute(
            "INSERT INTO messages(day, role, content, ts) VALUES (?,?,?,?)",
            (danas(), role, content, time.time()),
        )


def today_messages(limit: int = config.MAX_CHAT_MESSAGES) -> list[dict]:
    with _db() as c:
        rows = c.execute(
            "SELECT role, content FROM messages WHERE day=? ORDER BY id DESC LIMIT ?",
            (danas(), limit),
        ).fetchall()
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]


def clear_today():
    with _db() as c:
        c.execute("DELETE FROM messages WHERE day=?", (danas(),))


# ---- poslate priče --------------------------------------------------------
def sent_urls() -> set[str]:
    with _db() as c:
        return {r["url"] for r in c.execute("SELECT url FROM stories")}


def save_story(url: str, title: str, topic: str, source: str, text: str):
    with _db() as c:
        c.execute(
            "INSERT OR IGNORE INTO stories(day, url, title, topic, source, text, ts) VALUES (?,?,?,?,?,?,?)",
            (danas(), url, title, topic, source, text[:4000], time.time()),
        )


def today_stories(limit: int | None = None) -> list[dict]:
    q = "SELECT url, title, topic, source, text FROM stories WHERE day=? ORDER BY id DESC"
    args: tuple = (danas(),)
    if limit:
        q += " LIMIT ?"
        args += (limit,)
    with _db() as c:
        return [dict(r) for r in c.execute(q, args).fetchall()]


def earlier_stories(days: int = 2, limit: int = 40) -> list[dict]:
    """Priče iz prethodnih `days` dana (bez današnjih), najnovije prvo - za večernji rezime."""
    from datetime import timedelta
    od = (datetime.now(config.TZ).date() - timedelta(days=days)).isoformat()
    with _db() as c:
        rows = c.execute("SELECT day, url, title, topic, source, text FROM stories WHERE day>=? AND day<? "
                         "ORDER BY id DESC LIMIT ?", (od, danas(), limit)).fetchall()
    return [dict(r) for r in rows]


def today_titles() -> list[str]:
    return [s["title"] for s in today_stories() if s.get("title")]


def recent_titles(hours: float = 36, limit: int = 40) -> list[str]:
    """Naslovi već poslatih priča, NAJNOVIJI PRVO, preko ponoći (da jutro ne ponovi ono što je javljeno uveče)."""
    with _db() as c:
        rows = c.execute("SELECT title FROM stories WHERE ts > ? AND title != '' ORDER BY id DESC LIMIT ?",
                         (time.time() - hours * 3600, limit)).fetchall()
    return [r["title"] for r in rows]


# ---- skenirani linkovi (hitne vesti) --------------------------------------
def scanned_urls() -> set[str]:
    with _db() as c:
        return {r["url"] for r in c.execute("SELECT url FROM scanned")}


def mark_scanned(urls):
    with _db() as c:
        c.executemany("INSERT OR IGNORE INTO scanned(url, ts) VALUES (?,?)", [(u, time.time()) for u in urls])


# ---- teme za sutra (večernji izbor 3 od 6) --------------------------------
def _json_meta(k: str) -> dict:
    try:
        d = json.loads(get_meta(k, "{}"))
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


def _sutra() -> str:
    from datetime import timedelta
    return (datetime.now(config.TZ).date() + timedelta(days=1)).isoformat()


def ponudi_teme(teme: list[dict]) -> None:
    """Zapamti ponuđenih 6 tema; izbor važi za sutrašnji dan."""
    set_meta("izbor_json", json.dumps({"za": _sutra(), "ponudjene": teme}, ensure_ascii=False))


def ceka_izbor() -> list[dict]:
    """Ponuđene teme ako još čekamo moj izbor (važi do kraja dana za koji su ponuđene)."""
    d = _json_meta("izbor_json")
    return d.get("ponudjene", []) if d.get("za", "") >= danas() else []


def sacuvaj_izbor(teme: list[dict]) -> None:
    d = _json_meta("izbor_json")
    set_meta("teme_json", json.dumps({"za": d.get("za", danas()), "teme": teme}, ensure_ascii=False))
    set_meta("izbor_json", "{}")


def aktivne_teme() -> list[dict]:
    """Moje 3 izabrane teme, ali samo na dan za koji važe."""
    d = _json_meta("teme_json")
    return d.get("teme", []) if d.get("za") == danas() else []
