#!/usr/bin/env python3
"""Legge il database Notion (solo lettura), abbina i giochi a IGDB e scrive
games.json, matches.json (cache degli abbinamenti) e matches_report.md.
Non scrive mai su Notion."""
import difflib, json, os, re, sys, time, unicodedata
from datetime import datetime, timezone
import requests

NOTION_TOKEN = os.environ["NOTION_TOKEN"]
TWITCH_ID = os.environ["TWITCH_CLIENT_ID"]
TWITCH_SECRET = os.environ["TWITCH_CLIENT_SECRET"]
DATA_SOURCE_ID = "42d98d58-47cc-4ade-b251-cb43fdecc79f"
SEARCH_VERSION = 3   # da aumentare quando cambiano le regole di ricerca: gli abbinamenti non confermati vengono rifatti
GAME_LEVEL = ["Genere", "Caratteristiche", "Prospettiva", "Ambientazione", "Saga", "Anno", "ID IGDB"]

# ---------- Notion (solo lettura) ----------
def flatten(prop):
    t = prop["type"]; v = prop[t]
    if t in ("title", "rich_text"): return "".join(x["plain_text"] for x in v) or None
    if t == "multi_select": return [x["name"] for x in v]
    if t in ("select", "status"): return v["name"] if v else None
    if t == "date": return v["start"] if v else None
    if t == "formula": return v.get(v["type"])
    if t == "relation": return [x["id"] for x in v]
    if t in ("number", "checkbox", "url"): return v
    return None

def notion_rows():
    rows, cursor = [], None
    while True:
        body = {"page_size": 100}
        if cursor: body["start_cursor"] = cursor
        r = requests.post(f"https://api.notion.com/v1/data_sources/{DATA_SOURCE_ID}/query",
            headers={"Authorization": f"Bearer {NOTION_TOKEN}", "Notion-Version": "2025-09-03"},
            json=body, timeout=60)
        r.raise_for_status(); d = r.json()
        for p in d["results"]:
            rows.append({k: flatten(v) for k, v in p["properties"].items()} | {"_page": p["id"]})
        if not d.get("has_more"): return rows
        cursor = d["next_cursor"]

# ---------- IGDB ----------
FIELDS = ("name,slug,url,first_release_date,version_parent,cover.image_id,"
          "rating,rating_count,aggregated_rating,aggregated_rating_count,total_rating,"
          "game_type.type,parent_game,platforms.abbreviation,"
          "involved_companies.developer,involved_companies.company.name")

def igdb_token():
    r = requests.post("https://id.twitch.tv/oauth2/token", params={
        "client_id": TWITCH_ID, "client_secret": TWITCH_SECRET, "grant_type": "client_credentials"}, timeout=30)
    r.raise_for_status(); return r.json()["access_token"]

def igdb(token, body):
    time.sleep(0.3)  # limite IGDB: 4 richieste al secondo
    r = requests.post("https://api.igdb.com/v4/games", data=body.encode(),
        headers={"Client-ID": TWITCH_ID, "Authorization": f"Bearer {token}"}, timeout=60)
    r.raise_for_status(); return r.json()

def norm(s):
    s = (s or "").replace("’", "").replace("'", "")
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s.replace("&", "and")).strip()

def year_of(g):
    ts = g.get("first_release_date")
    return datetime.fromtimestamp(ts, timezone.utc).year if ts else None

def kind(g):
    gt = g.get("game_type")
    return gt.get("type") if isinstance(gt, dict) else None

def plats(g):
    return ", ".join(p.get("abbreviation") or p.get("name", "?") for p in g.get("platforms", []))

def main_search(token, q, limit=10):
    """Cerca solo tra i 'giochi principali' (game_type 0): niente port, DLC, bundle, remaster."""
    return igdb(token, f'search "{q}"; fields {FIELDS}; where game_type = 0; limit {limit};')

def best_match(token, title, year):
    q = title.replace('"', '')
    seen, cands = set(), []
    for g in main_search(token, q) + igdb(token, f'search "{q}"; fields {FIELDS}; limit 10;'):
        if g["id"] not in seen:
            seen.add(g["id"]); cands.append(g)
    scored = []
    for g in cands:
        exact = norm(g["name"]) == norm(title)
        gy = year_of(g)
        s = (3 if exact else 0) - (2 if g.get("version_parent") else 0)
        s += 1 if kind(g) == "Main Game" else 0      # a parità di nome, meglio il gioco principale
        s -= 1 if kind(g) in ("Port", "Bundle") else 0
        if year and gy: s += 2 if gy == year else 1 if abs(gy - year) == 1 else 0
        scored.append((s, exact, gy, g))
    if not scored: return None
    scored.sort(key=lambda x: -x[0]); s, exact, gy, g = scored[0]
    candidates = [{"igdb_id": c[3]["id"], "name": c[3]["name"], "year": c[2], "url": c[3].get("url"),
                   "type": kind(c[3]), "platforms": plats(c[3])}
                  for c in scored[:5]]
    if exact and (not year or gy == year): conf = "alta"
    elif exact: conf = "media"
    else: conf = "bassa"
    if kind(g) not in (None, "Main Game"):   # il nome coincide ma la voce non è un gioco principale: da rivedere
        conf = "bassa"
    return {"igdb_id": g["id"], "name": g["name"], "year": gy, "confidence": conf, "url": g.get("url"),
            "type": kind(g), "candidates": candidates, "v": SEARCH_VERSION}

def igdb_details(token, ids):
    out = {}
    ids = sorted(ids)
    for i in range(0, len(ids), 200):
        chunk = ",".join(map(str, ids[i:i+200]))
        for g in igdb(token, f"where id = ({chunk}); fields {FIELDS}; limit 200;"):
            devs = [c["company"]["name"] for c in g.get("involved_companies", []) if c.get("developer") and c.get("company")]
            cover = g.get("cover", {}).get("image_id")
            out[g["id"]] = {
                "name": g["name"], "url": g.get("url"), "year": year_of(g), "developers": devs,
                "cover": f"https://images.igdb.com/igdb/image/upload/t_cover_big/{cover}.jpg" if cover else None,
                "rating": g.get("rating"), "rating_count": g.get("rating_count"),
                "critic_rating": g.get("aggregated_rating"), "critic_count": g.get("aggregated_rating_count"),
                "total_rating": g.get("total_rating")}
    return out

def resolve_canonical(token, ids):
    """Per ogni ID: informazioni sulla voce IGDB e ID del gioco principale proposto
    (si risale da versioni -> version_parent, da port -> parent_game)."""
    info = {}
    def load(want):
        want = sorted(i for i in want if i not in info)
        for i in range(0, len(want), 200):
            chunk = ",".join(map(str, want[i:i+200]))
            for g in igdb(token, f"where id = ({chunk}); fields {FIELDS}; limit 200;"):
                info[g["id"]] = {"name": g["name"], "year": year_of(g), "url": g.get("url"),
                                 "type": kind(g), "platforms": plats(g),
                                 "version_parent": g.get("version_parent"), "parent_game": g.get("parent_game")}
    load(ids)
    def up(i):
        g = info.get(i)
        if not g: return None
        if g["version_parent"]: return g["version_parent"]
        if g["type"] == "Port" and g["parent_game"]: return g["parent_game"]
        return None
    for _ in range(4):
        load({up(i) for i in list(info) if up(i)})
    canon = {}
    for i in ids:
        c, seen = i, set()
        while up(c) and c not in seen:
            seen.add(c); c = up(c)
        canon[i] = c
    return info, canon

# ---------- main ----------
def main():
    rows = notion_rows()
    print(f"Righe Notion: {len(rows)}")
    games = {}
    for r in rows:
        t = r.get("Titolo")
        if t: games.setdefault(t, []).append(r)
    print(f"Giochi distinti: {len(games)}")

    cache = json.load(open("matches.json")) if os.path.exists("matches.json") else {}
    token = igdb_token()
    for title, rs in games.items():
        notion_id = next((r.get("ID IGDB") for r in rs if r.get("ID IGDB")), None)
        if notion_id:                       # priorità al valore scritto in Notion
            cache[title] = {"igdb_id": int(notion_id), "confidence": "notion"}
        elif (title not in cache or cache[title].get("confidence") == "nessuna"
              or cache[title].get("v") != SEARCH_VERSION):   # regole di ricerca cambiate: rifà l'abbinamento
            year = next((r.get("Anno") for r in rs if r.get("Anno")), None)
            m = best_match(token, title, int(year) if year else None)
            cache[title] = m or {"igdb_id": None, "confidence": "nessuna"}
            print("abbinato:", title, "->", cache[title].get("name"), cache[title]["confidence"])
    cache = {k: v for k, v in cache.items() if k in games}   # toglie i giochi spariti da Notion
    json.dump(cache, open("matches.json", "w"), ensure_ascii=False, indent=1)

    ids = {m["igdb_id"] for m in cache.values() if m.get("igdb_id")}
    details = igdb_details(token, ids)

    out = []
    for title in sorted(games, key=norm):
        rs = games[title]; first = rs[0]; m = cache.get(title, {})
        g = {"title": title}
        for k in GAME_LEVEL:
            g[k] = next((r.get(k) for r in rs if r.get(k)), None)
        g["igdb_id"] = m.get("igdb_id"); g["igdb_match"] = m.get("confidence")
        g["igdb"] = details.get(m.get("igdb_id"))
        g["rows"] = [{k: v for k, v in r.items() if k not in GAME_LEVEL and k != "Titolo" and k != "_page"} for r in rs]
        out.append(g)
    json.dump({"updated": datetime.now(timezone.utc).isoformat(timespec="seconds"), "games": out},
              open("games.json", "w"), ensure_ascii=False, indent=1)

    # report degli abbinamenti da controllare
    lines = ["# Abbinamenti IGDB da controllare", "",
             "Controlla i giochi con fiducia media o bassa e quelli senza abbinamento. "
             "Se l'ID è giusto, scrivilo nella colonna **ID IGDB** di Notion (stesso numero su tutte le righe del gioco).", ""]
    for conf, label in (("nessuna", "Nessun abbinamento"), ("bassa", "Fiducia bassa"), ("media", "Fiducia media"),
                        ("alta", "Fiducia alta (titoli senza ID in Notion)")):
        items = [(t, m) for t, m in sorted(cache.items()) if m.get("confidence") == conf]
        lines += [f"## {label} ({len(items)})", ""]
        for t, m in items:
            tipo = f", tipo {m['type']}" if m.get("type") else ""
            lines.append(f"- **{t}** → {m.get('name', '—')} ({m.get('year', '?')}){tipo}, ID {m.get('igdb_id', '—')} {m.get('url') or ''}")
            if conf in ("nessuna", "bassa", "alta"):
                for i, c in enumerate(m.get("candidates", []), 1):
                    lines.append(f"    {i}. {c['name']} ({c.get('year') or '?'}), tipo {c.get('type') or '?'}, "
                                 f"piattaforme {c.get('platforms') or '?'}, ID {c['igdb_id']} {c.get('url') or ''}")
        lines.append("")
    n = lambda c: sum(1 for m in cache.values() if m.get("confidence") == c)
    # ID già in Notion da rivedere, divisi in gruppi
    nid = {t: m["igdb_id"] for t, m in cache.items() if m.get("confidence") == "notion"}
    info, canon = resolve_canonical(token, set(nid.values()))
    groups = {k: [] for k in ("A", "B", "C", "D", "E", "F", "G")}
    for t, i in sorted(nid.items()):
        g = info.get(i)
        if not g: groups["G"].append((t, i, None)); continue
        ty = g["type"]
        if canon[i] != i and canon[i] in info: groups["A"].append((t, i, g))
        elif ty in ("Port", "Update", "Season", "Pack / Addon", "DLC", "Expansion", "Mod", "Episode"):
            groups["B"].append((t, i, g))
        elif ty in ("Remaster", "Remake"): groups["C"].append((t, i, g))
        elif ty in ("Bundle",): groups["D"].append((t, i, g))
        elif ty in ("Expanded Game", "Standalone Expansion"): groups["E"].append((t, i, g))
        elif not (norm(g["name"]) in norm(t) or norm(t) in norm(g["name"])
                  or difflib.SequenceMatcher(None, norm(g["name"]), norm(t)).ratio() >= 0.8):
            groups["F"].append((t, i, g))
    titles = {
        "A": "Gruppo A: port o versioni con gioco principale collegato (sostituire con l'ID principale)",
        "B": "Gruppo B: port, DLC, update o simili senza gioco principale collegato",
        "C": "Gruppo C: remaster e remake",
        "D": "Gruppo D: bundle e raccolte",
        "E": "Gruppo E: edizioni ampliate ed espansioni autonome",
        "F": "Gruppo F: il nome su IGDB non assomiglia al titolo in Notion (possibile ID sbagliato o refuso)",
        "G": "Gruppo G: ID non trovato su IGDB (refuso?)"}
    lines += ["# ID già in Notion da rivedere", ""]
    for k, label in titles.items():
        lines += [f"## {label} ({len(groups[k])})", ""]
        for t, i, g in groups[k]:
            if not g:
                lines.append(f"- **{t}**: ID {i} non trovato su IGDB"); continue
            lines.append(f"- **{t}**: ID {i} «{g['name']}» ({g['year'] or '?'}), tipo {g['type'] or '?'}, "
                         f"piattaforme {g['platforms'] or '?'} {g['url'] or ''}")
            if k == "A":
                p = info.get(canon[i])
                if p:
                    lines.append(f"    → principale: ID {canon[i]} «{p['name']}» ({p['year'] or '?'}), "
                                 f"tipo {p['type'] or '?'}, piattaforme {p['platforms'] or '?'} {p['url'] or ''}")
            elif k in ("B", "C", "D", "E", "F"):
                found = main_search(token, re.sub(r'["]', '', t), 3)
                noise = re.compile(r"edition|deluxe|collector|bundle|\bpack\b", re.I)
                found = [c for c in found if c["id"] != i and (not noise.search(c["name"]) or noise.search(t))]
                for j, c in enumerate(found[:3], 1):
                    lines.append(f"    gioco principale {j}: ID {c['id']} «{c['name']}» ({year_of(c) or '?'}), "
                                 f"piattaforme {plats(c) or '?'} {c.get('url') or ''}")
        lines.append("")
    lines += [f"Riepilogo: alta {n('alta')}, media {n('media')}, bassa {n('bassa')}, nessuna {n('nessuna')}, da Notion {n('notion')}."]
    open("matches_report.md", "w").write("\n".join(lines))
    print(lines[-1])

if __name__ == "__main__":
    sys.exit(main())
