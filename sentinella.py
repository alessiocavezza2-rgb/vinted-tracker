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
import json
import os
import random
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


def manda(testo):
    token = os.environ.get("TELEGRAM_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        sys.exit("mancano TELEGRAM_TOKEN e/o TELEGRAM_CHAT_ID")
    r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                      data={"chat_id": chat, "text": testo, "parse_mode": "HTML",
                            "disable_web_page_preview": "false"}, timeout=30)
    if r.status_code != 200:
        print(f"Telegram HTTP {r.status_code}: {r.text[:200]}")
    return r.status_code == 200


def esc(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def messaggio(o):
    stima = "" if o["solido"] else "\n⚠️ stima incerta: poche vendite nel gruppo"
    taglia = f" · taglia {esc(o['size'])}" if o.get("size") else ""
    return (f"🟢 <b>{o['verdetto']}</b> · {o['price']:.0f} €{taglia}\n"
            f"{esc(o['title'])} ({esc(o['brand'])}, {esc(o['condition'])})\n"
            f"Lo rivendi a ~{o['ricavo']:.0f} € · margine {o['margine']:.0f} € "
            f"· {o['moltiplicatore']:.1f}x{stima}\n"
            f"Riferimento: {esc(o['riferimento'])}\n"
            f"Le foto le guardi tu: falsi e difetti il bot non li vede.\n"
            f"{tracker.CONFIG['site']}/items/{o['id']}")


def giudica(r, rif, fattori):
    info = radar.riferimento_per(r, rif)
    if not info:
        return None
    ricavo, et, _ = radar.ricavo_taglia(info, r["size"], fattori)
    v, margine, molt = radar.verdetto(ricavo, r["price"])
    return {**r, "verdetto": v, "margine": margine, "moltiplicatore": molt,
            "ricavo": ricavo, "riferimento": info["nome"], "solido": info["solido"]}


def main():
    ap = argparse.ArgumentParser(description="Sentinella del VintedTracker")
    ap.add_argument("--prova", action="store_true", help="stampa invece di mandare")
    ap.add_argument("--test", action="store_true", help="manda un messaggio di prova")
    a = ap.parse_args()

    if a.test:
        ok = manda("✅ Sentinella VintedTracker collegata: da ora ti scrivo qui le occasioni COMPRA.")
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
                    print(messaggio(o), end="\n\n")
                else:
                    manda(messaggio(o))
        time.sleep(random.uniform(*tracker.CONFIG["delay_seconds"]))

    print(f"{nuovi} annunci nuovi, {avvisi} avvisi"
          f"{' (primo giro: solo memorizzati)' if primo_giro else ''}")
    if not a.prova:
        salva_stato(visti)


if __name__ == "__main__":
    main()
