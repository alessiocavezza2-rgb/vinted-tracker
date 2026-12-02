"""Sentinella: avvisa su Telegram appena compare un'occasione COMPRA.

Il radar passa tre volte al giorno, ma un capo di marca sotto prezzo sparisce
in pochi minuti. La sentinella gira ogni ~10 minuti, legge solo la PRIMA
pagina (i 96 annunci piu' nuovi) di ogni ricerca del config, giudica quelli
mai visti con gli stessi riferimenti e le stesse soglie del radar e manda un
messaggio per ogni COMPRA. Non scrive nel database: il bot principale resta
l'unico a farlo.

Uso:
    python sentinella.py               # giro normale (vuole TELEGRAM_TOKEN e TELEGRAM_CHAT_ID)
    python sentinella.py --prova       # stampa invece di mandare, non salva lo stato
    python sentinella.py --test        # manda un solo messaggio di prova su Telegram

Stato: `sentinella_visti.json` (id gia' visti, con l'ora) - su GitHub sta nella
cache di Actions, non nel repo, cosi' non si fa un commit ogni 10 minuti.
"""
import argparse
import io
import json
import os
import random
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

import radar
import tracker

ROOT = Path(__file__).resolve().parent
STATO = ROOT / "sentinella_visti.json"
TIENI_ORE = 72          # dopo tre giorni un id visto si dimentica
VERDETTI_AVVISO = ("COMPRA",)
MAX_FOTO = 10           # un album Telegram ne tiene al massimo 10


def carica_stato():
    if not STATO.exists():
        return None          # primo giro: nessuna memoria
    try:
        return json.loads(STATO.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None


def salva_stato(visti):
    limite = (datetime.now(timezone.utc) - timedelta(hours=TIENI_ORE)).isoformat()
    visti = {k: v for k, v in visti.items() if v >= limite}
    STATO.write_text(json.dumps(visti), encoding="utf-8")


def telegram():
    token = os.environ.get("TELEGRAM_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        sys.exit("mancano TELEGRAM_TOKEN e/o TELEGRAM_CHAT_ID")
    return f"https://api.telegram.org/bot{token}", chat


def manda(testo):
    base, chat = telegram()
    r = requests.post(f"{base}/sendMessage",
                      data={"chat_id": chat, "text": testo, "parse_mode": "HTML",
                            "disable_web_page_preview": "false"}, timeout=30)
    if r.status_code != 200:
        print(f"Telegram HTTP {r.status_code}: {r.text[:200]}")
    return r.status_code == 200


def foto_annuncio(s, iid):
    """Le foto (800 px) dell'annuncio, nell'ordine del venditore.

    La pagina contiene anche le foto di altri capi (simili, stesso venditore):
    prendo solo il PRIMO elenco "photos", che e' quello dell'annuncio.
    """
    r = s.get(f"{tracker.CONFIG['site']}/items/{iid}", timeout=60)
    if r.status_code != 200:
        return []
    t = r.text
    i = t.find('photos\\":[')
    if i < 0:
        return []
    i += len('photos\\":[')
    livello, j = 1, i
    while livello and j < len(t):          # fine dell'elenco: la ] che lo chiude
        livello += {"[": 1, "]": -1}.get(t[j], 0)
        j += 1
    urls = re.findall(r'https://images1\.vinted\.net/t/[^"\\\s]+/f800/[^"\\\s]+', t[i:j])
    return list(dict.fromkeys(urls))[:MAX_FOTO]


def in_jpeg(dati):
    """Vinted da' solo WebP: lo converto, Telegram lo vuole come foto."""
    try:
        from PIL import Image
        out = io.BytesIO()
        Image.open(io.BytesIO(dati)).convert("RGB").save(out, "JPEG", quality=88)
        return out.getvalue()
    except Exception:
        return None


def manda_con_foto(s, iid, testo):
    """Album con le foto dell'annuncio e il testo sotto; se qualcosa va storto, solo testo."""
    jpeg = []
    for u in foto_annuncio(s, iid):
        try:
            r = requests.get(u, timeout=30)
        except requests.RequestException:
            continue
        if r.status_code == 200 and (j := in_jpeg(r.content)):
            jpeg.append(j)
    if not jpeg:
        return manda(testo)
    base, chat = telegram()
    media = [{"type": "photo", "media": f"attach://f{n}"} for n in range(len(jpeg))]
    media[0].update(caption=testo, parse_mode="HTML")
    files = {f"f{n}": (f"f{n}.jpg", j, "image/jpeg") for n, j in enumerate(jpeg)}
    r = requests.post(f"{base}/sendMediaGroup",
                      data={"chat_id": chat, "media": json.dumps(media)}, files=files, timeout=120)
    if r.status_code != 200:
        print(f"Telegram album HTTP {r.status_code}: {r.text[:200]} - mando solo il testo")
        return manda(testo)
    return True


def esc(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def messaggio(o):
    taglia = f" · taglia {esc(o['size'])}" if o.get("size") else ""
    return (f"🟢 <b>{o['verdetto']}</b> · {o['price']:.0f} €{taglia}\n"
            f"{esc(o['title'])} ({esc(o['brand'])}, {esc(o['condition'])})\n"
            f"Lo rivendi a ~{o['ricavo']:.0f} € · margine {o['margine']:.0f} € "
            f"· {o['moltiplicatore']:.1f}x\n"
            f"Riferimento: {esc(o['riferimento'])} ({o['n_venduti']} vendite reali)\n"
            f"Le foto le guardi tu: falsi e difetti il bot non li vede.\n"
            f"{tracker.CONFIG['site']}/items/{o['id']}")


def giudica(r, rif, fattori):
    info = radar.riferimento_per(r, rif)
    # Mai un avviso su una stima incerta: Alessio non ha altre fonti per
    # controllarla. Se il sottogruppo ha poche vendite (oggi: TNF Summit /
    # Gore-Tex, 12) giudico con il gruppo intero, che ne ha centinaia: piu'
    # prudente, perche' il sottogruppo esiste proprio perche' vale di piu'.
    while info and not info["solido"] and info.get("padre"):
        info = rif.get(info["padre"])
    if not info or not info["solido"]:
        return None
    ricavo, et, _ = radar.ricavo_taglia(info, r["size"], fattori)
    v, margine, molt = radar.verdetto(ricavo, r["price"])
    return {**r, "verdetto": v, "margine": margine, "moltiplicatore": molt,
            "ricavo": ricavo, "riferimento": info["nome"], "n_venduti": info["n_venduti"]}


def main():
    ap = argparse.ArgumentParser(description="Sentinella del VintedTracker")
    ap.add_argument("--prova", action="store_true", help="stampa invece di mandare")
    ap.add_argument("--test", action="store_true", help="manda un messaggio di prova")
    a = ap.parse_args()

    if a.test:
        # prova tutto il percorso, foto comprese, sull'annuncio piu' nuovo della prima ricerca
        s = tracker.session()
        q = tracker.CONFIG["queries"][0]
        params = [("order", "newest_first"), ("page", 1)]
        params += [("brand_ids[]", b) for b in q.get("brand_ids", [])]
        params += [("catalog[]", c) for c in q.get("catalog_ids", [])]
        r = s.get(f"{tracker.CONFIG['site']}/catalog", params=params, timeout=60)
        iid = next(iter(tracker.parse_items(r.text)), None)
        testo = ("✅ <b>Sentinella collegata.</b> Questo e' un annuncio qualsiasi, "
                 "solo per provare le foto: da ora ti scrivo qui le occasioni COMPRA.")
        if iid:
            testo += f"\n{tracker.CONFIG['site']}/items/{iid}"
        ok = manda_con_foto(s, iid, testo) if iid else manda(testo)
        sys.exit(0 if ok else 1)

    con = sqlite3.connect(radar.DB_PATH)
    righe = radar.carica(con)
    rif = radar.riferimenti(righe)
    fattori = radar.fattori_taglia(righe)
    nel_db = {r["id"] for r in righe}

    stato = carica_stato()
    primo_giro = stato is None
    visti = stato or {}
    adesso = datetime.now(timezone.utc).isoformat()

    s = tracker.session()
    nuovi = avvisi = 0
    for q in tracker.CONFIG["queries"]:
        params = [("order", "newest_first"), ("page", 1)]
        params += [("brand_ids[]", b) for b in q.get("brand_ids", [])]
        params += [("catalog[]", c) for c in q.get("catalog_ids", [])]
        if q.get("search_text"):
            params.append(("search_text", q["search_text"]))
        r = s.get(f"{tracker.CONFIG['site']}/catalog", params=params, timeout=60)
        if r.status_code != 200:
            print(f"{q['key']}: HTTP {r.status_code} - mi fermo per non farmi bloccare")
            break
        for iid, it in tracker.parse_items(r.text).items():
            if str(iid) in visti or iid in nel_db:
                continue
            visti[str(iid)] = adesso
            nuovi += 1
            if primo_giro:
                continue     # al primo giro imparo cosa c'e' gia', non avviso
            o = giudica({"id": iid, "query_key": q["key"], **it}, rif, fattori)
            if o and o["verdetto"] in VERDETTI_AVVISO:
                avvisi += 1
                if a.prova:
                    print(messaggio(o))
                    print(f"  foto: {len(foto_annuncio(s, iid))}", end="\n\n")
                else:
                    manda_con_foto(s, iid, messaggio(o))
                # la pagina dell'annuncio e' una richiesta in piu' a Vinted: stesso
                # passo prudente del tracker, che prende 429 se corre
                time.sleep(random.uniform(*tracker.CONFIG["item_delay_seconds"]))
        time.sleep(random.uniform(*tracker.CONFIG["delay_seconds"]))

    print(f"{nuovi} annunci nuovi, {avvisi} avvisi"
          f"{' (primo giro: solo memorizzati)' if primo_giro else ''}")
    if not a.prova:
        salva_stato(visti)


if __name__ == "__main__":
    main()
