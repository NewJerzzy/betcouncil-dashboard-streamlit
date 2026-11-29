"""Pinnacle player-prop lines (no-vig) from the public guest API -> Gist betcouncil_pinnacle_props.json.
Runs in GitHub Actions (Streamlit Cloud and this sandbox cannot reach Pinnacle). Read-only public data.
Output: {captured_at, sports: {NBA: [{player, stat, line, over_odds, under_odds, over_prob, under_prob}], ...}}
The app blends its own prop probability 50/50 with these when the SAME player/stat/line is posted."""
import json, os, re, sys, time
from datetime import datetime, timezone
import requests

GIST_ID = os.environ.get("GITHUB_GIST_ID", "7e52e1c2c2054847c7c4663a157386c5")
BASE = "https://guest.api.arcadia.pinnacle.com/0.1"
LEAGUES = {"NBA": 487, "NFL": 889, "NHL": 1456, "WNBA": 578, "MLB": 246}
HEAD = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
        "Accept": "application/json", "Origin": "https://www.pinnacle.com", "Referer": "https://www.pinnacle.com/",
        "X-API-Key": "CmX2KcMrXuFmNg6YFbmTxE0y9CIrOi0R"}
# Pinnacle stat label (lowercase, inside the parentheses) -> BetCouncil stat label. Unlisted labels are dropped.
STAT = {"points": "Points", "rebounds": "Rebounds", "assists": "Assists", "steals": "Steals", "blocks": "Blocks",
        "threes made": "3-Pointers Made", "receiving yards": "Receiving Yards", "rushing yards": "Rushing Yards",
        "passing yards": "Passing Yards", "receptions": "Receptions", "shots on goal": "Shots on Goal",
        "goals": "Goals", "saves": "Saves"}   # combos / unlisted stats are dropped on purpose


def get(path):
    try:
        from curl_cffi import requests as cf
        r = cf.Session(impersonate="chrome124").get(BASE + path, headers=HEAD, timeout=25)
    except ImportError:
        r = requests.get(BASE + path, headers=HEAD, timeout=25)
    if r.status_code != 200:
        print(f"  HTTP {r.status_code} {path}", flush=True)
        return None
    return r.json()


def prob(a):
    return 100 / (a + 100) if a > 0 else -a / (-a + 100)


def collect(sport, lid):
    mu = get(f"/leagues/{lid}/matchups") or []
    mk = get(f"/leagues/{lid}/markets/straight") or []
    specials = {}
    # Player props are separate "special" matchups attached to each game: /matchups/{gameId}/related
    games = [m for m in mu if not m.get("parentId") and not m.get("special") and m.get("type") == "matchup"
             and (m.get("participants") or [{}])[0].get("alignment") in ("home", "away")]
    rel = []
    for g in games[:40]:
        r = get(f"/matchups/{g['id']}/related")
        if isinstance(r, list):
            rel.extend(r)
    print(f"  {sport}: {len(games)} games, {len(rel)} related matchups; sample special: "
          f"{next((x.get('special') for x in rel if x.get('special')), None)}", flush=True)
    _pp = sorted({x["special"]["description"] for x in rel if (x.get("special") or {}).get("category") == "Player Props"})
    print(f"  {sport}: {len(_pp)} distinct player-prop descriptions: {_pp[:14]}", flush=True)
    parts = {}
    for m in mu + rel:
        sp = m.get("special")
        if not sp or str(sp.get("category", "")) != "Player Props":
            continue
        mm = re.match(r"^(.*?)\s+Total\s+(.+?)\s*$", str(sp.get("description") or ""))
        if not mm:
            continue
        stat = STAT.get(mm.group(2).strip().lower())
        if stat:
            specials[m["id"]] = (mm.group(1).strip(), stat)
            parts[m["id"]] = {p.get("id"): str(p.get("name", "")).lower() for p in m.get("participants", [])}
    for g in games[:40]:
        r = get(f"/matchups/{g['id']}/markets/related/straight")
        if isinstance(r, list):
            mk = list(mk) + r
    print(f"  {sport}: {len(mk)} markets; sample: {json.dumps(next((x for x in mk if x.get('matchupId') in {m['id'] for m in rel if (m.get('special') or {}).get('category') == 'Player Props'}), None))[:500]}", flush=True)
    out, seen = [], set()
    for market in mk:
        sp = specials.get(market.get("matchupId"))
        if not sp or market.get("status", "open") != "open" or market.get("isAlternate") or market.get("period", 0) != 0:
            continue
        names = parts.get(market.get("matchupId"), {})
        pr = {names.get(p.get("participantId"), ""): p for p in market.get("prices", [])}
        o, u = pr.get("over"), pr.get("under")
        if not (o and u and o.get("price") is not None and u.get("price") is not None and o.get("points") is not None):
            continue
        key = (sp[0], sp[1], float(o["points"]))
        if key in seen:
            continue
        seen.add(key)
        po, pu = prob(o["price"]), prob(u["price"])
        out.append({"player": sp[0], "stat": sp[1], "line": float(o["points"]), "over_odds": o["price"],
                    "under_odds": u["price"], "over_prob": round(po / (po + pu), 4), "under_prob": round(pu / (po + pu), 4)})
    print(f"{sport}: {len(mu)} matchups, {len(specials)} player specials, {len(out)} priced props", flush=True)
    return out


def main():
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        print("FATAL: no GITHUB_TOKEN")
        return 1
    sports, total = {}, 0
    for s, lid in LEAGUES.items():
        try:
            sports[s] = collect(s, lid)
            total += len(sports[s])
        except Exception as e:
            print(f"{s}: error {e}", flush=True)
            sports[s] = []
    if total == 0:
        print("no props collected -- leaving the previous file in place")
        return 1
    payload = {"captured_at": datetime.now(timezone.utc).isoformat(), "sports": sports}
    for attempt in range(4):
        r = requests.patch(f"https://api.github.com/gists/{GIST_ID}", timeout=30,
                           headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
                           json={"files": {"betcouncil_pinnacle_props.json": {"content": json.dumps(payload)}}})
        if r.status_code in (200, 201):
            print(f"saved {total} props")
            return 0
        time.sleep(5 * (attempt + 1))
    print("gist write failed")
    return 1


if __name__ == "__main__":
    sys.exit(main())
