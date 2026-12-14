#!/usr/bin/env python3
"""Aggiunge i voti della critica (OpenCritic, via RapidAPI) a games.json.
Legge games.json (creato da build.py), aggiorna opencritic.json (cache) e
opencritic_report.md. Non scrive mai su Notion. Rispetta i limiti del piano
gratuito: ogni giorno cerca solo pochi giochi nuovi e aggiorna i voti più vecchi."""
import difflib, json, os, re, sys, time, unicodedata
from datetime import datetime, timezone

import requests

KEY = os.environ.get("RAPIDAPI_KEY")
HOST = "opencritic-api.p.rapidapi.com"
BASE = f"https://{HOST}"
MAX_SEARCHES = int(os.environ.get("OC_MAX_SEARCHES", "20"))    # piano Basic: 25 ricerche al giorno
MAX_REQUESTS = int(os.environ.get("OC_MAX_REQUESTS", "150"))   # piano Basic: 200 richieste al giorno
MIN_SIM = 0.90      # somiglianza minima (0-1) tra il titolo in Notion e quello trovato, calcolata da noi sui nomi senza accenti
RETRY_DAYS = 90     # i giochi senza risultato o dubbi si riprovano dopo questi giorni
REFRESH_DAYS = 60   # i voti già trovati si aggiornano dopo questi giorni
NOW = datetime.now(timezone.utc)


class Stop(Exception):
    pass


class Api:
    def __init__(self):
        self.searches = 0
        self.requests = 0

    def get(self, path, params=None, search=False):
        if self.requests >= MAX_REQUESTS or (search and self.searches >= MAX_SEARCHES):
            raise Stop("budget giornaliero esaurito")
        self.requests += 1
        self.searches += 1 if search else 0
        time.sleep(0.4)
        r = requests.get(BASE + path, params=params, timeout=40,
                         headers={"X-RapidAPI-Key": KEY, "X-RapidAPI-Host": HOST})
        if r.status_code in (401, 403):
            raise Stop(f"accesso rifiutato ({r.status_code}): controllare RAPIDAPI_KEY e abbonamento")
        if r.status_code == 429:
            raise Stop("limite giornaliero raggiunto (429)")
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()


def norm(s):
    s = (s or "").replace("’", "").replace("'", "")
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s.replace("&", "and")).strip()


def sim(a, b):
    a, b = norm(a), norm(b)
    return 1.0 if a == b else difflib.SequenceMatcher(None, a, b).ratio()


def days_since(iso):
    try:
        return (NOW - datetime.fromisoformat(iso)).days
    except Exception:
        return 10**6


def year_of(d):
    s = d.get("firstReleaseDate") or ""
    return int(s[:4]) if s[:4].isdigit() else None


def score_of(d):
    for k in ("topCriticScore", "medianScore"):
        v = d.get(k)
        if isinstance(v, (int, float)) and v >= 0:
            return int(v + 0.5)       # voti interi, arrotondati per eccesso da .5
    return None


def eligible(g):
    """Giochi usciti, che non sono solo demo né solo pacchetti."""
    y = g.get("Anno")
    if not y or y > NOW.year:
        return False
    rows = g.get("rows") or []
    if rows and all("Demo" in (r.get("Tipo") or []) for r in rows):
        return False
    if rows and all("Bundle" in (r.get("Edizione") or []) for r in rows):
        return False
    return True


def find(api, title, year):
    """Cerca il gioco; accetta solo risultati con nome molto simile e anno coerente."""
    q = norm(title)      # senza accenti né segni: la distanza dell'API con ABZÛ, ad esempio, sale a 0,57
    res = api.get("/game/search", {"criteria": q}, search=True) or []
    for x in res[:3]:
        print(f"   ricerca '{title}': {x.get('name')} (ID {x.get('id')}, distanza API {x.get('dist')})")
    res = sorted(res, key=lambda x: -sim(title, x.get("name")))
    close = [x for x in res if sim(title, x.get("name")) >= MIN_SIM][:3]
    cands = []
    for x in close:
        d = api.get(f"/game/{x['id']}")
        if not d:
            continue
        cands.append({"oc_id": x["id"], "name": d.get("name") or x.get("name"), "year": year_of(d),
                      "dist": x.get("dist"), "score": score_of(d)})
        if year and cands[-1]["year"] and abs(cands[-1]["year"] - year) <= 1:
            c = cands[-1]
            return {"status": "ok", "oc_id": c["oc_id"], "name": c["name"], "year": c["year"], "score": c["score"]}
    if not close:
        others = [{"oc_id": x["id"], "name": x.get("name"), "dist": x.get("dist")} for x in res[:3]]
        return {"status": "nessuna", "candidates": others}
    return {"status": "dubbio", "candidates": cands}


def main():
    if not os.path.exists("games.json"):
        sys.exit("games.json non trovato: eseguire prima build.py")
    games = json.load(open("games.json"))
    cache = json.load(open("opencritic.json")) if os.path.exists("opencritic.json") else {}
    titles = {g["title"]: g for g in games["games"]}
    cache = {t: v for t, v in cache.items() if t in titles}       # toglie i giochi spariti
    api, note = Api(), ""
    if not KEY:
        note = "RAPIDAPI_KEY non impostata: nessuna richiesta fatta."
    else:
        try:
            todo = [t for t in sorted(titles) if eligible(titles[t]) and
                    (t not in cache or (cache[t]["status"] != "ok" and days_since(cache[t].get("checked", "")) >= RETRY_DAYS))]
            for t in todo:
                cache[t] = find(api, t, titles[t].get("Anno")) | {"checked": NOW.isoformat(timespec="seconds")}
                print("OpenCritic:", t, "->", cache[t]["status"], cache[t].get("score"))
            old = sorted((t for t, v in cache.items() if v["status"] == "ok" and days_since(v.get("checked", "")) >= REFRESH_DAYS),
                         key=lambda t: cache[t].get("checked", ""))
            for t in old:
                d = api.get(f"/game/{cache[t]['oc_id']}")
                if d:
                    cache[t].update(score=score_of(d), checked=NOW.isoformat(timespec="seconds"))
        except Stop as e:
            note = f"Fermato: {e}."
        except requests.RequestException as e:
            note = f"Fermato per un errore di rete: {e}."
    json.dump(cache, open("opencritic.json", "w"), ensure_ascii=False, indent=1)

    for g in games["games"]:                                       # voti dentro games.json
        c = cache.get(g["title"])
        ok = c and c["status"] == "ok"
        g["critica"] = c["score"] if ok else None
        g["opencritic_id"] = c["oc_id"] if ok else None
    json.dump(games, open("games.json", "w"), ensure_ascii=False, indent=1)

    pending = [t for t in titles if eligible(titles[t]) and t not in cache]
    lines = ["# Voti OpenCritic", "",
             "Giochi senza risultato o con abbinamento dubbio. Se il gioco giusto c'è tra i candidati, comunicalo a Claude "
             "con l'ID OpenCritic.", ""]
    for st, label in (("nessuna", "Nessun risultato"), ("dubbio", "Da controllare (anno diverso o più risultati)")):
        items = [(t, v) for t, v in sorted(cache.items()) if v["status"] == st]
        lines += [f"## {label} ({len(items)})", ""]
        for t, v in items:
            lines.append(f"- **{t}** (anno {titles[t].get('Anno')})")
            for c in v.get("candidates", []):
                lines.append(f"    - {c.get('name')} ({c.get('year') or '?'}), ID OpenCritic {c['oc_id']}, distanza {c.get('dist')}")
        lines.append("")
    ok_n = sum(1 for v in cache.values() if v["status"] == "ok")
    with_score = sum(1 for v in cache.values() if v["status"] == "ok" and v.get("score") is not None)
    lines += [f"Riepilogo: voti trovati {with_score}, abbinati senza voto {ok_n - with_score}, "
              f"ancora da cercare {len(pending)}. Richieste oggi: {api.requests} (ricerche {api.searches}). {note}"]
    open("opencritic_report.md", "w").write("\n".join(lines))
    print(lines[-1])


if __name__ == "__main__":
    main()
