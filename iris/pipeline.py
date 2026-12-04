"""Poslovi: skeniranje (30 min), pregled sveta (~90 min), jutarnji pregled, kapitulacija. `tick` odlučuje šta je na redu.

Sva vremena poslednjih poslova su u SQLite meta tabeli, pa sve radi i posle restarta (GitHub Actions petlja).
"""
from __future__ import annotations

import asyncio
import logging
import random
import time
from datetime import datetime

from telegram.ext import Application

from . import brain, config, memory, scraper, sources
from .telegram_util import delovi

log = logging.getLogger("iris.pipeline")
_lock = asyncio.Lock()


async def posalji(app: Application, tekst: str):
    memory.add_message("assistant", tekst)  # da kasnije može da priča o onome što je sama poslala
    for deo in delovi(tekst):
        await app.bot.send_message(config.TELEGRAM_CHAT_ID, deo, disable_web_page_preview=True)


# ------------------------------------------------------------------ pomoćno
def _teme_fokus() -> tuple[list[tuple[str, str]] | None, str]:
    """Ako sam uveče izabrao 3 teme za danas: Tavily upiti po temama + ograničenje za izbor priča."""
    teme = memory.aktivne_teme()
    if not teme:
        return None, ""
    fokus = ("OGRANIČENJE: za danas sam izabrao samo ove teme: " + "; ".join(t["naslov"] for t in teme) +
             ". Biraj ISKLJUČIVO priče koje se tiču njih. Sve ostalo ignoriši (veliku breaking vest javlja posebno skeniranje).")
    return [(t["naslov"], t["upit"]) for t in teme], fokus


async def _kandidati(max_age_h: float, tavily_upiti=None) -> list[dict]:
    rss, tavily, tvitovi = await asyncio.gather(
        sources.rss_vesti(max_age_h=max_age_h, po_feedu=6), sources.tavily_vesti(upiti=tavily_upiti), sources.x_viralno()
    )
    poslato = memory.sent_urls()
    videno, out = set(), []
    for k in tavily + rss + tvitovi:
        if k["url"] not in poslato and k["url"] not in videno:
            videno.add(k["url"])
            out.append(k)
    log.info("Kandidata: %d (rss %d, tavily %d, tvitova %d)", len(out), len(rss), len(tavily), len(tvitovi))
    return out


async def _objavi(app: Application, izbor: list[dict], vrsta: str):
    """Duboko čitanje: ceo tekst članka (ako scrape ne uspe ostaje isečak), pa analiza i slanje."""
    async def obogati(p: dict) -> dict:
        if p["tip"] == "vest":
            pun = await scraper.procitaj_clanak(p["url"])
            if len(pun) > 400:
                p = {**p, "tekst": pun}
        return p

    izbor = list(await asyncio.gather(*(obogati(p) for p in izbor)))
    poruka = await brain.objavi_price(izbor, vrsta)
    for p in izbor:  # čuvamo tek kad je analiza uspela
        memory.save_story(p["url"], p["naslov"], p["tema"], p["izvor"], p["tekst"])
    await posalji(app, poruka)


async def _tiho(app: Application, kandidati: list[dict], povod: str, force: bool):
    if force or time.time() - memory.meta_ts("tiho_ts") >= config.QUIET_PAUSE_MIN * 60:
        await posalji(app, await brain.tihi_komentar([k["naslov"] for k in kandidati], povod))
        memory.set_meta("tiho_ts", time.time())
    else:
        log.info("Ništa posebno, a nedavno sam već javila - ćutim.")


# ------------------------------------------------------------------- poslovi
async def skeniraj(app: Application):
    """Svakih ~30 min: besplatni RSS, javi samo ako je nešto stvarno veliko."""
    memory.set_meta("scan_ts", time.time())
    poslato = memory.sent_urls()
    skenirano = memory.scanned_urls()
    nove = [i for i in await sources.rss_vesti(max_age_h=3, po_feedu=8)
            if i["url"] not in skenirano and i["url"] not in poslato][:50]
    if not nove:
        return
    if time.time() - memory.meta_ts("hitno_ts") < config.ALERT_PAUSE_MIN * 60:
        memory.mark_scanned([i["url"] for i in nove])
        log.info("Skeniranje: %d novih, ali hitno sam već javila pre kratko - preskačem.", len(nove))
        return
    hitno = await brain.oceni_hitno(nove, memory.recent_titles())
    memory.mark_scanned([i["url"] for i in nove])  # tek posle uspešne ocene
    log.info("Skeniranje: %d novih, hitnih %d", len(nove), len(hitno))
    if hitno:
        await _objavi(app, hitno[:1], "hitno")
        memory.set_meta("hitno_ts", time.time())


async def pregled(app: Application, force: bool = False):
    """Svakih ~2 h: najbitnije teme (ili samo moje 3 izabrane), ili povremeno kratka opaska ako je mirno."""
    memory.set_meta("pregled_ts", time.time())
    upiti, fokus = _teme_fokus()
    kandidati = await _kandidati(max_age_h=6, tavily_upiti=upiti)
    izbor = await brain.izaberi_price(kandidati, config.STORIES_PER_CYCLE, memory.recent_titles(), fokus)
    if izbor:
        await _objavi(app, izbor, "pregled")
    else:  # mirno: opaska samo ako je ručno traženo ili je prošlo dovoljno vremena (ne spamujemo)
        await _tiho(app, kandidati, "redovan pregled", force)


async def jutro(app: Application):
    """Jutarnji pregled: šta se desilo preko noći u svetu + u Srbiji (uključujući Novi Sad)."""
    memory.set_meta("pregled_ts", time.time())
    upiti, fokus = _teme_fokus()
    kandidati = await _kandidati(max_age_h=14, tavily_upiti=upiti)
    izbor = await brain.izaberi_price(kandidati, config.STORIES_PER_CYCLE, memory.recent_titles(), fokus)
    poslato = memory.sent_urls() | {p["url"] for p in izbor}
    srb = [i for i in await sources.rss_vesti(max_age_h=14, po_feedu=8, feedovi=sources.SRBIJA_FEEDOVI)
           if i["url"] not in poslato]
    izbor_srb = await brain.izaberi_price(
        srb, 3, memory.recent_titles(),
        "Ovo su vesti iz SRBIJE preko noći. Izaberi do 3 najvažnije (politika, privreda/dinar/cene, bezbednost, "
        "i obavezno sve što se tiče Novog Sada), bez crne hronike i sitnica.") if srb else []
    izbor += izbor_srb
    if izbor:
        await _objavi(app, izbor, "jutro")
    else:
        await _tiho(app, kandidati, "jutarnji pregled", True)


async def kapitulacija(app: Application):
    log.info("Kapitulacija...")
    await posalji(app, await brain.kapitulacija(memory.today_stories(), memory.earlier_stories(2)))
    try:  # pitanje za sutra ide kao posebna poruka; ako pukne, kapitulacija je svejedno stigla
        poruka, teme = await brain.ponudi_teme(memory.today_stories())
        memory.ponudi_teme(teme)
        await asyncio.sleep(3)
        await posalji(app, poruka)
    except Exception:
        log.exception("Ponuda tema za sutra pala")


async def javi_se(app: Application):
    """Javljanje bez vesti: pitanje, zapažanje ili zadirkivanje."""
    t = time.time()
    memory.set_meta("ping_ts", t)
    dan = memory.danas()
    n = int(memory.get_meta("ping_n", "0")) if memory.get_meta("ping_dan") == dan else 0
    memory.set_meta("ping_dan", dan)
    memory.set_meta("ping_n", n + 1)
    await posalji(app, await brain.javi_se(random.choice(["pitanje", "pitanje", "zapazanje", "zadirkivanje"])))


def _vreme_za_javljanje(now: float, h: int) -> bool:
    if not (config.MORNING_HOUR + 2 <= h < config.DIGEST_HOUR):
        return False
    n = int(memory.get_meta("ping_n", "0")) if memory.get_meta("ping_dan") == memory.danas() else 0
    return (n < config.PING_MAX_DAY
            and now - memory.meta_ts("ping_ts") >= config.PING_MIN * 60
            and now - memory.meta_ts("pregled_ts") >= 40 * 60      # ne odmah posle pregleda
            and now - memory.meta_ts("user_ts") >= 30 * 60         # ne usred razgovora
            and random.random() < 0.15)                              # tick je na 5 min, pa je ovo "negde u narednih ~30-40 min"


# ---------------------------------------------------------------------- tick
async def sa_lockom(korutina_fn, *args, **kw):
    async with _lock:
        return await korutina_fn(*args, **kw)


async def tick(app: Application):
    """Poziva se na ~5 min. Odlučuje šta je na redu (jedan posao po tick-u)."""
    if _lock.locked():
        return
    async with _lock:
        now = time.time()
        if now < memory.meta_ts("pauza_do"):
            return
        t = datetime.now(config.TZ)
        h, dan = t.hour, memory.danas()
        try:
            if h >= config.MORNING_HOUR and memory.get_meta("jutro_dan") != dan:
                memory.set_meta("jutro_dan", dan)
                if h < 12:  # ako je bot bio ugašen cele jutro, ne šaljemo "dobro jutro" u 15h
                    await jutro(app)
                    return
            if h >= config.DIGEST_HOUR and memory.get_meta("veče_dan") != dan:
                memory.set_meta("veče_dan", dan)
                await kapitulacija(app)
                return
            if config.MORNING_HOUR <= h < config.DIGEST_HOUR and \
                    now - memory.meta_ts("pregled_ts") >= config.DIGEST_MIN * 60:
                await pregled(app)
                return
            if config.MORNING_HOUR <= h < config.ACTIVE_TO and \
                    now - memory.meta_ts("scan_ts") >= config.SCAN_MIN * 60:
                await skeniraj(app)
                return
            if _vreme_za_javljanje(now, h):
                await javi_se(app)
        except Exception:
            log.exception("Posao pao")
            memory.set_meta("pauza_do", now + 15 * 60)  # ne udaramo u istu grešku svakih 5 min
            if now - memory.meta_ts("greska_javljena") > 3 * 3600:
                memory.set_meta("greska_javljena", now)
                try:
                    await app.bot.send_message(config.TELEGRAM_CHAT_ID,
                                               "Zapela mi je pretraga. Probaću opet za 15 minuta, ne moraš ništa da radiš.")
                except Exception:
                    pass
