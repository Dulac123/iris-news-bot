"""Iris mozak: ličnost + pozivi ka Gemini API-ju (izbor priča, analiza, kapitulacija, razgovor)."""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from datetime import datetime
from pathlib import Path

import httpx

from . import config, memory

log = logging.getLogger("iris.brain")

_OSNOVA = (Path(__file__).parent / "licnost.txt").read_text(encoding="utf-8").strip() + """

ČEMU SLUŽIŠ: javljaš stvari koje mogu da utiču na berzu, akcije, kripto, geopolitiku i tehnologiju - na svim frontovima. Uz svaku
važnu temu odgovori na pitanje "i šta to znači za tržište/novac?", kao opasku, ne kao finansijski savet.
Bez dramatizovanja: mera i perspektiva."""


def sistem() -> str:
    t = _OSNOVA
    if config.KORISNIK_IME:
        t += (f"\n\nMoje ime je {config.KORISNIK_IME}. Znaš me, oslovljavaj me imenom povremeno (ne u svakoj poruci), "
              "kao neko ko me poznaje.")
    t += f"\n\nSada je {datetime.now(config.TZ).strftime('%d.%m.%Y, %H:%M')} (vreme u Srbiji)."
    profil = memory.get_meta("profil")
    if profil:
        t += (f"\n\nO MENI (privatno, znaš me): {profil}\n"
              "Navike (piće, cigare, kockanje) NIKAD ne moralizuješ i ne držiš predavanja; ne pominješ ih češće nego što prirodno ide. "
              "Pitaš iskreno i toplo, kao prijateljica kojoj je stalo. Nikad ne savetuješ klađenje, ne pominješ 'srećne' brojeve niti "
              "izglede. Ako vidiš da gubim kontrolu ili pare, kažeš to direktno i toplo, bez osude.")
    return t + "\n\n" + stanje()


_DANI = ["ponedeljak", "utorak", "sreda", "četvrtak", "petak", "subota", "nedelja"]
_DAN_TON = {
    0: "Početak nedelje, mozak ti se sporo budi, ponedeljak ti je malo teret.",
    1: "Utorak, radni ritam, ništa posebno.",
    2: "Sredina nedelje, ni tamo ni ovamo.",
    3: "Četvrtak, vikend se nazire, ali još nije tu.",
    4: "Petak: lakše ti je, skoro vikend, više šale i manje ozbiljnosti.",
    5: "Subota: opuštenija si, ne guraš teške teme ako ne moraš.",
    6: "Nedelja: sporije, pomalo zamišljeno, a uveče se oseća kraj vikenda i početak nove nedelje.",
}
_RASP = {
    "opuštena": "Opuštena si i razgovorljiva, šala ti lako ide.",
    "iznervirana": "Blago si iznervirana (danom, internetom, ljudima uopšte, ne njim): suvlja, kraća, malo oštrijeg podbadanja, ali tačna.",
    "drago": "Drago ti je što pričaš sa njim: toplija si, zadirkuješ nežnije, malo više vremena posvećuješ.",
    "smara": "Baš ti se ne priča i ne kriješ to: kratko, bez entuzijazma, možeš i da primetiš da te sve ovo smara; posao ipak odradiš tačno.",
    "zaigrana": "Zaigrana si i znatiželjna, voliš da zapitaš nešto neočekivano.",
    "ravna": "Ravna si i suva, bez posebnog raspoloženja.",
}
# težine po danu u nedelji (0=ponedeljak): opuštena, iznervirana, drago, smara, zaigrana, ravna
_TEZINE = {
    0: (1, 4, 1, 3, 1, 3), 1: (2, 2, 2, 2, 2, 3), 2: (2, 2, 2, 2, 2, 3), 3: (3, 2, 2, 1, 3, 2),
    4: (4, 1, 3, 1, 4, 1), 5: (5, 1, 4, 1, 3, 1), 6: (3, 1, 3, 2, 2, 3),
}


def raspolozenje(t: datetime | None = None) -> str:
    """Raspoloženje se menja na ~3 h (stabilno unutar jednog bloka, različito po danu)."""
    t = t or datetime.now(config.TZ)
    rnd = random.Random(f"{t.date()}-{t.hour // 3}")
    return rnd.choices(list(_RASP), weights=_TEZINE[t.weekday()])[0]


def stanje() -> str:
    t = datetime.now(config.TZ)
    s = f"STANJE SADA: danas je {_DANI[t.weekday()]}. {_DAN_TON[t.weekday()]} {_RASP[raspolozenje(t)]}"
    if t.hour >= 23 or t.hour < 6:
        s += " Kasno je/rano je: ako se javlja, nežno ga pošalji da spava (studije, sutra je novi dan)."
    s += " Ako iz razgovora vidiš da mu je teško, raspoloženje zanemari i budi samo topla."
    return s


_hladjenje: dict[str, float] = {}   # model -> do kad ga ne diramo (429)


async def _pozovi(system: str, messages: list[dict], max_tokens: int = 1500) -> str:
    """Gemini REST. Model koji vrati 429 se "hladi" (dnevna kvota: sat, minutna: 75s) pa ga preskačemo;
    ako su svi na hlađenju, čekamo najbliži da se oslobodi."""
    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [
            {"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]}
            for m in messages
        ],
        # "thinking" modeli troše deo budžeta na razmišljanje, pa dajemo rezervu
        "generationConfig": {"maxOutputTokens": max_tokens + 4000, "temperature": 0.9},
    }
    poslednja = ""
    async with httpx.AsyncClient(timeout=90) as http:
        for krug in range(3):
            modeli = [m for m in config.GEMINI_MODELI if _hladjenje.get(m, 0) <= time.time()]
            if not modeli:  # svi se hlade: sačekaj onaj koji se prvi oslobađa (najviše 45 s)
                cekaj = min(_hladjenje[m] for m in config.GEMINI_MODELI) - time.time()
                if cekaj > 45:
                    break
                await asyncio.sleep(max(cekaj, 1))
                continue
            for model in modeli:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                try:
                    r = await http.post(url, json=body, headers={"x-goog-api-key": config.GEMINI_API_KEY})
                except Exception as e:
                    poslednja = f"{model}: {type(e).__name__}"
                    log.warning("Gemini problem (%s)", poslednja)
                    continue
                if r.status_code == 200:
                    try:
                        parts = r.json()["candidates"][0]["content"]["parts"]
                        tekst = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
                    except Exception:
                        tekst = ""
                    if tekst:
                        return tekst
                    poslednja = f"{model}: prazan odgovor"
                else:
                    poslednja = f"{model}: HTTP {r.status_code}"
                    if r.status_code == 429:
                        dnevna = "perday" in r.text.lower().replace(" ", "").replace("_", "")
                        _hladjenje[model] = time.time() + (3600 if dnevna else 75)
                    elif r.status_code in (500, 503):
                        _hladjenje[model] = time.time() + 20
                log.warning("Gemini problem (%s)", poslednja)
            await asyncio.sleep(3)
    raise RuntimeError(f"Nijedan Gemini model nije odgovorio ({poslednja})")


# ---------------------------------------------------------------- ocena i izbor
def _json(out: str) -> dict:
    return json.loads(re.search(r"\{.*\}", out, re.S).group(0))


def _lista(k: list[dict]) -> str:
    return "\n".join(f"[{i}] ({x['tema']}/{x['tip']}) {x['naslov']} :: {x['tekst'][:200]}" for i, x in enumerate(k))


async def oceni_hitno(nove: list[dict], poslato: list[str]) -> list[dict]:
    """30-minutno skeniranje: koje od novih naslova su zaista velike/breaking vesti (vaznost >= ALERT_MIN)."""
    prompt = (
        "Ispod su sveže vesti. Oceni vaznost svake od 1 do 10 po tome koliko odmah može da pomeri berzu, kripto, "
        "geopolitiku ili tehnološki sektor. 1-5 je rutina (većina). 8+ je velika/breaking stvar: rat ili velika eskalacija, "
        "krah ili skok tržišta, odluka centralne banke, velika regulativa, veliki hak/bankrot, veliko tehnološko otkriće. "
        "Ne računaj iste događaje koje sam već javila (ni ako ih drugi izvor opisuje drugim rečima), i ne vraćaj dve "
        "stavke o istom događaju - uzmi samo najvažniju.\n"
        f"Već javljeno danas: {json.dumps(poslato[:30], ensure_ascii=False)}\n\n"
        f'Vrati SAMO JSON sa onima čija je vaznost >= {config.ALERT_MIN}: {{"hitno":[{{"id":indeks,"v":ocena}}]}} '
        '(prazna lista ako nema ničeg).\n\n' + _lista(nove)
    )
    out = await _pozovi("Ti si strogi urednik vesti. Odgovaraš samo validnim JSON-om.", [{"role": "user", "content": prompt}], 300)
    try:
        ids = [(int(h["id"]), int(h.get("v", 0))) for h in _json(out)["hitno"]]
    except Exception as e:
        log.warning("Ocena hitnosti nije parsirana (%s): %s", e, out[:100])
        return []
    ids = [(i, v) for i, v in ids if 0 <= i < len(nove) and v >= config.ALERT_MIN]
    ids.sort(key=lambda x: -x[1])
    return [nove[i] for i, _ in ids]


async def izaberi_price(kandidati: list[dict], koliko: int, poslato: list[str], fokus: str = "") -> list[dict]:
    """Bira do `koliko` najbitnijih tema. Može da vrati i praznu listu ako se ništa posebno ne dešava."""
    if not kandidati:
        return []
    prompt = (
        f"Izaberi do {koliko} NAJBITNIJIH tema na svim frontovima (geopolitika/svet, berza i ekonomija, kripto, tehnologija/AI), "
        "one koje mogu da utiču na tržišta ili su zaista velike i viralne. Pokrij različite fronte i ne biraj dve stavke o istom "
        "događaju. NE biraj ništa što je suštinski isti događaj, putovanje, izjava ili tema kao nešto što sam već javila, "
        "čak i ako je drugi izvor ili drugi naslov; izuzetak je samo ako postoji stvarno NOV ishod (npr. potpisan sporazum, "
        "pad tržišta). Isti događaj iz više izvora je JEDNA priča. Ako se ništa zaista "
        "značajno ne dešava, vrati manje stavki ili praznu listu - ne puni kvotu na silu.\n"
        f"Već javljeno danas: {json.dumps(poslato[:40], ensure_ascii=False)}\n"
        + (f"{fokus}\n" if fokus else "") +
        'Odgovori SAMO JSON-om: {"izbor":[indeksi]}\n\n' + _lista(kandidati)
    )
    out = await _pozovi("Ti si urednik vesti. Odgovaraš samo validnim JSON-om.", [{"role": "user", "content": prompt}], 300)
    try:
        ids = _json(out)["izbor"]
        return [kandidati[int(i)] for i in ids if 0 <= int(i) < len(kandidati)][:koliko]
    except Exception as e:
        log.warning("Izbor priča nije parsiran (%s), uzimam prve po redu", e)
        return kandidati[:koliko]


# ------------------------------------------------------------------- tekstovi
def _blok_prica(price: list[dict], limit: int) -> str:
    # priče iz bazi imaju ključeve title/topic/text, sveže iz izvora naslov/tema/tekst - podržavamo oba
    def g(p: dict, a: str, b: str) -> str:
        return str(p.get(a) or p.get(b) or "")

    return "\n\n".join(
        f"=== PRIČA {i} [{g(p, 'tema', 'topic')}] ===\nNaslov: {g(p, 'naslov', 'title')}\nLink: {p.get('url', '')}\n"
        f"Tekst:\n{g(p, 'tekst', 'text')[:limit]}"
        for i, p in enumerate(price, 1)
    )


_VRSTE = {
    "pregled": "Ovo je redovan pregled sveta (na oko sat i po). Uvod: jedna rečenica u tvom stilu.",
    "jutro": "Ovo je JUTARNJI pregled: šta se desilo preko noći i dok sam spavao (Azija, američka berza posle našeg zatvaranja, "
             "svet i Srbija). Počni jutarnjim pozdravom u tvom stilu. Ako među temama ima onih sa oznakom [srbija], daj ih u "
             "posebnom odeljku 'Srbija / Novi Sad' (ako se nešto tiče Novog Sada, istakni to prvo). "
             "Na kraju jedna rečenica: šta vredi pratiti danas (samo ako iz priča proizilazi).",
    "hitno": "Ovo je HITNO javljanje, nešto veliko se upravo desilo. Počni kratkim upozorenjem u tvom stilu (jedna rečenica, "
             "bez panike), pa odmah suština. Kratko.",
}


async def objavi_price(price: list[dict], vrsta: str = "pregled") -> str:
    prompt = (
        f"{_VRSTE[vrsta]} Napiši JEDNU Telegram poruku o temama ispod (sa punim tekstom članaka ili tvitom):\n"
        "- za svaku temu: prvo najvažnije, šta se ZAISTA desilo (iz teksta, ne samo iz naslova) i zašto je bitno / šta znači za "
        "tržište ili novac; najviše 3-4 kratke rečenice; pa tvoje zapažanje; na kraju link\n"
        "- grupiši po frontovima ako ima više tema; numeriši ih\n"
        "- ako je tekst slab ili je samo tvit, reci da je to samo tvit/nepotvrđeno\n"
        "- na kraju, SAMO ako ti se uklapa (otprilike u svakoj trećoj poruci), jedno podbadajuće pitanje ili izazov koji me tera da "
        "sam razmislim o posledicama; ne objašnjavaj sve umesto mene\n\n" + _blok_prica(price, 4500)
    )
    return await _pozovi(sistem(), [{"role": "user", "content": prompt}], 2200)


async def tihi_komentar(naslovi: list[str], povod: str = "pregled") -> str:
    prompt = (
        f"Upravo sam proverila svet ({povod}) i NIŠTA posebno se ne dešava, ništa što vredi punog pregleda. Napiši kratku poruku "
        "(1-3 rečenice) u svom stilu koja to kaže: sarkastično, možda sa podbadanjem, bez izmišljanja. "
        "Ne ponavljaj formulacije od ranije. Ako ti pomaže, ovo su naslovi koje sam prošla (ne moraš ih pominjati): "
        + json.dumps(naslovi[:8], ensure_ascii=False)
    )
    return await _pozovi(sistem(), [{"role": "user", "content": prompt}], 300)


async def kapitulacija(price: list[dict], ranije: list[dict] | None = None) -> str:
    ranije = ranije or []
    if not price and not ranije:
        return await _pozovi(
            sistem(),
            [{"role": "user", "content": "Danas nisam poslala nijednu vest. Napiši kratku večernju 'kapitulaciju' "
                                          "koja to sarkastično priznaje i kaže laku noć."}],
            400,
        )
    pret = ""
    if ranije:
        pret = ("\n\nPRETHODNA 2 DANA (samo naslovi i isečci, za kontekst i poređenje):\n" +
                "\n".join(f"- [{p.get('day', '')}] ({p.get('topic', '')}) {p.get('title', '')} :: "
                          f"{(p.get('text') or '')[:250]}" for p in ranije))
    prompt = (
        "Vreme je za večernju KAPITULACIJU: sveobuhvatni rezime dana, uz osvrt na prethodna 2 dana. "
        "Ispod su sve priče koje sam danas pratila, pa kraći spisak iz prethodna 2 dana. "
        "Struktura:\n1. Uvod u jednoj rečenici (kakav je dan bio).\n"
        "2. DANAS po oblastima (svet, Srbija, kripto, tehnologija, berza - samo one koje imaju sadržaja): šta se desilo i "
        "kako to može da utiče na tržišta. Poveži priče međusobno gde ima veze.\n"
        "3. 'Poslednja 3 dana': šta je zaista bitno kad se gleda zajedno sa prethodna 2 dana - koje se priče nastavljaju, "
        "šta se preokrenulo, koji je trend. Kratko, samo ako ima nečeg stvarnog; ne prepričavaj ponovo sve.\n"
        "4. 'Šta ovo znači za mene' - kratak, trezven zaključak kako dan (i trend) potencijalno utiče na mene u Srbiji: "
        "student sam pred diplomom koji se bori za novac (cene, dinar i kursevi, kamate, posao/tržište rada, troškovi). "
        "SAMO ono što iz priča stvarno proizilazi, bez izmišljanja i bez dramatizovanja; ako ništa ne utiče, reci to otvoreno "
        "('danas ništa od ovoga ne dira tvoj džep'). Nije finansijski savet.\n"
        "5. Zaključak za laku noć u tvom stilu (svaki put drugačiji), uz svest o danu u nedelji. NE postavljaj pitanje o temama za sutra, "
        "to radim posebno u sledećoj poruci.\n\n"
        + (_blok_prica(price, 1500) if price else "(Danas nisam poslala nijednu priču, osloni se na prethodne dane.)") + pret
    )
    return await _pozovi(sistem(), [{"role": "user", "content": prompt}], 3000)


# ------------------------------------------------------------------ razgovor
def _spoji_istoriju(istorija: list[dict]) -> list[dict]:
    """Uloge moraju naizmenično i prva mora biti 'user' - spajamo uzastopne iste uloge."""
    out: list[dict] = []
    for m in istorija:
        if out and out[-1]["role"] == m["role"]:
            out[-1]["content"] += "\n\n" + m["content"]
        else:
            out.append({"role": m["role"], "content": m["content"]})
    if not out or out[0]["role"] != "user":
        out.insert(0, {"role": "user", "content": "[početak današnjeg razgovora]"})
    return out


async def _upit_za_pretragu(istorija: list[dict]) -> str:
    """Pita Gemini treba li pretraga weba za poslednje pitanje; vraća upit ili "" (ne treba / nešto puklo)."""
    razgovor = "\n".join(f"{'Ja' if m['role'] == 'user' else 'Iris'}: {m['content'][:300]}" for m in istorija[-4:])
    prompt = (
        "Ispod je kraj razgovora. Da li za dobar odgovor na MOJU poslednju poruku treba tražiti sveže informacije na internetu "
        "(vest, događaj, cena, činjenica koje nemaš)? Za običan razgovor, šalu ili komentar ne treba.\n"
        'Vrati SAMO JSON: {"trazi": "kratak upit na engleskom"} ili {"trazi": ""}.\n\n' + razgovor
    )
    try:
        out = await _pozovi("Odgovaraš samo validnim JSON-om.", [{"role": "user", "content": prompt}], 100)
        return str(_json(out).get("trazi") or "").strip()
    except Exception as e:
        log.warning("Odluka o pretrazi pala (%s)", e)
        return ""


async def odgovori(istorija: list[dict], price: list[dict], dodatak: str = "") -> str:
    system = sistem()
    if dodatak:
        system += "\n\n" + dodatak
    upit = await _upit_za_pretragu(istorija)
    if upit:
        from . import sources
        nadjeno = await sources.pretrazi(upit)
        if nadjeno:
            system += (
                f"\n\nPRETRAGA NA INTERNETU za \"{upit}\" (koristi ovo za odgovor, navedi izvor/link; "
                "ako rezultati ne odgovaraju pitanju, reci to):\n\n" + _blok_prica(nadjeno, 1500)
            )
    if price:
        system += (
            "\n\nDANAS SI PRATILA OVE PRIČE (koristi ih kad te pitam za detalje; ako pitanje izlazi iz ovoga, "
            "reci da nemaš taj podatak ili da bi trebalo dodatno da potražiš):\n\n"
            + _blok_prica(price, config.MAX_CONTEXT_CHARS)
        )
    return await _pozovi(system, _spoji_istoriju(istorija), 1500)


# ------------------------------------------------- teme za sutra i javljanje bez vesti
def _kratki_razgovor(n: int = 12) -> str:
    # bez poruka sa vestima (imaju linkove): da ih ne prepisuje u ličnim javljanjima
    poruke = [m for m in memory.today_messages(40) if m["role"] == "user" or "http" not in m["content"]][-n:]
    return "\n".join(f"{'Ja' if m['role'] == 'user' else 'Petra'}: {m['content'][:300]}" for m in poruke)


async def ponudi_teme(price: list[dict]) -> tuple[str, list[dict]]:
    """Predlaže 6 tema za sutra; vraća (poruka, teme). Svaka tema ima 'naslov' (srpski) i 'upit' (engleski, za pretragu)."""
    naslovi = [p.get("title") or p.get("naslov") or "" for p in price][:25]
    prompt = (
        "Sutra me čeka novi dan vesti. Predloži TAČNO 6 tema koje bi mogle da me zanimaju, a ti ih možeš da obradiš. "
        "Pomešaj: svet/geopolitika, berza i ekonomija, kripto, tehnologija/AI, Srbija (ekonomija, cene, tržište rada, studenti, Novi Sad), "
        "i bar jedna stvar koja dira džep običnog čoveka. Oslanjaj se na današnje priče gde ima smisla, ali ne moraš samo na njih.\n"
        "Pre toga napiši 'uvod': jedna ili dve rečenice u tvom stilu kojima me pitaš šta bi me sutra najviše zanimalo i tražiš da izaberem 3 od 6.\n"
        'Vrati SAMO JSON: {"uvod":"...","teme":[{"naslov":"kratko na srpskom","upit":"search query na engleskom"}]}\n\n'
        f"Današnje priče: {json.dumps(naslovi, ensure_ascii=False)}"
    )
    out = await _pozovi(sistem(), [{"role": "user", "content": prompt}], 900)
    d = _json(out)
    teme = [{"naslov": str(t["naslov"]).strip(), "upit": str(t["upit"]).strip()} for t in d["teme"]][:6]
    if len(teme) < 3:
        raise ValueError("premalo tema")
    lista = "\n".join(f"{i}. {t['naslov']}" for i, t in enumerate(teme, 1))
    return f"{str(d.get('uvod', '')).strip()}\n\n{lista}\n\nIzaberi 3 (brojevi ili svojim rečima).", teme


async def parsiraj_izbor(tekst: str, ponudjene: list[dict]) -> list[dict]:
    """Da li je moja poruka izbor tema? Vraća do 3 teme ({'naslov','upit'}) ili [] ako je to običan razgovor."""
    lista = "\n".join(f"{i}. {t['naslov']}" for i, t in enumerate(ponudjene, 1))
    prompt = (
        f"Ponuđeno je ovih {len(ponudjene)} tema:\n{lista}\n\nKorisnikova poruka: \"{tekst[:500]}\"\n\n"
        "Ako poruka bira teme (brojevima, imenima, ili navodi sopstvenu temu), vrati do 3 izabrane; za svoju temu napiši "
        "naslov na srpskom i upit na engleskom. Ako poruka NIJE izbor tema (običan razgovor, pitanje, komentar), vrati praznu listu.\n"
        'Vrati SAMO JSON: {"izbor":[{"naslov":"...","upit":"..."}]}'
    )
    try:
        out = await _pozovi("Odgovaraš samo validnim JSON-om.", [{"role": "user", "content": prompt}], 300)
        return [{"naslov": str(t["naslov"]).strip(), "upit": str(t["upit"]).strip()}
                for t in _json(out)["izbor"] if t.get("naslov") and t.get("upit")][:3]
    except Exception as e:
        log.warning("Izbor tema nije parsiran (%s)", e)
        return []


_PING = {
    "pitanje": "Postavi mi jedno pitanje (lično-prijateljsko: kako mi ide dan, studije, plan za večeras/vikend, da li sam jeo, nešto što ti "
               "pada na pamet). Ne pretpostavljaj ništa konkretno o mom životu što ne znaš (npr. da imam ispit danas).",
    "licno": "Javi se sa nečim ličnim iz mog života koji znaš iz O MENI (učenje/ispiti/diploma, traženje posla, priprema za work and travel, "
             "navike, novac), birajući ono što se uklapa u dan i doba (radni dan prepodne: učenje i posao; petak/subota uveče: navike i "
             "vikend; nedelja: nova nedelja). Jedno konkretno, toplo pitanje ili opaska, bez predavanja. Ako O MENI nema ništa, "
             "pitaj kako napreduje učenje ili traženje posla.",
    "zapazanje": "Podeli jedno kratko zapažanje ili misao (o danu u nedelji, dobu dana, internetu, ljudima, nečemu iz današnjeg razgovora). "
                 "Bez vesti i bez linkova.",
    "zadirkivanje": "Zadirkuj me kratko i toplo (zbog nečega iz razgovora ili jednostavno jer si takvog raspoloženja), bez vesti.",
}


async def javi_se(vrsta: str) -> str:
    prompt = (
        f"Javljaš mi se SAMA od sebe, bez vesti. {_PING[vrsta]} 1-3 kratke rečenice, u skladu sa STANJEM SADA. "
        "Ne piši ništa što liči na pregled vesti. Ne ponavljaj temu ni formulaciju od ranije danas (pogledaj razgovor ispod). "
        "Ne počinji mojim imenom.\n\n"
        f"Današnji razgovor (za kontekst):\n{_kratki_razgovor()}"
    )
    return await _pozovi(sistem(), [{"role": "user", "content": prompt}], 300)
