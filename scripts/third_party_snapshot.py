"""
third_party_snapshot.py — daily snapshot of comparison-source picks, for backtesting
================================================================================

Stage 1 of 2 (see third_party_backtest.py for stage 2 — grading).

Every comparison source added to the New Bettor tab / Player Lookup this
session (FavoredProps, DraftEdge, Dimers) is currently display-only —
none of them are wired into compute_multi_signal_edge. To find out
whether any of them are actually predictive enough to justify wiring in,
this snapshots each source's picks daily; third_party_backtest.py grades
yesterday's snapshot the next day using the exact same ground-truth
resolvers (resolve_actual_stat_for_grading / resolve_actual_game_result_
for_grading) that already grade BetCouncil's own board every day.

Scope, stated plainly rather than overclaimed: FavoredProps/DraftEdge/
Dimers read their own persisted Gist harvester output directly.
BettingPros/Covers/DK-Most-Bet don't have a persisted Gist file, but all
three already have standalone, session-independent fetch functions in
fetchers.py (no Streamlit dependency) — this script calls those
directly. DK Most Bet needed one extra step: its raw data embeds the
player name inside a "Market" text field with no clean separator from
the stat type, so it's matched against the player names already
collected from FavoredProps/DraftEdge in the same run, and skipped if no
match is found (no guessing). LineStar/Situational-Splits/NBA-Trailing-
Splits aren't "picks" at all — they're context stats with no win/loss to
grade against. Backtesting those needs a completely different validation
approach (a feature-correlation study, not a hit-rate grade) — not
attempted here.

This script only reads existing source Gist files and writes a snapshot
history file. It never touches compute_multi_signal_edge, SEM, or any
signal weight — promoting a source from "backtested" to "live signal"
is a separate, explicit, human decision, not something this pipeline
does on its own.
"""

import json
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone

import requests

GIST_ID = "7e52e1c2c2054847c7c4663a157386c5"
SNAPSHOT_FILE = "betcouncil_third_party_snapshots.json"
SPORTS = ["MLB", "NBA", "NHL", "WNBA", "NFL"]


def log(msg: str) -> None:
    print(f"[third_party_snapshot] {msg}", flush=True)


def gist_read(filename: str):
    # Authenticated: unauthenticated Gist API calls share a 60/h limit and were
    # silently returning None (-> 0 records) for most sources.
    _tok = os.environ.get("GITHUB_TOKEN", "")
    resp = requests.get(f"https://api.github.com/gists/{GIST_ID}", timeout=20,
                        headers={"Authorization": f"Bearer {_tok}"} if _tok else {})
    if resp.status_code != 200:
        log(f"  gist_read({filename}): HTTP {resp.status_code}")
        return None
    f = resp.json().get("files", {}).get(filename)
    if not f:
        return None
    content = f.get("content", "")
    if f.get("truncated") or not content:
        content = requests.get(f["raw_url"], timeout=20).text
    try:
        return json.loads(content) if content.strip() else None
    except json.JSONDecodeError:
        return None


def gist_write(token: str, filename: str, payload) -> bool:
    import time
    for attempt in range(4):
        resp = requests.patch(
            f"https://api.github.com/gists/{GIST_ID}",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
            json={"files": {filename: {"content": json.dumps(payload)}}},
            timeout=30,
        )
        if resp.status_code in (200, 201):
            return True
        if resp.status_code == 409 and attempt < 3:
            time.sleep((attempt + 1) * 5)
            continue
        log(f"gist_write({filename}) failed: {resp.status_code} {resp.text[:200]}")
        return False
    return False


def snapshot_favoredprops(today: str) -> list:
    # FavoredProps now lives in ONE combined Gist file keyed "<kind>_<SPORT>";
    # the old per-sport files no longer exist, so this tracker silently
    # recorded 0 picks until fixed.
    records = []
    combined = gist_read("betcouncil_favoredprops_combined.json") or {}
    for sport in SPORTS:
        for kind in ("dfs", "sportsbook"):
            data = combined.get(f"{kind}_{sport}") or {}
            for row in data.get("props", []):
                bet = str(row.get("bet", "")).upper()
                side = "OVER" if bet.startswith("O") else ("UNDER" if bet.startswith("U") else None)
                if not (row.get("player") and row.get("stat_type") and row.get("line") is not None and side):
                    continue
                records.append({
                    "source": "favoredprops", "sport": sport, "player": row["player"],
                    "prop_type": row["stat_type"], "line": row["line"], "side": side,
                    "implied_prob": row.get("avg_pr"),
                })
    return records


def snapshot_draftedge(today: str) -> list:
    records = []
    for sport in SPORTS:
        data = gist_read(f"betcouncil_draftedge_{sport}.json")
        if not data:
            continue
        for row in data.get("props", []):
            player = row.get("Player") or row.get("name")
            if not player:
                continue
            # MLB shape: per-stat sections (HitsSection/HRSection/etc), each
            # with a Line + implied over/under if the book line is present.
            for stat_name, section_key in [("Hits", "HitsSection"), ("HR", "HRSection"),
                                            ("RBI", "RBISection"), ("TB", "TBSection"),
                                            ("SB", "SBSection")]:
                sec = row.get(section_key)
                if not isinstance(sec, dict) or sec.get("Line") is None:
                    continue
                implied_over = sec.get("Implied_Over")
                side = "OVER" if (implied_over or 0) >= 0.5 else "UNDER"
                records.append({
                    "source": "draftedge", "sport": sport, "player": player,
                    "prop_type": stat_name, "line": sec["Line"], "side": side,
                    "implied_prob": implied_over,
                })
    return records


def snapshot_dimers(today: str) -> list:
    records = []
    for sport in SPORTS:
        data = gist_read(f"betcouncil_dimers_{sport}.json")
        if not data:
            continue
        for dm in data.get("matches", []):
            match_meta = dm.get("match", {})
            home = match_meta.get("HomeTeam", {})
            away = match_meta.get("AwayTeam", {})
            home_abv = home.get("Abv", "") if isinstance(home, dict) else ""
            away_abv = away.get("Abv", "") if isinstance(away, dict) else ""
            if not (home_abv and away_abv):
                continue
            tab = dm.get("betting", {}).get("tab", {})
            h_edge, a_edge = tab.get("HomeH2HEdge"), tab.get("AwayH2HEdge")
            if not (isinstance(h_edge, (int, float)) and isinstance(a_edge, (int, float))):
                continue
            side = "HOME" if h_edge > a_edge else "AWAY"
            records.append({
                "source": "dimers", "sport": sport, "matchup": f"{away_abv} @ {home_abv}",
                "home": home_abv, "away": away_abv, "market": "MONEYLINE", "pick": side,
                "line": 0, "implied_prob": tab.get("HomeLineWinPct") if side == "HOME" else tab.get("AwayLineWinPct"),
            })
    return records


def snapshot_covers(today: str) -> list:
    """
    fetch_covers_consensus(sport) -> {matchup_str: {away_pct, home_pct}}.
    Public betting %, not a model pick — treat the more-bet side as the
    "pick" for grading purposes (same convention used elsewhere for
    public-consensus sources), so it can still be graded against actual
    results even though it isn't really a prediction claim on Covers'
    part.
    """
    sys.path.insert(0, ".")
    from fetchers import fetch_covers_consensus

    records = []
    for sport in SPORTS:
        try:
            consensus = fetch_covers_consensus(sport)
        except Exception as e:
            log(f"  covers/{sport}: error — {e}")
            continue
        if not isinstance(consensus, dict):
            continue
        for matchup, pct in consensus.items():
            if not isinstance(pct, dict):
                continue
            home_pct, away_pct = pct.get("home_pct"), pct.get("away_pct")
            if not (isinstance(home_pct, (int, float)) and isinstance(away_pct, (int, float))):
                continue
            parts = matchup.replace(" @ ", " ").split(" ")
            teams = [t for t in parts if len(t) > 2]
            if len(teams) < 2:
                continue
            side = "HOME" if home_pct > away_pct else "AWAY"
            records.append({
                "source": "covers", "sport": sport, "matchup": matchup,
                "home": teams[-1], "away": teams[0], "market": "MONEYLINE", "pick": side,
                "line": 0, "implied_prob": max(home_pct, away_pct) / 100 if max(home_pct, away_pct) > 1 else max(home_pct, away_pct),
            })
    return records


def snapshot_dk_most_bet(today: str, known_players: set) -> list:
    """
    fetch_dk_most_bet_props returns {Event, EventDate, Market, Pick, Odds}
    where the player name is embedded inside "Market" text (e.g. "Kerry
    Carpenter Home Runs") with no clean separator from the stat type.
    Rather than guess-parse that, match against `known_players` — the
    player names already collected from FavoredProps/DraftEdge in this
    same run — and split on the matched name to recover the stat type.
    Anything that doesn't match a known player this same day is skipped
    rather than guessed at.
    """
    sys.path.insert(0, ".")
    from fetchers import fetch_dk_most_bet_props

    records = []
    for sport in SPORTS:
        try:
            rows = fetch_dk_most_bet_props(sport, max_rows=60)
        except Exception as e:
            log(f"  dk_most_bet/{sport}: error — {e}")
            continue
        for row in rows:
            market = row.get("Market", "")
            market_l = market.lower()
            matched_player = next((p for p in known_players if p.lower() in market_l), None)
            if not matched_player:
                continue
            prop_type = market_l.replace(matched_player.lower(), "").strip(" -:")
            pick_text = str(row.get("Pick", "")).upper()
            side = "OVER" if pick_text.startswith("O") else ("UNDER" if pick_text.startswith("U") else None)
            if not (prop_type and side):
                continue
            try:
                line = float("".join(c for c in pick_text if c.isdigit() or c == "."))
            except ValueError:
                continue
            records.append({
                "source": "dk_most_bet", "sport": sport, "player": matched_player,
                "prop_type": prop_type, "line": line, "side": side, "implied_prob": None,
            })
    return records


def _ms_within(ms, hours=30):
    try:
        t = float(ms) / 1000.0
    except (TypeError, ValueError):
        return False
    import time as _t
    return _t.time() - 3 * 3600 < t < _t.time() + hours * 3600


def snapshot_sportsline(today: str) -> list:
    """SportsLine insider (named-expert) PENDING picks via their native mobile feed.
    Only spread/total picks are kept (priced near -110, so a flat 52.4% breakeven
    test is fair); moneyline picks are skipped because favourites inflate hit rate.
    Counts a complete snapshot only (livePicks must match delivered rows)."""
    import re
    url = "https://www.sportsline.com/sportsline-web/service/v1/mobile/insiderPicks"
    rows, expected = [], None
    for page in range(20):
        try:
            r = requests.get(url, params={"max": 100, "offset": page * 100},
                             headers={"Accept": "application/json", "User-Agent": "Mozilla/5.0"}, timeout=30)
            d = r.json()
        except Exception as e:
            log(f"  sportsline: fetch error — {e}")
            return []
        expected = d.get("livePicks")
        got = d.get("insiderPicks") or []
        rows += [x for x in got if x.get("resultStatus") == "PENDING"]
        if len(rows) >= (expected or 0) or len(got) < 100:
            break
    if expected is not None and len(rows) != expected:
        log(f"  sportsline: incomplete snapshot ({len(rows)}/{expected}) — skipped, no partial data")
        return []
    records, skipped = [], 0
    for x in rows:
        sport = str(x.get("leagueAbbrv", "")).upper()
        if sport not in SPORTS or not _ms_within(x.get("startDt")):
            continue
        home, away = x.get("homeTeamName", ""), x.get("awayTeamName", "")
        if not (home and away):
            continue
        label = str(x.get("pickLabel", ""))
        author = f"{x.get('firstName','')} {x.get('lastName','')}".strip()
        base = {"source": "sportsline", "sport": sport, "matchup": f"{away} @ {home}",
                "home": home, "away": away, "expert": author, "implied_prob": None}
        m = re.match(r"^\s*(O|U|OVER|UNDER)\b", label, re.I)
        if x.get("ouTotal") and m:
            records.append({**base, "market": "TOTAL",
                            "pick": ("OVER " if m.group(1).upper().startswith("O") else "UNDER ") + str(x["ouTotal"]),
                            "line": x["ouTotal"]})
        elif (x.get("psHomeOdds") or x.get("psAwayOdds")) and x.get("pickSide") in (1, 2):
            hh = x.get("psHomeHandicap", 0) or 0
            records.append({**base, "market": "SPREAD", "pick": home if x["pickSide"] == 2 else away, "line": hh})
        else:
            skipped += 1
    log(f"  sportsline: {len(records)} spread/total picks kept, {skipped} moneyline/other skipped")
    return records


def snapshot_fantasylabs(today: str) -> list:
    """FantasyLabs PickLabs expert player-prop picks (native Next.js flight data)."""
    import re
    try:
        r = requests.get("https://terminal.fantasylabs.com/picklabs?site=prizepicks&view=experts",
                         headers={"Accept": "text/html", "User-Agent": "Mozilla/5.0"}, timeout=60)
        html = r.text
        flight = "".join(
            (c[1] if isinstance(c, list) and c and c[0] == 1 and isinstance(c[1], str) else "")
            for c in (_safe_json(m) for m in re.findall(r"self\.__next_f\.push\((.*?)\)</script>", html, re.S)))
        i = flight.index('"experts":')
        start = flight.index("[", i)
        depth, instr, esc = 0, False, False
        end = None
        for k in range(start, len(flight)):
            ch = flight[k]
            if instr:
                esc = (not esc) if ch == "\\" else False
                if ch == '"' and not esc:
                    instr = False
            elif ch == '"':
                instr = True
            elif ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    end = k
                    break
        if end is None:
            log("  fantasylabs: truncated feed — skipped")
            return []
        rows = json.loads(flight[start:end + 1])
    except Exception as e:
        log(f"  fantasylabs: error — {e}")
        return []
    from datetime import datetime as _dt
    records = []
    for row in rows:
        try:
            mk, pl = row["market"], row["market"]["player"]
            side = str(row.get("side", "")).upper()
            sport = str(mk.get("sport", "")).upper()
            ev = mk.get("eventDate")
            if side not in ("OVER", "UNDER") or sport not in SPORTS:
                continue
            import time as _tm
            if isinstance(ev, str) and ev not in ("$undefined",):
                t = _dt.fromisoformat(ev.replace("Z", "+00:00")).timestamp()
                if not _ms_within(t * 1000):
                    continue
            else:
                # Source supplies no game time for most expert picks (its own docs say so);
                # fall back to publication time (timezone unspecified -> wide window).
                pub = _dt.fromisoformat(str(row.get("date")).replace(" ", "T")).timestamp()
                if not (_tm.time() - 30 * 3600 < pub < _tm.time() + 12 * 3600):
                    continue
            records.append({"source": "fantasylabs", "sport": sport, "player": pl["playerName"],
                            "prop_type": mk["stat"], "line": float(mk["value"]), "side": side,
                            "expert": (row.get("expert") or {}).get("name"), "implied_prob": None})
        except Exception:
            continue
    log(f"  fantasylabs: {len(records)} of {len(rows)} expert prop picks kept")
    return records


def _safe_json(x):
    try:
        return json.loads(x)
    except Exception:
        return None


PICKWATCH_EXPERTS = [
    "pete-prisco", "tyler-sullivan", "dave-richard", "jared-dubin", "john-breech", "brad-gagnon",
    "brent-sobleski", "gary-davenport", "bill-bender", "vinnie-iyer", "chris-simms", "frank-schwab",
    "gennaro-filice", "jarrett-bell", "sam-farmer",
]
_PW_HEADERS = {"Accept": "application/json", "Origin": "https://nflpickwatch.com",
               "Referer": "https://nflpickwatch.com/",
               "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}


def snapshot_pickwatch(today: str) -> list:
    """Pickwatch NFL ATS picks from 15 named analysts (CBS, B/R, NBC, Yahoo...). Needs the
    Origin/Referer headers -- without them Cloudflare returns 403. The analysts are republished,
    so this is ONE source ("pickwatch"), never 15 independent votes. Row 'spread' is relative to
    the picked team (verified live), converted here to the home-relative line the grader expects."""
    A = "https://api.nflpickwatch.com/v1/general"
    try:
        meta = requests.get(f"{A}/metadata", headers=_PW_HEADERS, timeout=30).json()
        cur = meta["timeframes"]["nfl"]["current"]
        sn, wk, ph = cur["season_id"], cur["week_id"], cur["week_type_id"]
        games = requests.get(f"{A}/games/{sn}/{wk}/nfl/{ph}?region_id=1", headers=_PW_HEADERS, timeout=30).json()
        names = {t["id"]: t["full_name"] for t in meta["teams"]["nfl"]["selectTeams"] if t.get("full_name")}
    except Exception as e:
        log(f"  pickwatch: metadata/games error — {e}")
        return []
    import time as _tm
    from datetime import datetime as _dt
    open_games = {}
    for g in games:
        try:
            ko = _dt.fromisoformat(str(g["kickoff"]).replace("Z", "+00:00")).timestamp()
        except Exception:
            continue
        if not g.get("kicked_off") and _tm.time() < ko < _tm.time() + 30 * 3600:
            open_games[g["id"]] = g
    records = []
    for ex in PICKWATCH_EXPERTS:
        try:
            c = requests.get(f"{A}/profile/picks/nfl/{ex}/{sn}/{wk}", params={"types": '["ats"]', "teams": "[]"},
                             headers=_PW_HEADERS, timeout=30).json()
        except Exception:
            continue
        per_game = {}
        for row in c.get("picks", []):
            g = open_games.get(row.get("game_id"))
            if (row.get("pick_type") != "ats" or not g or row.get("auto_pick") is not False
                    or row.get("pick") not in (g["home_team_id"], g["road_team_id"])
                    or not isinstance(row.get("spread"), (int, float))):
                continue
            per_game.setdefault(g["id"], []).append(row)
        for gid, rws in per_game.items():
            if len({(r["pick"], r["spread"]) for r in rws}) != 1:
                continue  # conflicting duplicate picks -> skip, never guess
            row, g = rws[0], open_games[gid]
            home, away = names.get(g["home_team_id"]), names.get(g["road_team_id"])
            if not (home and away):
                continue
            pick_home = row["pick"] == g["home_team_id"]
            records.append({"source": "pickwatch", "sport": "NFL", "matchup": f"{away} @ {home}",
                            "home": home, "away": away, "market": "SPREAD",
                            "pick": home if pick_home else away,
                            "line": row["spread"] if pick_home else -row["spread"],
                            "expert": ex, "implied_prob": None})
    log(f"  pickwatch: {len(records)} analyst ATS picks on {len(open_games)} upcoming games")
    return records


_VSIN_ESPN = {"nfl": ("football/nfl", "NFL"), "college-football": ("football/college-football", "NCAAF"),
              "cfb": ("football/college-football", "NCAAF"), "nba": ("basketball/nba", "NBA"),
              "wnba": ("basketball/wnba", "WNBA"), "mlb": ("baseball/mlb", "MLB"), "nhl": ("hockey/nhl", "NHL"),
              "college-basketball": ("basketball/mens-college-basketball", "NCAAB"),
              "cbb": ("basketball/mens-college-basketball", "NCAAB")}


def snapshot_vsin_experts(today: str) -> list:
    """VSiN public editorial 'Pick:' / 'Best Bet:' lines (WordPress API, no login; subscriber picks never touched).
    Ported from the Research Lab's vsinPublicExpertPicks.ts. A pick is kept ONLY when the official ESPN schedule
    gives one unambiguous upcoming game for it; spread/ML/total on that game, else skipped. One source ('vsin')."""
    import re as _re, html as _html, time as _tm
    from datetime import datetime as _dt, timedelta as _td
    H = {"accept": "application/json", "user-agent": "Mozilla/5.0"}
    base = "https://vsin.com/wp-json/wp/v2"
    after = (_dt.now(timezone.utc) - _td(hours=36)).strftime("%Y-%m-%dT%H:%M:%S")
    try:
        posts = requests.get(f"{base}/posts", headers=H, timeout=30, params={
            "search": "best bets", "per_page": 30, "orderby": "date", "order": "desc", "after": after,
            "_fields": "id,date_gmt,link,title,content,author"}).json()
        ids = sorted({int(p["author"]) for p in posts if str(p.get("author", "")).isdigit()})
        users = requests.get(f"{base}/users", headers=H, timeout=30,
                             params={"include": ",".join(map(str, ids)), "per_page": 100, "_fields": "id,name"}).json() if ids else []
    except Exception as e:
        log(f"  vsin: fetch error — {e}")
        return []
    author = {int(u["id"]): u.get("name") for u in users if isinstance(u, dict) and u.get("id")}

    def clean(t):
        t = _re.sub(r"<br\s*/?>|<[^>]+>", " ", t)
        return _re.sub(r"\s+", " ", _html.unescape(t)).strip()

    picks = []
    for post in posts:
        try:
            seg = _re.sub(r"^https?://[^/]+/", "", post["link"]).split("/")[0]
            if seg not in _VSIN_ESPN:
                continue
            title = clean(post["title"]["rendered"])
            heading = prev = None
            for tag, body in _re.findall(r"<(h[2-4]|p)\b[^>]*>([\s\S]*?)</\1>", post["content"]["rendered"], _re.I):
                text = clean(body)
                if tag.lower().startswith("h"):
                    heading = text
                m = _re.search(r"(?:^|\s)(?:Pick|(?:[A-Za-z ]{0,40})?Best Bets?):\s*(.{3,220})$", text, _re.I)
                if m and not _re.match(r"^(none|n/a|tbd)$", m.group(1).strip(), _re.I):
                    picks.append({"league": seg, "sel": m.group(1).strip(), "ctx": " ".join(x for x in (heading, prev, title) if x),
                                  "author": author.get(int(post.get("author", 0)), "VSiN analyst")})
                if tag.lower() == "p" and text:
                    prev = text
        except Exception:
            continue
    # official schedule: today + tomorrow (UTC) per league that has picks
    events = {}
    now = _dt.now(timezone.utc)
    for lg in {p["league"] for p in picks}:
        path, label = _VSIN_ESPN[lg]
        for off in (0, 1, 2):
            d = (now + _td(days=off)).strftime("%Y%m%d")
            try:
                sb = requests.get(f"https://site.api.espn.com/apis/site/v2/sports/{path}/scoreboard",
                                  params={"dates": d, "limit": 300}, timeout=30).json()
            except Exception:
                continue
            for ev in sb.get("events", []):
                try:
                    c = ev["competitions"][0]
                    h = next(x for x in c["competitors"] if x["homeAway"] == "home")["team"]
                    a = next(x for x in c["competitors"] if x["homeAway"] == "away")["team"]
                    ko = _dt.fromisoformat(ev["date"].replace("Z", "+00:00"))
                    if ko <= now or ko > now + _td(hours=36) or ev["status"]["type"]["state"] != "pre":
                        continue
                    al = lambda t: [x for x in (t.get("displayName"), t.get("shortDisplayName"), t.get("name"), t.get("location")) if x]
                    events.setdefault(lg, []).append({"home": h["displayName"], "away": a["displayName"],
                                                      "hn": al(h), "an": al(a), "label": label})
                except Exception:
                    continue

    def has(text, name):
        return bool(_re.search(r"(?<![A-Za-z0-9])" + _re.escape(name) + r"(?![A-Za-z0-9])", text, _re.I))

    records, unresolved = [], 0
    for pk in picks:
        sel = pk["sel"]
        sel_clean = _re.sub(r"\s*\(?[+-]\d{3,4}\)?\s*$", "", sel).strip()   # drop trailing American odds
        cands = []
        for e in events.get(pk["league"], []):
            in_sel_h = any(has(sel_clean, n) for n in e["hn"]); in_sel_a = any(has(sel_clean, n) for n in e["an"])
            in_ctx_h = any(has(pk["ctx"], n) for n in e["hn"]); in_ctx_a = any(has(pk["ctx"], n) for n in e["an"])
            if (in_sel_h or in_sel_a) and not (in_sel_h and in_sel_a) or (in_ctx_h and in_ctx_a and _re.match(r"^(over|under)\b", sel_clean, _re.I)):
                cands.append(e)
        if len(cands) != 1:
            unresolved += 1
            continue
        e = cands[0]
        r = parse_pickswise_selection(sel_clean, e["hn"] + [e["home"]], e["an"] + [e["away"]])
        if not r:
            # "Team -3" etc. with the team given by short alias only is handled above; anything else is skipped
            unresolved += 1
            continue
        market, pick, line = r
        if market in ("SPREAD", "MONEYLINE"):
            pick = e["home"] if pick == "home" else e["away"]
        records.append({"source": "vsin", "sport": e["label"], "matchup": f"{e['away']} @ {e['home']}", "home": e["home"],
                        "away": e["away"], "market": market, "pick": pick, "line": line, "expert": pk["author"],
                        "implied_prob": None})
    log(f"  vsin: {len(records)} expert picks from {len(picks)} labeled lines ({unresolved} unresolved/ungradable)")
    return records


def snapshot_covers_experts(today: str):
    """Covers' named human analysts (free expert picks) from their public game pages. Ported from the Research
    Lab's editorialCoversExperts.ts: an expert card counts only if its byline links to a profile in Covers' official
    analyst directory with the same name; pre-game only; spread / moneyline / total only. One source ('covers_experts');
    NOT the computer/consensus picks we already record as 'covers'."""
    import re as _re, time as _tm, json as _js
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime as _dt
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        log("  covers_experts: bs4 missing")
        return [], []
    H = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/125 Safari/537.36",
         "Accept": "text/html"}

    def get(u):
        try:
            r = requests.get(u, headers=H, timeout=25)
            return r.text if r.status_code == 200 else None
        except Exception:
            return None
    directory = get("https://www.covers.com/writers")
    index = get("https://www.covers.com/picks")
    if not directory or not index:
        log("  covers_experts: directory/index unavailable")
        return [], []
    D = BeautifulSoup(directory, "html.parser")
    writers = {}
    for a in D.select("h2 a[href]"):
        m = _re.match(r"^(?:https://www\.covers\.com)?(/writers/[a-z0-9-]+)/?$", a["href"])
        if m:
            writers[m.group(1)] = a.get_text(" ", strip=True)
    GAME = _re.compile(r"^/sport/[a-z]+/[a-z0-9-]+/matchup/\d+/picks$")
    LEAGUE = _re.compile(r"^/picks/(?:nfl|ncaaf|nba|ncaab|mlb|nhl|wnba)$")
    games, leagues = set(), set()
    def scan(html):
        for a in BeautifulSoup(html, "html.parser").select("a[href]"):
            h = a["href"].replace("https://www.covers.com", "").split("?")[0].split("#")[0]
            if GAME.match(h):
                games.add(h)
            elif LEAGUE.match(h):
                leagues.add(h)
    scan(index)
    with ThreadPoolExecutor(4) as ex:
        for html in ex.map(lambda l: get("https://www.covers.com" + l), sorted(leagues)):
            if html:
                scan(html)
    SPORT = {"NFL": "NFL", "NCAAF": "NCAAF", "NBA": "NBA", "NCAAB": "NCAAB", "MLB": "MLB", "NHL": "NHL", "WNBA": "WNBA"}

    cprops = []
    dbg = {"nohtml": 0, "noevent": 0, "started": 0, "cards": 0, "unverified": 0, "unparsed": 0, "samples": []}

    def one(path):
        html = get("https://www.covers.com" + path)
        if not html:
            dbg["nohtml"] += 1
            return []
        B = BeautifulSoup(html, "html.parser")
        ev = None
        for sc in B.select('script[type="application/ld+json"]'):
            # Covers' JSON-LD sometimes carries an extra closing brace: read balanced objects, not the whole string
            raw, depth, start, quoted, esc = sc.string or sc.get_text() or "", 0, -1, False, False
            docs = []
            for i, ch in enumerate(raw):
                if quoted:
                    if esc:
                        esc = False
                    elif ch == "\\":
                        esc = True
                    elif ch == '"':
                        quoted = False
                    continue
                if ch == '"':
                    quoted = True
                elif ch == "{":
                    if depth == 0:
                        start = i
                    depth += 1
                elif ch == "}" and depth > 0:
                    depth -= 1
                    if depth == 0:
                        try:
                            d = _js.loads(raw[start:i + 1])
                            docs.append(d)
                            docs.extend(d.get("@graph", []) if isinstance(d.get("@graph"), list) else [])
                        except Exception:
                            pass
            for x in docs:
                if isinstance(x, dict) and x.get("@type") == "SportsEvent":
                    ev = x
        if not ev:
            dbg["noevent"] += 1
            return []
        try:
            import html as _hh
            _sd = _hh.unescape(str(ev["startDate"])).strip()   # Covers: "12/03/2026 01:00:00 +00:00"
            try:
                ko = _dt.strptime(_sd, "%m/%d/%Y %H:%M:%S %z")
            except ValueError:
                ko = _dt.fromisoformat(_sd.replace("Z", "+00:00"))
            if ko.tzinfo is None or ko.timestamp() <= _tm.time():
                dbg["started"] += 1
                return []
            home, away = ev["homeTeam"]["name"], ev["awayTeam"]["name"]
            sport = SPORT.get(str(ev["homeTeam"].get("sport") or (ev["homeTeam"].get("memberOf") or {}).get("name") or "").upper()) \
                or SPORT.get(path.split("/")[3].upper())   # fall back to /sport/<sport>/<league>/matchup/...
        except Exception as _e:
            dbg["badevent"] = dbg.get("badevent", 0) + 1
            if len(dbg["samples"]) < 3:
                dbg["samples"].append(f"{type(_e).__name__}:{_e} start={ev.get('startDate')!r} keys={sorted(ev)[:12]}")
            return []
        if not sport:
            dbg["nosport"] = dbg.get("nosport", 0) + 1
            return []
        def _al(t, full):
            xs = [full, full.split()[-1]]
            for k in ("alternateName", "abbreviation", "shortName"):
                v = t.get(k)
                if isinstance(v, str) and v.strip():
                    xs.append(v.strip())
            return xs
        hn, an = _al(ev["homeTeam"], home), _al(ev["awayTeam"], away)
        if len(dbg["samples"]) < 1:
            dbg["samples"].append({"homeTeam": {k: v for k, v in ev["homeTeam"].items() if k != "image"}})
        out = []
        if len(dbg["samples"]) < 2:
            dbg["samples"].append({"len": len(html), "pick-cards": html.count("pick-cards"), "writers": html.count("/writers/"),
                                   "expert-component": html.count("expert-component"),
                                   "classes": sorted({c for t in B.find_all(class_=True) for c in t["class"] if "pick" in c.lower()})[:12]})
        for card in B.select(".pick-cards-expert-component"):
            dbg["cards"] += 1
            by = card.select_one('.profile-card a[href*="/writers/"]')
            if not by:
                dbg["unverified"] += 1
                continue
            prof = _re.sub(r"^https://www\.covers\.com", "", by["href"]).rstrip("/")
            name = by.get_text(" ", strip=True)
            if writers.get(prof) != name:
                dbg["unverified"] += 1
                if len(dbg["samples"]) < 5:
                    dbg["samples"].append(("unv", prof, name, writers.get(prof)))
                continue
            sel = card.select_one(".w-100.fw-bold")
            seltxt = _re.sub(r"\s*\([+-]\d{2,4}\)\s*$", "", sel.get_text(" ", strip=True) if sel else "").strip()
            pm = _re.match(r"^(.+?)\s+([ou])(\d+(?:\.\d+)?)\s+(.+)$", seltxt)
            if pm:
                label = _PS_STAT.get(pm.group(4).strip().lower().replace("scored", "").strip())
                if label:
                    cprops.append({"source": "covers_experts", "sport": sport, "player": pm.group(1).strip(), "prop_type": label,
                                   "line": float(pm.group(3)), "side": "OVER" if pm.group(2) == "o" else "UNDER",
                                   "expert": name, "implied_prob": None})
                continue
            r = parse_pickswise_selection(seltxt, hn, an)
            if not r:
                dbg["unparsed"] += 1
                if len(dbg["samples"]) < 6:
                    dbg["samples"].append((sel.get_text(" ", strip=True) if sel else None, home, away))
                continue
            market, pick, line = r
            if market in ("SPREAD", "MONEYLINE"):
                pick = home if pick == "home" else away
            out.append({"source": "covers_experts", "sport": sport, "matchup": f"{away} @ {home}", "home": home,
                        "away": away, "market": market, "pick": pick, "line": line, "expert": name, "implied_prob": None})
        return out
    records = []
    with ThreadPoolExecutor(4) as ex:
        for res in ex.map(one, sorted(games)[:120]):
            records.extend(res)
    log(f"  covers_experts debug: { {k: v for k, v in dbg.items()} }")
    uniq = {(r["matchup"], r["market"], r["pick"], r["line"], r["expert"]): r for r in records}
    cprops = list({(r["player"], r["prop_type"], r["line"], r["side"], r["expert"]): r for r in cprops}.values())
    log(f"  covers_experts: {len(uniq)} game picks + {len(cprops)} prop picks from {min(len(games), 120)} game pages ({len(writers)} verified analysts)")
    return list(uniq.values()), cprops


_PS_SPORT = {"nfl": "NFL", "nba": "NBA", "nhl": "NHL", "mlb": "MLB", "wnba": "WNBA",
             "college-football": "NCAAF", "ncaaf": "NCAAF", "cfb": "NCAAF",
             "college-basketball": "NCAAB", "ncaab": "NCAAB", "cbb": "NCAAB"}


def parse_pickswise_selection(title, home_names, away_names):
    """Pickswise 'selection' text -> (market, pick, line_home_relative) or None. Team spreads/ML/totals only;
    anything it cannot read with certainty (props, parlays, alt lines) returns None -- never guessed."""
    import re as _re
    t = str(title or "").strip()
    _ml = bool(_re.match(r"^(?:moneyline|money line)\s*-\s*", t, _re.I))
    t = _re.sub(r"^(?:spread|point spread|moneyline|money line|total(?: points| goals| runs)?|totals|over/under)\s*-\s*", "", t, flags=_re.I)
    m = _re.match(r"^(over|under)\s+(\d+(?:\.\d+)?)\b", t, _re.I)
    if m:
        return "TOTAL", f"{m.group(1).upper()} {float(m.group(2)):g}", float(m.group(2))
    def side_of(name):
        n = name.strip().lower()
        if any(n == h.lower() for h in home_names):
            return "home"
        if any(n == a.lower() for a in away_names):
            return "away"
        return None
    m = _re.match(r"^(.+?)\s+([+-]\d+(?:\.\d+)?)$", t)
    if m and side_of(m.group(1)):
        v = float(m.group(2))
        return "SPREAD", ("home" if side_of(m.group(1)) == "home" else "away"), (v if side_of(m.group(1)) == "home" else -v)
    m = _re.match(r"^(.+?)\s+(?:ML|moneyline|to win)$", t, _re.I)
    if m and side_of(m.group(1)):
        return "MONEYLINE", side_of(m.group(1)), 0
    if _ml and side_of(t):
        return "MONEYLINE", side_of(t), 0
    return None


# Verified-safe stat labels only (same rule as the other prop sources): combos/receptions are dropped.
_PS_STAT = {"points": "Points", "rebounds": "Rebounds", "assists": "Assists", "steals": "Steals", "blocks": "Blocks",
            "threes made": "3-Pointers Made", "3-pointers made": "3-Pointers Made",
            "receiving yards": "Receiving Yards", "rushing yards": "Rushing Yards", "passing yards": "Passing Yards",
            "goals": "Goals", "shots on goal": "Shots on Goal",
            "rebounds": "Rebounds", "total rebounds": "Rebounds", "assists": "Assists", "3-pointers": "3-Pointers Made"}


def parse_pickswise_prop(title):
    """'Cooper Flagg - Threes Made Over 1.5' -> (player, label, side, line) or None."""
    import re as _re
    m = _re.match(r"^(.+?)\s+-\s+(.+?)\s+(over|under)\s+(\d+(?:\.\d+)?)$", str(title or "").strip(), _re.I)
    if not m:
        return None
    label = _PS_STAT.get(m.group(2).strip().lower())
    return (m.group(1).strip(), label, m.group(3).upper(), float(m.group(4))) if label else None


def snapshot_pickswise(today: str):
    """Pickswise human-expert picks from its public API (no login). One source ('pickswise'); each expert's
    explicit selection is kept with attribution. Pre-game, pending picks on spread / moneyline / total only."""
    try:
        data = requests.get("https://api-prd.pickswise.com/api/v1/picks", timeout=30,
                            headers={"accept": "application/json", "user-agent": "Mozilla/5.0"}).json().get("data", [])
    except Exception as e:
        log(f"  pickswise: fetch error — {e}")
        return [], []
    import time as _tm
    from datetime import datetime as _dt
    records, props, skipped, samples = [], [], 0, []
    for p in data:
        try:
            ev, eo, au = p.get("event") or {}, p.get("eventOdds") or {}, p.get("author") or {}
            sport = _PS_SPORT.get(str((ev.get("league") or {}).get("slug") or "").lower())
            ko = _dt.fromisoformat(str(ev.get("startsAt")).replace("Z", "+00:00")).timestamp()
            if not sport or ev.get("isLive") or ev.get("isCompleted") or ko <= _tm.time() or ko > _tm.time() + 36 * 3600:
                continue
            ht, at = ev.get("homeTeam") or {}, ev.get("awayTeam") or {}
            hn = [x for x in (ht.get("longName"), ht.get("mediumName"), ht.get("shortName")) if x]
            an = [x for x in (at.get("longName"), at.get("mediumName"), at.get("shortName")) if x]
            home, away = ht.get("longName") or ht.get("mediumName"), at.get("longName") or at.get("mediumName")
            pp = parse_pickswise_prop(eo.get("title"))
            if pp:
                props.append({"source": "pickswise", "sport": sport, "player": pp[0], "prop_type": pp[1], "line": pp[3],
                              "side": pp[2], "expert": au.get("name") or "Pickswise expert", "implied_prob": None})
                continue
            r = parse_pickswise_selection(eo.get("title"), hn, an)
            if not (home and away and r):
                skipped += 1
                if len(samples) < 6:
                    samples.append(str(eo.get("title"))[:50])
                continue
            market, pick, line = r
            if market in ("SPREAD", "MONEYLINE"):
                pick = home if pick == "home" else away
            records.append({"source": "pickswise", "sport": sport, "matchup": f"{away} @ {home}", "home": home,
                            "away": away, "market": market, "pick": pick, "line": line,
                            "expert": au.get("name") or "Pickswise expert", "implied_prob": None})
        except Exception:
            continue
    log(f"  pickswise: {len(records)} game picks + {len(props)} prop picks, {len(data)} fetched, {skipped} unparsed e.g. {samples}")
    return records, props


# Only labels the grader's stat mapper resolves CORRECTLY (verified); combos / receptions / attempts
# etc. map to the wrong stat there, so they are deliberately left out rather than mis-graded.
_BP_SAFE = {
    "NBA": {156: "Points", 157: "Rebounds", 151: "Assists", 160: "Steals", 152: "Blocks", 162: "3-Pointers Made"},
    "NFL": {105: "Receiving Yards", 107: "Rushing Yards", 103: "Passing Yards"},
    "NHL": {318: "Goals", 319: "Points", 320: "Assists", 321: "Shots on Goal"},
}


def snapshot_gamescript(today: str):
    """GameScript public feeds (no login): human cappers (single-leg only; parlays are not independent picks)
    and the provider's AI prop picks (attributed 'GameScript · AI', comparison evidence). Props only use
    verified-safe stat labels; team picks only when the heading parses with certainty."""
    import re as _re, time as _tm
    from datetime import datetime as _dt
    hdr = {"accept": "application/json", "user-agent": "Mozilla/5.0"}
    feeds = []
    for path in ("get_capper_picks", "get_ai_picks"):
        try:
            d = requests.get(f"https://gamescript.ai/api/{path}", timeout=30, headers=hdr).json()
            feeds.append(d if isinstance(d, list) else [])
        except Exception as e:
            log(f"  gamescript {path}: fetch error — {e}")
            feeds.append([])
    names = {"DAN": "Dan Gamble", "LOCK": "Harry Lock", "PARLAYBAE": "Parlay Bae", "PARLAYCHEF": "Parlay Chef", "MAPLE": "Maple Mack"}
    def _ko(dt):
        try:
            return _dt.fromisoformat(str(dt).replace("Z", "+00:00")).timestamp()
        except Exception:
            return None
    def _label(prop):
        t = _re.sub(r"^[A-Z]+_", "", str(prop or ""))
        t = _re.sub(r"([a-z])([A-Z])", r"\1 \2", t).replace("_", " ").strip().lower()
        return _PS_STAT.get(t)
    def _sport(lg):
        return _PS_SPORT.get(str(lg or "").lower())
    records, props, skipped, samples = [], [], 0, []
    for r in feeds[0]:
        try:
            legs = r.get("picks") or []
            if len(legs) != 1:
                continue
            l, g = legs[0], (legs[0].get("game") or {})
            ko = _ko(l.get("game_datetime") or g.get("datetime"))
            sport = _sport(r.get("league"))
            if not sport or not ko or ko <= _tm.time() or ko > _tm.time() + 36 * 3600:
                continue
            expert = "GameScript · " + names.get(r.get("capper"), str(r.get("capper")))
            player = (l.get("player") or {}).get("name")
            side = str(l.get("side") or "").upper()
            if player:
                lab = _label(l.get("prop"))
                if lab and side in ("OVER", "UNDER") and isinstance(l.get("line"), (int, float)):
                    props.append({"source": "gamescript", "sport": sport, "player": player, "prop_type": lab,
                                  "line": float(l["line"]), "side": side, "expert": expert, "implied_prob": None})
                else:
                    skipped += 1
                continue
            hm = _re.match(r"^(.+?)\s+(over|under)\s+(\d+(?:\.\d+)?)\s+(.+)$", str(l.get("heading") or "").strip(), _re.I)
            if hm and _PS_STAT.get(hm.group(4).strip().lower()):
                props.append({"source": "gamescript", "sport": sport, "player": hm.group(1).strip(),
                              "prop_type": _PS_STAT[hm.group(4).strip().lower()], "line": float(hm.group(3)),
                              "side": hm.group(2).upper(), "expert": expert, "implied_prob": None})
                continue
            home, away = g.get("home_competitor_name"), g.get("away_competitor_name")
            res = parse_pickswise_selection(_re.sub(r"\s+(spread|ml|moneyline)$", "", str(l.get("heading") or ""), flags=_re.I), [home] if home else [], [away] if away else [])
            if not (home and away and res):
                skipped += 1
                if len(samples) < 6:
                    samples.append(str(l.get("heading"))[:50])
                continue
            market, pick, line = res
            if market in ("SPREAD", "MONEYLINE"):
                pick = home if pick == "home" else away
            records.append({"source": "gamescript", "sport": sport, "matchup": f"{away} @ {home}", "home": home,
                            "away": away, "market": market, "pick": pick, "line": line, "expert": expert, "implied_prob": None})
        except Exception:
            continue
    nai = 0
    for r in feeds[1]:
        try:
            g = r.get("game") or {}
            ko, sport = _ko(g.get("datetime")), _sport(r.get("league"))
            player = (r.get("player") or {}).get("name")
            side, lab = str(r.get("side") or "").upper(), _label(r.get("prop"))
            if (not sport or not ko or ko <= _tm.time() or ko > _tm.time() + 36 * 3600 or r.get("decision") != "pick"
                    or not player or not lab or side not in ("OVER", "UNDER") or not isinstance(r.get("line"), (int, float))):
                continue
            props.append({"source": "gamescript", "sport": sport, "player": player, "prop_type": lab,
                          "line": float(r["line"]), "side": side, "expert": "GameScript · AI", "implied_prob": None})
            nai += 1
        except Exception:
            continue
    props = list({(x["player"], x["prop_type"], x["line"], x["side"], x["expert"]): x for x in props}.values())
    log(f"  gamescript: {len(records)} game + {len(props)} prop picks ({nai} AI), feeds {len(feeds[0])}/{len(feeds[1])}, {skipped} unparsed e.g. {samples}")
    return records, props


def snapshot_sportscommand(today: str):
    """SportsCommand public prediction feed (model-authored; attributed 'SportsCommand · model').
    Spread / moneyline / total only, exact selected_team + line from the source, pre-game only."""
    import time as _tm
    from datetime import datetime as _dt
    sp = {"basketball_nba": "NBA", "americanfootball_nfl": "NFL", "icehockey_nhl": "NHL", "baseball_mlb": "MLB",
          "basketball_ncaab": "NCAAB", "americanfootball_ncaaf": "NCAAF", "basketball_wnba": "WNBA"}
    rows, off, total = [], 0, None
    try:
        while off < 10000:
            d = requests.get("https://sportscommand.ai/api/predictions/live", params={"limit": 500, "offset": off},
                             timeout=30, headers={"accept": "application/json", "user-agent": "Mozilla/5.0"})
            if d.status_code != 200:
                log(f"  sportscommand: HTTP {d.status_code}")
                break
            j = d.json()
            page = j.get("predictions") or j.get("picks") or j.get("data") or (j if isinstance(j, list) else [])
            rows += page
            total = j.get("total_count", total) if isinstance(j, dict) else total
            off += 500
            if not page or not (isinstance(j, dict) and j.get("has_more")):
                break
    except Exception as e:
        log(f"  sportscommand: fetch error — {e}")
        return [], []
    records, skipped, keys = [], 0, ""
    if rows:
        keys = ",".join(sorted(rows[0].keys()))[:300]
    for r in rows:
        try:
            sport = sp.get(str(r.get("sport") or "").lower())
            home, away = r.get("home_team"), r.get("away_team")
            raw_t = r.get("commence_time") or r.get("event_time") or r.get("game_time")
            ko = _dt.fromisoformat(str(raw_t).replace("Z", "+00:00")).timestamp()
            if (not sport or not home or not away or r.get("outcome") not in (None, "", "pending")
                    or ko <= _tm.time() or ko > _tm.time() + 36 * 3600):
                continue
            bt, line, sel = str(r.get("bet_type") or "").lower(), r.get("line"), r.get("selected_team")
            if bt == "total" and isinstance(line, (int, float)):
                m = re.search(r"\b(over|under)\b", str(r.get("pick") or ""), re.I)
                if not m:
                    skipped += 1
                    continue
                market, pick, ln = "TOTAL", f"{m.group(1).upper()} {float(line):g}", float(line)
            elif bt in ("spread", "moneyline") and sel in (home, away):
                if bt == "spread":
                    if not isinstance(line, (int, float)):
                        skipped += 1
                        continue
                    market, pick, ln = "SPREAD", sel, float(line) if sel == home else -float(line)
                else:
                    market, pick, ln = "MONEYLINE", sel, 0
            else:
                skipped += 1
                continue
            records.append({"source": "sportscommand", "sport": sport, "matchup": f"{away} @ {home}", "home": home,
                            "away": away, "market": market, "pick": pick, "line": ln,
                            "expert": "SportsCommand · model", "implied_prob": None})
        except Exception:
            continue
    log(f"  sportscommand: {len(records)} game picks, {len(rows)} fetched (total {total}), {skipped} unparsed; keys={keys}")
    return records, []


def snapshot_signalodds(today: str):
    """SignalOdds public v1 model predictions (unlocked rows only; model-authored, attributed by model name).
    Only selections that parse with certainty against the event's team names are kept."""
    import time as _tm
    from datetime import datetime as _dt
    sp = {"nba": "NBA", "nfl": "NFL", "nhl": "NHL", "mlb": "MLB", "cbb": "NCAAB", "cfb": "NCAAF", "wnba": "WNBA"}
    rows = []
    try:
        for pg in (1, 2, 3):
            r = requests.get("https://api.signalodds.com/v1/predictions", params={"date_filter": "upcoming", "limit": 100, "page": pg},
                             timeout=30, headers={"accept": "application/json", "user-agent": "Mozilla/5.0"})
            if r.status_code != 200:
                log(f"  signalodds: HTTP {r.status_code}")
                break
            j = r.json()
            d = j.get("data") if isinstance(j, dict) else j
            page = (d.get("items") if isinstance(d, dict) else d) or []
            rows += page
            if len(page) < 100:
                break
    except Exception as e:
        log(f"  signalodds: fetch error — {e}")
        return [], []
    records, locked, skipped, samples = [], 0, 0, []
    for r in rows:
        try:
            if r.get("locked") is True or r.get("is_locked") is True or not (r.get("selection") or r.get("pick")):
                locked += 1
                continue
            ev = r.get("event") or {}
            lg = ev.get("league") or {}
            sport = sp.get(str(lg.get("slug") or lg.get("odds_api_key") or "").lower().replace("americanfootball_", "").replace("basketball_", "").replace("icehockey_", "").replace("baseball_", ""))
            ko = _dt.fromisoformat(str(ev.get("start_time") or ev.get("commence_time") or ev.get("starts_at")).replace("Z", "+00:00")).timestamp()
            ht, at = ev.get("home_team") or {}, ev.get("away_team") or {}
            home, away = ht.get("full_name") or ht.get("name"), at.get("full_name") or at.get("name")
            if not (sport and home and away) or ko <= _tm.time() or ko > _tm.time() + 36 * 3600:
                continue
            model = (r.get("model") or {}).get("name") if isinstance(r.get("model"), dict) else r.get("model_name")
            res = parse_pickswise_selection(r.get("selection") or r.get("pick"), [home], [away])
            if not res:
                skipped += 1
                if len(samples) < 6:
                    samples.append(str(r.get("selection") or r.get("pick"))[:40])
                continue
            market, pick, line = res
            if market in ("SPREAD", "MONEYLINE"):
                pick = home if pick == "home" else away
            records.append({"source": "signalodds", "sport": sport, "matchup": f"{away} @ {home}", "home": home, "away": away,
                            "market": market, "pick": pick, "line": line,
                            "expert": f"SignalOdds · {model or 'model'}", "implied_prob": None})
        except Exception:
            continue
    log(f"  signalodds: {len(records)} game picks, {len(rows)} fetched, {locked} locked/empty, {skipped} unparsed e.g. {samples}")
    return records, []


def snapshot_espn_experts(today: str):
    """ESPN public NFL early-bet articles (Bowen / Maldonado / Moody): explicit spread/total headings only,
    event identity verified against ESPN's NFL scoreboard. NFL only; premium and prior-week text ignored."""
    import time as _tm
    from datetime import datetime as _dt
    try:
        from bs4 import BeautifulSoup
    except Exception:
        log("  espn_experts: bs4 missing")
        return [], []
    H = {"accept": "application/json", "user-agent": "Mozilla/5.0"}
    authors = {"Bowen": "Matt Bowen", "Maldonado": "Pamela Maldonado", "Moody": "Eric Moody"}
    try:
        sb = requests.get("https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard", timeout=30, headers=H).json()
        week = sb["week"]["number"]
        events = []
        for e in sb.get("events", []):
            cs = e["competitions"][0]["competitors"]
            hm = next(c["team"]["displayName"] for c in cs if c["homeAway"] == "home")
            aw = next(c["team"]["displayName"] for c in cs if c["homeAway"] == "away")
            ko = _dt.fromisoformat(str(e["date"]).replace("Z", "+00:00")).timestamp()
            if ko > _tm.time():
                events.append((hm, aw))
        disc = requests.get("https://site.web.api.espn.com/apis/search/v2", timeout=30, headers=H,
                            params={"query": f"NFL Week {week} early bets", "limit": 20}).json()
        contents = [c for r in disc.get("results", []) for c in (r.get("contents") or [])]
        ids = []
        for c in contents:
            link = c.get("link") or {}
            web = link.get("web") if isinstance(link, dict) else str(link)
            if (re.fullmatch(r"\d+", str(c.get("id"))) and "/espn/betting/story/" in str(web)
                    and re.search(rf"\bWeek\s+{week}\b", str(c.get("displayName") or ""), re.I)):
                ids.append(str(c["id"]))
        ids = list(dict.fromkeys(ids))[:8]
    except Exception as e:
        log(f"  espn_experts: discovery error — {e}")
        return [], []
    records = []
    for aid in ids:
        try:
            data = requests.get(f"https://content.core.api.espn.com/v1/sports/news/{aid}", timeout=30, headers=H).json()
            art = next((a for a in data.get("headlines", []) if str(a.get("id")) == aid), None)
            if not art or art.get("premium") is not False or art.get("root") != "espn/betting" or not isinstance(art.get("story"), str):
                continue
            posted = _dt.fromisoformat(str(art.get("originallyPosted") or art.get("published")).replace("Z", "+00:00")).timestamp()
            if posted > _tm.time() or _tm.time() - posted > 10 * 86400:
                continue
            soup = BeautifulSoup(art["story"], "html.parser")
            log(f"  espn_experts: article {aid} '{str(art.get('headline'))[:60]}' h2s={[h.get_text()[:40] for h in soup.find_all('h2')][:8]} events={len(events)}")
            for h2 in soup.find_all("h2"):
                sel = re.sub(r"\s+", " ", h2.get_text().replace("\xa0", " ")).strip()
                if not re.search(r"[+-]\d+(?:\.\d+)?|\b(?:OVER|UNDER)\s+\d", sel, re.I):
                    continue
                key = re.sub(r"[^a-z0-9]", "", sel.lower())
                cand = [(hm, aw) for hm, aw in events if re.sub(r"[^a-z0-9]", "", hm.lower()) in key or re.sub(r"[^a-z0-9]", "", aw.lower()) in key]
                if len(cand) != 1:
                    # Totals headings name no team; need both teams in the heading to be certain.
                    cand = [(hm, aw) for hm, aw in events if re.sub(r"[^a-z0-9]", "", hm.lower()) in key and re.sub(r"[^a-z0-9]", "", aw.lower()) in key]
                    if len(cand) != 1:
                        continue
                hm, aw = cand[0]
                res = parse_pickswise_selection(re.sub(r"\s+(?:vs\.?|at|@)\s+.+$", "", sel.replace("\xa0", " ").strip(), flags=re.I), [hm], [aw])
                if not res:
                    continue
                market, pick, line = res
                if market in ("SPREAD", "MONEYLINE"):
                    pick = hm if pick == "home" else aw
                for sib in h2.find_next_siblings():
                    if sib.name == "h2":
                        break
                    m = re.match(r"^(Bowen|Maldonado|Moody):", sib.get_text().strip()) if sib.name == "p" else None
                    if m:
                        records.append({"source": "espn", "sport": "NFL", "matchup": f"{aw} @ {hm}", "home": hm, "away": aw,
                                        "market": market, "pick": pick, "line": line, "expert": authors[m.group(1)], "implied_prob": None})
        except Exception:
            continue
    log(f"  espn_experts: {len(records)} NFL picks from {len(ids)} articles (week {week})")
    return records, []


def snapshot_boxscore(today: str):
    """The Box Score (public NFL model). Player picks only: explicit market + selection + line from the source,
    verified-safe stat labels only. Game predictions are not turned into sides (that would be inference)."""
    from datetime import datetime as _dt, timezone as _tz
    now = _dt.now(_tz.utc)
    season = now.year - 1 if now.month < 3 else now.year
    sep1 = _dt(season, 9, 1, tzinfo=_tz.utc)
    first_mon = 1 + ((8 - ((sep1.weekday() + 1) % 7)) % 7)
    first_thu = _dt(season, 9, first_mon + 3, tzinfo=_tz.utc)
    week = max(1, min(22, int((now - first_thu).total_seconds() // (7 * 86400)) + 1))
    try:
        r = requests.get("https://api.the-box-score.com/api/nfl/player-predictions/picks", timeout=30,
                         params={"season": season, "week": week}, headers={"accept": "application/json", "user-agent": "Mozilla/5.0"})
        if r.status_code != 200:
            log(f"  boxscore: HTTP {r.status_code}")
            return [], []
        j = r.json()
        rows = j if isinstance(j, list) else (j.get("data") or j.get("results") or j.get("picks") or [])
    except Exception as e:
        log(f"  boxscore: fetch error — {e}")
        return [], []
    lab = {"player_reception_yds": "Receiving Yards", "player_receiving_yds": "Receiving Yards", "receiving_yards": "Receiving Yards",
           "player_rush_yds": "Rushing Yards", "player_rushing_yds": "Rushing Yards", "rushing_yards": "Rushing Yards",
           "player_pass_yds": "Passing Yards", "player_passing_yds": "Passing Yards", "passing_yards": "Passing Yards"}
    props, markets = [], {}
    for x in rows:
        try:
            mk = str(x.get("market") or x.get("market_key") or "").lower()
            markets[mk] = markets.get(mk, 0) + 1
            side = str(x.get("selection") or x.get("side") or "").upper()
            player, line = x.get("player") or x.get("player_name"), x.get("line")
            if mk in lab and side in ("OVER", "UNDER") and player and isinstance(line, (int, float)):
                props.append({"source": "boxscore", "sport": "NFL", "player": player, "prop_type": lab[mk], "line": float(line),
                              "side": side, "expert": "The Box Score · model", "implied_prob": None})
        except Exception:
            continue
    props = list({(p["player"], p["prop_type"], p["line"], p["side"]): p for p in props}.values())
    log(f"  boxscore: {len(props)} prop picks, {len(rows)} fetched (season {season} wk {week}), markets={dict(list(markets.items())[:8])}, keys={sorted(rows[0].keys())[:20] if rows else []}")
    return [], props


def snapshot_actionnetwork_experts(today: str):
    """Action Network public expert picks (human experts; no login). Published, pre-game picks only.
    Side comes from the pick's own type (ml_/spread_/total_ + home/away/over/under), the line from the play text;
    anything that does not resolve with certainty is skipped."""
    import time as _tm
    from datetime import datetime as _dt
    try:
        j = requests.get("https://api.actionnetwork.com/web/v1/users/experts/with_picks", timeout=40,
                         headers={"accept": "application/json", "user-agent": "Mozilla/5.0"}).json()
    except Exception as e:
        log(f"  actionnetwork_experts: fetch error — {e}")
        return [], []
    games, props, skipped, samples, n = [], [], 0, [], 0
    for prof in j.get("profiles", []) or []:
        author = prof.get("name") or prof.get("username")
        for pk in prof.get("picks", []) or []:
            try:
                if str(pk.get("status") or "").lower() != "published" or not author:
                    continue
                n += 1
                g = pk.get("game") or {}
                sport = _PS_SPORT.get(str(pk.get("league_name") or "").lower())
                ko = _dt.fromisoformat(str(pk.get("starts_at") or g.get("start_time")).replace("Z", "+00:00")).timestamp()
                if not sport or ko <= _tm.time() or ko > _tm.time() + 36 * 3600:
                    continue
                play, typ = str(pk.get("play") or "").strip(), str(pk.get("type") or "").lower()
                teams = {t.get("id"): t for t in (g.get("teams") or [])}
                ht, at = teams.get(g.get("home_team_id")) or {}, teams.get(g.get("away_team_id")) or {}
                home, away = ht.get("full_name") or ht.get("display_name"), at.get("full_name") or at.get("display_name")
                if pk.get("player_id") is not None or "prop" in typ or "player" in typ:
                    m = re.match(r"^(.+?)\s+(over|under)\s+(\d+(?:\.\d+)?)\s+(.+)$", play, re.I)
                    lab = _PS_STAT.get(m.group(4).strip().lower()) if m else None
                    if m and lab:
                        props.append({"source": "actionnetwork_experts", "sport": sport, "player": m.group(1).strip(),
                                      "prop_type": lab, "line": float(m.group(3)), "side": m.group(2).upper(),
                                      "expert": f"Action Network · {author}", "implied_prob": None})
                    else:
                        skipped += 1
                    continue
                if not (home and away):
                    skipped += 1
                    continue
                num = re.search(r"([+-]?\d+(?:\.\d+)?)\s*$", play)
                expert = f"Action Network · {author}"
                if typ in ("over", "under") or (typ.startswith("total_") and typ.endswith(("_over", "_under"))):
                    v = pk.get("value")
                    if not isinstance(v, (int, float)):
                        mv = re.search(r"(\d+(?:\.\d+)?)\s*$", play)
                        v = float(mv.group(1)) if mv else None
                    if v is None or not re.match(r"^(over|under)\b", play, re.I) and typ not in ("over", "under") and not typ.startswith("total_"):
                        skipped += 1
                        continue
                    side = "OVER" if typ.endswith("over") else "UNDER"
                    games.append({"source": "actionnetwork_experts", "sport": sport, "matchup": f"{away} @ {home}", "home": home,
                                  "away": away, "market": "TOTAL", "pick": f"{side} {float(v):g}", "line": float(v),
                                  "expert": expert, "implied_prob": None})
                elif typ.startswith("ml_") and typ.endswith(("_home", "_away")):
                    t = home if typ.endswith("_home") else away
                    games.append({"source": "actionnetwork_experts", "sport": sport, "matchup": f"{away} @ {home}", "home": home,
                                  "away": away, "market": "MONEYLINE", "pick": t, "line": 0, "expert": expert, "implied_prob": None})
                elif typ.startswith("spread_") and typ.endswith(("_home", "_away")) and num:
                    ln = float(num.group(1))
                    is_home = typ.endswith("_home")
                    games.append({"source": "actionnetwork_experts", "sport": sport, "matchup": f"{away} @ {home}", "home": home,
                                  "away": away, "market": "SPREAD", "pick": home if is_home else away,
                                  "line": ln if is_home else -ln, "expert": expert, "implied_prob": None})
                else:
                    skipped += 1
                    if len(samples) < 6:
                        samples.append(f"{typ}:{play[:30]}")
            except Exception:
                continue
    games = list({(x["matchup"], x["market"], x["pick"], x["expert"]): x for x in games}.values())
    log(f"  actionnetwork_experts: {len(games)} game + {len(props)} prop picks, {n} published, {skipped} unparsed e.g. {samples}")
    return games, props


def snapshot_propscope(today: str):
    """PropScope model leans (NBA/NFL player props), read from the rendered public page in headless Chromium.
    Model-attributed ('PropScope · model'), unproven until the gate says otherwise; verified-safe stat labels only."""
    import time as _tm
    from datetime import datetime as _dt
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        log("  propscope: playwright missing")
        return [], []
    js = """(() => {
      const D = window.PG.data, M = window.PG.model, R = window.PG_REAL;
      const num = v => typeof v === 'number' && Number.isFinite(v) ? v : null;
      const tips = {};
      for (const sport of ['nba','nfl']) for (const f of ((R[sport] && R[sport].fixtures) || [])) tips[sport + '-g' + f.g] = f.tip || null;
      const out = [];
      for (const prop of D.allProps || []) {
        if (!prop.real) continue;
        const player = D.playerById[prop.playerId], fx = D.fixtureById[prop.fixtureId];
        if (!player || !fx) continue;
        let proj = null; try { proj = M.projectProp(prop); } catch (e) { proj = null; }
        if (!proj || (proj.lean !== 'over' && proj.lean !== 'under')) continue;
        out.push({sport: prop.sport, stat: prop.stat, player: player.name, line: num(prop.line), lean: proj.lean,
                  pOver: num(proj.pOver), start: tips[prop.fixtureId] || null});
      }
      return out;
    })()"""
    lab = {"bk_pts": "Points", "bk_reb": "Rebounds", "bk_ast": "Assists", "bk_3pm": "3-Pointers Made",
           "fb_pyds": "Passing Yards", "fb_ryds": "Rushing Yards", "fb_recyds": "Receiving Yards"}
    rows = []
    try:
        with sync_playwright() as pw:
            br = pw.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
            pg = br.new_context().new_page()
            pg.goto("https://propscopeapp.com/props.html", wait_until="domcontentloaded", timeout=45000)
            pg.wait_for_function("window.PG && window.PG.data && window.PG.model && window.PG_REAL", timeout=30000)
            rows = pg.evaluate(js) or []
            br.close()
    except Exception as e:
        log(f"  propscope: browser error — {str(e)[:160]}")
        return [], []
    props, skipped = [], 0
    for r in rows:
        try:
            ko = _dt.fromisoformat(str(r.get("start")).replace("Z", "+00:00")).timestamp() if r.get("start") else None
            L = lab.get(r.get("stat"))
            if not (L and ko and isinstance(r.get("line"), (int, float)) and _tm.time() < ko < _tm.time() + 36 * 3600):
                skipped += 1
                continue
            props.append({"source": "propscope", "sport": str(r["sport"]).upper(), "player": r["player"], "prop_type": L,
                          "line": float(r["line"]), "side": r["lean"].upper(), "expert": "PropScope · model", "implied_prob": None})
        except Exception:
            continue
    props = list({(p["player"], p["prop_type"], p["line"], p["side"]): p for p in props}.values())
    log(f"  propscope: {len(props)} prop leans, {len(rows)} with a lean, {skipped} filtered")
    return [], props


def snapshot_potd(today: str):
    """POTD.lol top cappers (human; 100+ tracked picks, >= +3% ROI, US leagues; Pickswise/SportsCapping excluded
    because they are collected directly). Read from the public page in headless Chromium; if the site serves a
    challenge instead of data, this returns nothing. Picks are tied to exactly one ESPN game by team nickname."""
    import time as _tm
    from datetime import datetime as _dt
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        log("  potd: playwright missing")
        return [], []
    holder = {"rows": None, "counts": None, "seen": []}
    try:
        with sync_playwright() as pw:
            br = pw.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
            ctx = br.new_context(user_agent="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/138.0 Safari/537.36")
            pg = ctx.new_page()
            def on_resp(res):
                try:
                    if "/api/" in res.url:
                        holder["seen"].append(f"{res.status} {res.url.split('potd.lol')[-1][:70]}")
                    if res.status != 200:
                        return
                    u = res.url
                    if u.endswith("/api/data/today"):
                        j = res.json()
                        if isinstance(j, list):
                            holder["rows"] = j
                    elif u.endswith("/api/handicappers/approved-counts"):
                        j = res.json()
                        if isinstance(j, dict):
                            holder["counts"] = j
                except Exception:
                    pass
            pg.on("response", on_resp)
            pg.goto("https://www.potd.lol/today", wait_until="domcontentloaded", timeout=45000)
            for _ in range(80):
                if holder["rows"] is not None and holder["counts"] is not None:
                    break
                pg.wait_for_timeout(300)
            title = pg.title()
            if holder["counts"] is None:
                log(f"  potd: api calls seen: {holder['seen'][:12]}")
            br.close()
    except Exception as e:
        log(f"  potd: browser error — {str(e)[:160]}")
        return [], []
    rows, counts = holder["rows"], holder["counts"] or {}
    if rows is None:
        log(f"  potd: no data feed received (page title: {title[:60]!r})")
        return [], []
    esp = {"NFL": "football/nfl", "NBA": "basketball/nba", "NHL": "hockey/nhl", "MLB": "baseball/mlb", "WNBA": "basketball/wnba",
           "NCAAF": "football/college-football&groups=80", "NCAAB": "basketball/mens-college-basketball&groups=50"}
    us = set(esp)
    cand = []
    _why = {}
    for r in rows:
        try:
            if r.get("deletedBy") or r.get("stashedBy") or r.get("replacedById"):
                continue
            lg = str(r.get("leagueName") or "").strip().upper()
            src = re.sub(r"[^a-z0-9]", "", str(r.get("sourceName") or "").lower())
            if lg not in us or src in ("pickswise", "sportscapping"):
                continue
            n = float(counts.get(str(r.get("userId")), 0) or 0)
            roi, uw = float(r.get("snapRoi")), float(r.get("snapUnitsWon"))
            ko = _dt.fromisoformat(str(r.get("matchKickoff")).replace("Z", "+00:00")).timestamp()
            _bad = "picks<100" if n < 100 else "roi<3" if roi < 3 else "units<=0" if uw <= 0 else "started" if ko <= _tm.time() else "far" if ko > _tm.time() + 36 * 3600 else None
            if _bad:
                _why[_bad] = _why.get(_bad, 0) + 1
                continue
            cand.append((r, lg, ko))
        except Exception as _e:
            _why["err:" + type(_e).__name__] = _why.get("err:" + type(_e).__name__, 0) + 1
            continue
    log(f"  potd: counts={len(counts)} users, rejected={_why}, sample={ {k: rows[0].get(k) for k in ('leagueName','sourceName','snapRoi','snapUnitsWon','matchKickoff','userId')} if rows else None}")
    games = {}
    for lg in {c[1] for c in cand}:
        for off in range(0, 3):
            day = (datetime.now(timezone.utc) + timedelta(days=off)).strftime("%Y%m%d")
            try:
                d = requests.get(f"https://site.api.espn.com/apis/site/v2/sports/{esp[lg].split('&')[0]}/scoreboard?dates={day}&limit=500" +
                                 ("&" + esp[lg].split("&", 1)[1] if "&" in esp[lg] else ""), timeout=30).json()
            except Exception:
                continue
            for ev in d.get("events", []):
                try:
                    cs = ev["competitions"][0]["competitors"]
                    h = next(c["team"] for c in cs if c["homeAway"] == "home")
                    a = next(c["team"] for c in cs if c["homeAway"] == "away")
                    games[(lg, ev["id"])] = {"ko": _dt.fromisoformat(ev["date"].replace("Z", "+00:00")).timestamp(), "home": h, "away": a}
                except Exception:
                    continue
    def names(t):
        return {re.sub(r"[^a-z0-9]", "", str(x).lower()) for x in (t.get("displayName"), t.get("shortDisplayName"), t.get("name"), t.get("location")) if x}
    def nk(x):
        return re.sub(r"[^a-z0-9]", "", str(x or "").lower())
    statmap = {"pts": "Points", "points": "Points", "reb": "Rebounds", "rebounds": "Rebounds", "ast": "Assists", "assists": "Assists",
               "3pm": "3-Pointers Made", "threes": "3-Pointers Made", "passing yds": "Passing Yards", "pass yds": "Passing Yards",
               "passing yards": "Passing Yards", "rushing yds": "Rushing Yards", "rush yds": "Rushing Yards", "rushing yards": "Rushing Yards",
               "receiving yds": "Receiving Yards", "rec yds": "Receiving Yards", "receiving yards": "Receiving Yards",
               "sog": "Shots on Goal", "shots on goal": "Shots on Goal"}
    records, props, skipped = [], [], 0
    for r, lg, ko in cand:
        try:
            ha, aa = nk(r.get("matchAwayNickname")), nk(r.get("matchHomeNickname"))
            found = [g for (l, _i), g in games.items() if l == lg and abs(g["ko"] - ko) <= 12 * 3600 and
                     ((ha in names(g["away"]) and aa in names(g["home"])) or (ha in names(g["home"]) and aa in names(g["away"])))]
            if len(found) != 1:
                skipped += 1
                continue
            g = found[0]
            home, away = g["home"]["displayName"], g["away"]["displayName"]
            who = str(r.get("displayName") or r.get("username") or "capper")
            expert = f"POTD · {who}"
            text = str(r.get("pickProp") or "").strip()
            if re.search(r"\)\s*\+\s*", text):
                skipped += 1
                continue
            m = re.match(r"^.+?\s+vs\s+.+?\s+([ou])(\d+(?:\.\d+)?)\s*(?:points|pts|tg|goals|runs)?$", text, re.I)
            if m:
                v = float(m.group(2))
                records.append({"source": "potd", "sport": lg, "matchup": f"{away} @ {home}", "home": home, "away": away, "market": "TOTAL",
                                "pick": f"{'OVER' if m.group(1).lower() == 'o' else 'UNDER'} {v:g}", "line": v, "expert": expert, "implied_prob": None})
                continue
            m = re.match(r"^(.+?)\s+ML(?:\s*\(vs\s+[^)]+\))?$", text, re.I)
            if m:
                side = "home" if nk(m.group(1)) in names(g["home"]) else "away" if nk(m.group(1)) in names(g["away"]) else None
                if side:
                    records.append({"source": "potd", "sport": lg, "matchup": f"{away} @ {home}", "home": home, "away": away, "market": "MONEYLINE",
                                    "pick": home if side == "home" else away, "line": 0, "expert": expert, "implied_prob": None})
                    continue
            m = re.match(r"^(.+?)\s+([+-]\d+(?:\.\d+)?)(?:\s*\(vs\s+[^)]+\))?$", text, re.I)
            if m and abs(float(m.group(2))) < 100:
                side = "home" if nk(m.group(1)) in names(g["home"]) else "away" if nk(m.group(1)) in names(g["away"]) else None
                if side:
                    ln = float(m.group(2))
                    records.append({"source": "potd", "sport": lg, "matchup": f"{away} @ {home}", "home": home, "away": away, "market": "SPREAD",
                                    "pick": home if side == "home" else away, "line": ln if side == "home" else -ln, "expert": expert, "implied_prob": None})
                    continue
            m = re.match(r"^(.+?)\s+([ou])(\d+(?:\.\d+)?)\s+(.+?)(?:\s*\([^)]+\))?$", text, re.I)
            if m and statmap.get(m.group(4).strip().lower()):
                props.append({"source": "potd", "sport": lg, "player": m.group(1).strip(), "prop_type": statmap[m.group(4).strip().lower()],
                              "line": float(m.group(3)), "side": "OVER" if m.group(2).lower() == "o" else "UNDER", "expert": expert, "implied_prob": None})
                continue
            skipped += 1
        except Exception:
            continue
    records = list({(x["matchup"], x["market"], x["pick"], x["expert"]): x for x in records}.values())
    log(f"  potd: {len(records)} game + {len(props)} prop picks from {len(cand)} qualifying rows of {len(rows)}, {skipped} unparsed/unaligned")
    return records, props


_TC_HANDLES = ("bookie___bandit", "bettingwithape", "ostrinetwinspicks69", "circlethewinning", "sniperskylocks")
_TC_ESPN = {"NFL": "football/nfl", "NBA": "basketball/nba", "NHL": "hockey/nhl", "MLB": "baseball/mlb", "WNBA": "basketball/wnba",
            "NCAAF": "football/college-football&groups=80", "NCAAB": "basketball/mens-college-basketball&groups=50"}
# Only stats the grader resolves correctly; props limited to NFL / NBA.
_TC_PROPS = [(r"^pass(?:ing)?(?: yards| yds)?$", "Passing Yards", ("NFL",)), (r"^rush(?:ing)?(?: yards| yds)$", "Rushing Yards", ("NFL",)),
             (r"^rec(?:eiving)? (?:yards|yds)$", "Receiving Yards", ("NFL",)), (r"^(?:points|pts)$", "Points", ("NBA",)),
             (r"^(?:rebounds|reb)$", "Rebounds", ("NBA",)), (r"^(?:assists|ast)$", "Assists", ("NBA",))]
_TC_SKIP = re.compile(r"[✅❌]|\bresults?\b|\brecord\b|\bcashed\b|\bupdate\b|\brecap\b|hit rate|touchdown!|\bpaid\b|first (?:td|touchdown)", re.I)


def _tc_norm(x):
    return re.sub(r"\s+(?:jr|sr|ii|iii|iv)$", "", re.sub(r"[^a-z0-9 ]", "", str(x).lower())).strip()


def _tc_team_is(names, wanted):
    w = _tc_norm(wanted)
    return any(_tc_norm(n) == w or _tc_norm(n) == w + "s" for n in names)


def _tc_parse_line(inp):
    """One post line -> leg dict, or None. Mirrors the reference collector's grammar; unknown formats are skipped."""
    line = re.sub(r"[^A-Za-z0-9).]+$", "", re.sub(r"^[^A-Za-z0-9]+", "", inp)).strip()
    tag = None
    m = re.search(r"\((NFL|NBA|NHL|NCAAF|NCAAB)\)$", line, re.I)
    if m:
        tag = m.group(1).upper()
        line = re.sub(r"\s*\([^)]*\)$", "", line)
    m = re.search(r"\s*\(?([+-]\d{3,4})\)?$", line)
    if m:
        line = line[:m.start()].strip()
    base = {"tag": tag}
    m = re.match(r"^(.+?)/(.+?) (over|under) (\d+(?:\.\d+)?)(?: pts| points| goals)?$", line, re.I)
    if m:
        return {**base, "type": "total", "teams": (m.group(1), m.group(2)), "side": m.group(3).upper(), "line": float(m.group(4))}
    def prop(player, side, value, market):
        for pat, lab, sps in _TC_PROPS:
            if re.match(pat, market.strip(), re.I):
                return {**base, "type": "prop", "player": player, "side": side, "line": value, "market": lab, "sports": sps}
        return None
    m = re.match(r"^(.+?) (\d+)\+ (.+)$", line)
    if m:
        return prop(m.group(1), "OVER", int(m.group(2)) - 0.5, m.group(3))
    m = re.match(r"^(.+?) (over|under|o|u) ?(\d+(?:\.\d+)?) (.+)$", line, re.I)
    if m:
        return prop(m.group(1), "OVER" if m.group(2)[0].lower() == "o" else "UNDER", float(m.group(3)), m.group(4))
    m = re.match(r"^(.+?) ML$", line, re.I)
    if m:
        return {**base, "type": "moneyline", "team": m.group(1)}
    m = re.match(r"^(.+?) ([+-]\d{1,2}(?:\.\d+)?)$", line)
    if m and abs(float(m.group(2))) < 40:
        return {**base, "type": "spread", "team": m.group(1), "line": float(m.group(2))}
    return None


def _tc_header_sport(text):
    pats = [("NFL", r"\bNFL\b|\bMNF\b|\bSNF\b|\bTD\b|TOUCHDOWN"), ("NBA", r"\bNBA\b"), ("NHL", r"\bNHL\b"),
            ("NCAAF", r"\bNCAAF\b|\bCFB\b"), ("NCAAB", r"\bNCAAB\b|\bCBB\b")]
    f = [n for n, pt in pats if re.search(pt, text, re.I)]
    return f[0] if len(f) == 1 else None


def snapshot_threads_cappers(today: str):
    """Owner-selected Threads cappers (e.g. @bookie___bandit), read from ThreadLook's public mirror.
    A line is kept only when it ties to exactly one upcoming ESPN game (and, for props, one rostered player) and the
    post's date window matches the game day. Results/recaps and anything ambiguous are skipped, never guessed."""
    import time as _tm
    from datetime import datetime as _dt
    from zoneinfo import ZoneInfo
    now = _tm.time()
    H = {"user-agent": "Mozilla/5.0"}
    def dec(t):
        return (t.replace("&#x27;", "'").replace("&#39;", "'").replace("&quot;", '"').replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&"))
    posts, failed = [], []
    for h in _TC_HANDLES:
        try:
            r = requests.get(f"https://threadlook.com/profile/{h}", headers=H, timeout=30)
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code}")
            got = 0
            for block in r.text.split("data-post-item")[1:]:
                tm = re.search(r"whitespace-pre-line[^>]*>([\s\S]*?)</p>", block)
                dm = re.search(r"ml-auto[^>]*>\s*([A-Z][a-z]{2} \d{1,2}, \d{4})", block)
                pm = re.search(r"/post/(\d+)", block)
                if not (tm and dm and pm):
                    continue
                try:
                    d = _dt.strptime(dm.group(1), "%b %d, %Y").date()
                except Exception:
                    continue
                text = dec(re.sub(r"<[^>]+>", "", tm.group(1)))
                got += 1
                if (datetime.now(timezone.utc).date() - d).days <= 7 and not _TC_SKIP.search(text):
                    posts.append({"handle": h, "date": d, "text": text})
            if not got:
                raise RuntimeError("no posts")
        except Exception as e:
            failed.append(f"@{h}: {str(e)[:40]}")
    legs_total = sum(1 for p in posts for ln in p["text"].split("\n") if _tc_parse_line(ln))
    if not legs_total:
        log(f"  threads_cappers: 0 gradable lines in {len(posts)} recent posts; failed={failed}")
        return [], []
    sports = set()
    unnamed = False
    for p in posts:
        hs = _tc_header_sport(p["text"])
        for ln in p["text"].split("\n"):
            lg = _tc_parse_line(ln)
            if lg:
                sp = lg["tag"] or hs
                if sp:
                    sports.add(sp)
                else:
                    unnamed = True
    if unnamed:
        sports |= {"NFL", "NBA", "NHL"}
    games = []
    for sp in sports:
        base, _, grp = _TC_ESPN[sp].partition("&")
        for off in range(-1, 7):
            day = (datetime.now(timezone.utc) + timedelta(days=off)).strftime("%Y%m%d")
            try:
                d = requests.get(f"https://site.api.espn.com/apis/site/v2/sports/{base}/scoreboard?dates={day}&limit=500" + (f"&{grp}" if grp else ""),
                                 timeout=30).json()
            except Exception:
                continue
            for ev in d.get("events", []):
                try:
                    cs = ev["competitions"][0]["competitors"]
                    hm = next(c["team"] for c in cs if c["homeAway"] == "home")
                    aw = next(c["team"] for c in cs if c["homeAway"] == "away")
                    ko = _dt.fromisoformat(ev["date"].replace("Z", "+00:00")).timestamp()
                    nm = lambda t: [x for x in (t.get("displayName"), t.get("shortDisplayName"), t.get("name"), t.get("location")) if x]
                    games.append({"id": f"{sp}:{ev['id']}", "sport": sp, "ko": ko, "iso": ev["date"], "home": hm, "away": aw,
                                  "hn": nm(hm), "an": nm(aw), "hid": f"{sp}:{hm['id']}", "aid": f"{sp}:{aw['id']}"})
                except Exception:
                    continue
    games = list({g["id"]: g for g in games}.values())
    ny = ZoneInfo("America/New_York")
    def eastern(ts):
        return _dt.fromtimestamp(ts, ny).date()
    wd = ["SUNDAY", "MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY"]
    def on_day(post, g):
        day, text = eastern(g["ko"]), post["text"].upper()
        m = re.search(r"\b(\d{1,2})\.(\d{1,2})\.(\d{2})\b", text)
        if m:
            try:
                return day == date(2000 + int(m.group(3)), int(m.group(1)), int(m.group(2)))
            except Exception:
                return False
        named = 1 if re.search(r"\bMNF\b", text) else 0 if re.search(r"\bSNF\b", text) else 4 if re.search(r"\bTNF\b", text) else \
            next((i for i, w in enumerate(wd) if re.search(rf"\b{w}\b", text)), -1)
        if named >= 0:
            return (day.weekday() + 1) % 7 == named and post["date"] - timedelta(days=1) <= day <= post["date"] + timedelta(days=4)
        return post["date"] - timedelta(days=1) <= day <= post["date"] + timedelta(days=3 if g["sport"] == "NFL" else 0)
    rosters = {}
    def roster(tid):
        if tid in rosters:
            return rosters[tid]
        sp, _, i = tid.partition(":")
        out = []
        try:
            d = requests.get(f"https://site.api.espn.com/apis/site/v2/sports/{_TC_ESPN[sp].split('&')[0]}/teams/{i}/roster", timeout=30).json()
            for a in d.get("athletes", []):
                for x in (a.get("items") or [a]):
                    if x.get("displayName"):
                        out.append(x["displayName"])
        except Exception:
            pass
        rosters[tid] = out
        return out
    records, props, seen = [], [], set()
    for post in posts:
        hs = _tc_header_sport(post["text"])
        for ln in post["text"].split("\n"):
            lg = _tc_parse_line(ln)
            if not lg:
                continue
            sp = lg["tag"] or hs
            open_g = sorted([g for g in games if g["ko"] > now and g["ko"] < now + 48 * 3600 and (not sp or g["sport"] == sp) and on_day(post, g)], key=lambda g: g["ko"])
            expert = f"Threads · @{post['handle']}"
            try:
                if lg["type"] == "total":
                    ms = [g for g in open_g if any(_tc_team_is(t, lg["teams"][0]) for t in (g["hn"], g["an"])) and any(_tc_team_is(t, lg["teams"][1]) for t in (g["hn"], g["an"]))]
                    if len({g["sport"] for g in ms}) != 1:
                        continue
                    g = ms[0]
                    k = (g["id"], "T", lg["side"], lg["line"], expert)
                    if k not in seen:
                        seen.add(k)
                        records.append({"source": "threads_cappers", "sport": g["sport"], "matchup": f"{g['away']['displayName']} @ {g['home']['displayName']}",
                                        "home": g["home"]["displayName"], "away": g["away"]["displayName"], "market": "TOTAL",
                                        "pick": f"{lg['side']} {lg['line']:g}", "line": lg["line"], "expert": expert, "implied_prob": None})
                elif lg["type"] == "prop":
                    cands = []
                    for g in open_g:
                        if g["sport"] not in lg["sports"]:
                            continue
                        for tid in (g["hid"], g["aid"]):
                            for nm_ in roster(tid):
                                a, b = _tc_norm(nm_), _tc_norm(lg["player"])
                                if a == b or (" " not in lg["player"].strip() and a.split(" ")[-1] == b):
                                    cands.append((nm_, g))
                    if len({n for n, _g in cands}) != 1:
                        continue
                    nm_, g = cands[0]
                    k = (nm_, lg["market"], lg["line"], lg["side"], expert)
                    if k not in seen:
                        seen.add(k)
                        props.append({"source": "threads_cappers", "sport": g["sport"], "player": nm_, "prop_type": lg["market"], "line": lg["line"],
                                      "side": lg["side"], "expert": expert, "implied_prob": None})
                else:
                    ms = [g for g in open_g if _tc_team_is(g["hn"], lg["team"]) or _tc_team_is(g["an"], lg["team"])]
                    if not ms or len({g["sport"] for g in ms}) != 1:
                        continue
                    g = ms[0]
                    is_home = _tc_team_is(g["hn"], lg["team"])
                    hmn, awn = g["home"]["displayName"], g["away"]["displayName"]
                    k = (g["id"], lg["type"], is_home, lg.get("line"), expert)
                    if k in seen:
                        continue
                    seen.add(k)
                    records.append({"source": "threads_cappers", "sport": g["sport"], "matchup": f"{awn} @ {hmn}", "home": hmn, "away": awn,
                                    "market": "MONEYLINE" if lg["type"] == "moneyline" else "SPREAD", "pick": hmn if is_home else awn,
                                    "line": 0 if lg["type"] == "moneyline" else (lg["line"] if is_home else -lg["line"]),
                                    "expert": expert, "implied_prob": None})
            except Exception:
                continue
    log(f"  threads_cappers: {len(records)} game + {len(props)} prop picks from {len(posts)} recent posts, {legs_total} parsed lines, {len(games)} games, failed={failed}")
    return records, props


def snapshot_bobbysbets(today: str):
    """Bobby's Bets curated picks (public JSON, no login): player props with hit-rate context. One source
    ('bobbysbets'); only stat labels the grader resolves correctly are kept, the rest are counted and skipped."""
    props, unmapped = [], {}
    extra = {"pts": "Points", "reb": "Rebounds", "ast": "Assists", "stl": "Steals", "blk": "Blocks", "threes": "3-Pointers Made",
             "3pm": "3-Pointers Made", "pass yds": "Passing Yards", "rush yds": "Rushing Yards", "rec yds": "Receiving Yards",
             "sog": "Shots on Goal"}
    for sp in ("nba", "wnba", "nfl", "nhl"):
        try:
            r = requests.get(f"https://app.bobbysbets.com/api/{sp}/picks", timeout=30,
                             headers={"user-agent": "Mozilla/5.0", "accept": "application/json"})
            if r.status_code != 200:
                continue
            picks = r.json().get("picks", [])
        except Exception as e:
            log(f"  bobbysbets {sp}: error — {str(e)[:80]}")
            continue
        for pk in picks:
            try:
                raw = str(pk.get("stat_category") or "").strip().lower().replace("_", " ")
                lab = _PS_STAT.get(raw) or extra.get(raw)
                side = str(pk.get("label") or "").strip().upper()
                line = float(pk.get("line"))
                player = str(pk.get("player_name") or "").strip()
                if not lab or side not in ("OVER", "UNDER") or not player:
                    unmapped[raw or "?"] = unmapped.get(raw or "?", 0) + 1
                    continue
                props.append({"source": "bobbysbets", "sport": sp.upper(), "player": player, "prop_type": lab, "line": line,
                              "side": side, "expert": "Bobby's Bets", "implied_prob": None})
            except Exception:
                continue
    log(f"  bobbysbets: {len(props)} prop picks; unmapped stats={dict(list(unmapped.items())[:8])}")
    return [], props


def snapshot_bettingpros_props(today: str) -> list:
    """BettingPros recommended-side props (bet_signals probability) from the combined Gist."""
    combined = gist_read("betcouncil_bettingpros_combined.json") or {}
    records = []
    for sport, labels in _BP_SAFE.items():
        for p in (combined.get(sport) or {}).get("props", []):
            label = labels.get(p.get("market_id"))
            proj = p.get("projection") or {}
            side = str(proj.get("recommended_side") or "").lower()
            if not label or side not in ("over", "under"):
                continue
            leg = p.get(side) or {}
            name = (p.get("participant") or {}).get("name")
            if not name or leg.get("line") is None:
                continue
            records.append({"source": "bettingpros", "sport": sport, "player": name, "prop_type": label,
                            "line": leg["line"], "side": side.upper(),
                            "implied_prob": proj.get("probability")})
    log(f"  bettingpros props: {len(records)} recommended-side picks")
    return records


def snapshot_rithmm(today: str):
    """Rithmm explicit model recommendations (bet_recommended, unlocked, explicit side) collected by
    scripts/rithmm_collector.py. One provider, attributed to its models -- never independent votes.
    Ignores data older than 36h so a dead login can't keep re-recording yesterday's picks."""
    d = gist_read("betcouncil_rithmm.json") or {}
    try:
        age_h = (datetime.now(timezone.utc) - datetime.fromisoformat(str(d.get("captured_at")))).total_seconds() / 3600
    except Exception:
        age_h = 1e9
    if age_h > 36 or d.get("status") != "ok":
        log(f"  rithmm: skipped (status={d.get('status')}, age={age_h:.0f}h)")
        return [], []
    games, props = d.get("games") or [], d.get("props") or []
    log(f"  rithmm: {len(games)} game picks, {len(props)} prop picks")
    return games, props


def main() -> int:
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        log("FATAL: GITHUB_TOKEN not set")
        return 1

    today = date.today().isoformat()
    debug_info = {"today": today, "run_id": os.environ.get("GITHUB_RUN_ID", "local"), "steps": [], "error": None}

    try:
        fp_de_records = snapshot_favoredprops(today) + snapshot_draftedge(today)
        debug_info["steps"].append(f"favoredprops+draftedge: {len(fp_de_records)}")
        known_players = {r["player"] for r in fp_de_records if r.get("player")}

        # DK Most Bet disabled: it is crowd popularity (no prediction claim) and its table is now
        # Event/Date/Market/Betslip-Line/Odds (anytime-TD style), which the old parser never matched.
        dk_records = []
        fl_records = snapshot_fantasylabs(today)
        debug_info["steps"].append(f"fantasylabs: {len(fl_records)}")
        bpp_records = snapshot_bettingpros_props(today)
        debug_info["steps"].append(f"bettingpros_props: {len(bpp_records)}")
        props_records = fp_de_records + dk_records + fl_records + bpp_records

        dimers_records = snapshot_dimers(today)
        debug_info["steps"].append(f"dimers: {len(dimers_records)}")
        covers_records = snapshot_covers(today)
        debug_info["steps"].append(f"covers: {len(covers_records)}")
        bp_records = []  # old game-pick BettingPros function was removed; props handled above
        sl_records = snapshot_sportsline(today)
        debug_info["steps"].append(f"sportsline: {len(sl_records)}")
        pw_records = snapshot_pickwatch(today)
        debug_info["steps"].append(f"pickwatch: {len(pw_records)}")
        # Covers named-analyst collector is parked (0 verified picks after 3 tries; needs a browser-grade parse). Enable with COVERS_EXPERTS=1.
        ce_records, ce_props = snapshot_covers_experts(today) if os.environ.get("COVERS_EXPERTS") == "1" else ([], [])
        debug_info["steps"].append(f"covers_experts: {len(ce_records)}")
        vs_records = snapshot_vsin_experts(today)
        debug_info["steps"].append(f"vsin: {len(vs_records)}")
        ps_records, ps_props = snapshot_pickswise(today)
        debug_info["steps"].append(f"pickswise: {len(ps_records)} games / {len(ps_props)} props")
        gs_games, gs_props = snapshot_gamescript(today)
        debug_info["steps"].append(f"gamescript: {len(gs_games)} games / {len(gs_props)} props")
        sc_games, _sc_p = snapshot_sportscommand(today)
        debug_info["steps"].append(f"sportscommand: {len(sc_games)} games")
        so_games, _so_p = snapshot_signalodds(today)
        debug_info["steps"].append(f"signalodds: {len(so_games)} games")
        es_games, _es_p = snapshot_espn_experts(today)
        debug_info["steps"].append(f"espn: {len(es_games)} games")
        _bx_g, bx_props = snapshot_boxscore(today)
        debug_info["steps"].append(f"boxscore: {len(bx_props)} props")
        an_games, an_props = snapshot_actionnetwork_experts(today)
        debug_info["steps"].append(f"actionnetwork_experts: {len(an_games)} games / {len(an_props)} props")
        _ps_g, psc_props = snapshot_propscope(today)
        debug_info["steps"].append(f"propscope: {len(psc_props)} props")
        po_games, po_props = snapshot_potd(today)
        debug_info["steps"].append(f"potd: {len(po_games)} games / {len(po_props)} props")
        tc_games, tc_props = snapshot_threads_cappers(today)
        debug_info["steps"].append(f"threads_cappers: {len(tc_games)} games / {len(tc_props)} props")
        _bb_g, bb_props = snapshot_bobbysbets(today)
        debug_info["steps"].append(f"bobbysbets: {len(bb_props)} props")
        rm_games, rm_props = snapshot_rithmm(today)
        debug_info["steps"].append(f"rithmm: {len(rm_games)} games / {len(rm_props)} props")
        props_records = props_records + rm_props + ps_props + gs_props + bx_props + an_props + psc_props + po_props + tc_props + bb_props + ce_props
        game_records = dimers_records + covers_records + bp_records + sl_records + pw_records + ps_records + vs_records + ce_records + gs_games + sc_games + so_games + es_games + an_games + po_games + tc_games + rm_games
    except Exception as e:
        import traceback
        debug_info["error"] = f"{e}\n{traceback.format_exc()}"
        log(f"FATAL during snapshot collection: {e}")
        try:
            gist_write(token, "betcouncil_third_party_snapshot_debug.json", debug_info)
        except Exception:
            pass
        return 1

    by_source_props = {}
    for r in props_records:
        by_source_props[r["source"]] = by_source_props.get(r["source"], 0) + 1
    by_source_games = {}
    for r in game_records:
        by_source_games[r["source"]] = by_source_games.get(r["source"], 0) + 1
    log(f"Props by source: {by_source_props}")
    log(f"Games by source: {by_source_games}")
    debug_info["by_source_props"] = by_source_props
    debug_info["by_source_games"] = by_source_games

    history = gist_read(SNAPSHOT_FILE) or {}
    history[today] = {"props": props_records, "games": game_records}
    cutoff = (date.today() - timedelta(days=14)).isoformat()
    history = {k: v for k, v in history.items() if k >= cutoff}

    ok = gist_write(token, SNAPSHOT_FILE, history)
    log("Snapshot pushed" if ok else "Snapshot push FAILED")
    gist_write(token, "betcouncil_third_party_snapshot_debug.json", debug_info)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
