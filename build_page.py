#!/usr/bin/env python3
"""
build_page.py - builds the daily "NHL Anytime Goal Odds" web page.

Run by GitHub Actions every day (see .github/workflows/daily.yml). It pulls
today's games, rosters, stats and game logs from the NHL API, expected-goals
data from MoneyPuck.com and starting goalies from Daily Faceoff, ranks every
skater by his probability of scoring at least one goal, and writes:
  docs/index.html          today's page
  docs/days/<date>.html    an archive copy for that day
  docs/days/<date>.json    the raw numbers

You can also run it yourself:  python build_page.py [--date YYYY-MM-DD]
Needs Python 3.9+ only.
"""

import argparse
import csv
import datetime as dt
import gzip
import io
import json
import math
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

# ----------------------------------------------------------------------------
# Tunable constants
# ----------------------------------------------------------------------------
PRIOR_SEASON_WEIGHT = 0.5      # how much last season counts vs this season
XG_SHRINK_HOURS = 5.0          # prior strength for xG/60 (hours of ice time)
GOAL_SHRINK_HOURS = 15.0       # goals are noisier -> shrink harder
XG_WEIGHT = 0.65               # final rate = 65% xG-based + 35% goals-based
RECENT_GAMES = 10              # games used for recent TOI / form
RECENT_TOI_WEIGHT = 0.7        # projected TOI = 70% recent + 30% season
TEAM_SHRINK_GAMES = 15         # regress opponent defence toward average
GOALIE_SHRINK_XG = 20.0        # regress goalie toward average (in xG faced)
HOME_FACTOR, AWAY_FACTOR = 1.025, 0.975
AVAILABILITY = {0: 1.0, 1: 0.75, 2: 0.5}   # missed last N team games -> weight
EXCLUDE_IF_MISSED = 3                       # missed >= N straight -> treat as out
FALLBACK_RATE60 = {"F": 0.80, "D": 0.22}    # used only if MoneyPuck is unavailable
LEAGUE_SH_PCT = 0.095                       # fallback shots -> goals conversion
B2B_OWN, B2B_OPP = 0.97, 1.03               # team on 2nd night of back-to-back / opponent is
PP_SHARE_SHRINK_XG = 3.0                    # regress a player's power-play share of his xG
GTD_WEIGHT = 0.8                            # Daily Faceoff game-time decision
NOT_IN_LINEUP_WEIGHT = 0.4                  # missing from Daily Faceoff's projected lineup

NHL = "https://api-web.nhle.com/v1"
MP = "https://moneypuck.com/moneypuck/playerData/seasonSummary/{season}/regular/{kind}.csv"
DFO_URLS = ["https://www.dailyfaceoff.com/starting-goalies/{date}",
            "https://www.dailyfaceoff.com/starting-goalies/"]
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
MP_TEAM_FIX = {"L.A": "LAK", "N.J": "NJD", "S.J": "SJS", "T.B": "TBL"}

CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".nhl_cache")
REFRESH = False
VERBOSE = True
JOB = {"state": "idle", "msg": "", "result": None, "error": None, "params": None}


def log(msg):
    msg = str(msg).strip()
    JOB["msg"] = msg
    if VERBOSE:
        print(msg, file=sys.stderr, flush=True)


# ----------------------------------------------------------------------------
# HTTP with a simple per-day disk cache
# ----------------------------------------------------------------------------
def _cache_path(url):
    day = dt.date.today().isoformat()
    safe = re.sub(r"[^A-Za-z0-9]+", "_", url)[-150:]
    return os.path.join(CACHE_DIR, day, safe)


def http_get(url, use_cache=True, retries=3):
    path = _cache_path(url)
    if use_cache and not REFRESH and os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read()
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA, "Accept-Encoding": "gzip", "Accept": "*/*"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
            text = raw.decode("utf-8", "replace")
            if use_cache:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(text)
            return text
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code in (403, 404):
                break
        except Exception as e:  # network hiccup, timeout, etc.
            last_err = e
        time.sleep(1.5 * (attempt + 1))
    log(f"  ! could not fetch {url} ({last_err})")
    return None


def get_json(url, use_cache=True):
    text = http_get(url, use_cache)
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def num(x, default=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def name_of(obj):
    """NHL API names look like {'default': 'Auston'}."""
    if isinstance(obj, dict):
        return obj.get("default") or next(iter(obj.values()), "")
    return obj or ""


def toi_to_min(s):
    try:
        m, sec = str(s).split(":")
        return int(m) + int(sec) / 60.0
    except ValueError:
        return 0.0


def season_start_year(date):
    return date.year if date.month >= 9 else date.year - 1


# ----------------------------------------------------------------------------
# NHL API
# ----------------------------------------------------------------------------
def get_games(date_str):
    js = get_json(f"{NHL}/schedule/{date_str}", use_cache=False)
    games = []
    for day in (js or {}).get("gameWeek", []):
        if day.get("date") != date_str:
            continue
        for g in day.get("games", []):
            if g.get("gameType") not in (2, 3):     # regular season / playoffs
                continue
            a, h = g["awayTeam"], g["homeTeam"]
            games.append({
                "id": g.get("id"), "away": a["abbrev"], "home": h["abbrev"],
                "state": g.get("gameState", ""), "start": g.get("startTimeUTC", ""),
                "names": {a["abbrev"]: name_of(a.get("commonName")),
                          h["abbrev"]: name_of(h.get("commonName"))},
                "places": {a["abbrev"]: name_of(a.get("placeName")),
                           h["abbrev"]: name_of(h.get("placeName"))},
            })
    return games


def get_team(abbr):
    roster = get_json(f"{NHL}/roster/{abbr}/current") or {}
    stats = get_json(f"{NHL}/club-stats/{abbr}/now") or {}
    skaters = {}
    for grp, pos in (("forwards", "F"), ("defensemen", "D")):
        for p in roster.get(grp, []):
            skaters[p["id"]] = {
                "id": p["id"], "team": abbr, "pos": pos,
                "pos_code": p.get("positionCode", pos),
                "name": f'{name_of(p.get("firstName"))} {name_of(p.get("lastName"))}'.strip(),
            }
    goalie_ids = {p["id"] for p in roster.get("goalies", [])}
    goalie_names = {p["id"]: f'{name_of(p.get("firstName"))} {name_of(p.get("lastName"))}'.strip()
                    for p in roster.get("goalies", [])}
    for s in stats.get("skaters", []):
        pid = s.get("playerId")
        if pid in skaters:
            skaters[pid].update({
                "gp": int(num(s.get("gamesPlayed"))),
                "goals": int(num(s.get("goals"))),
                "shots": int(num(s.get("shots"))),
                "toi_season": num(s.get("avgTimeOnIcePerGame")) / 60.0,
                "ppg": int(num(s.get("powerPlayGoals"))),
            })
    goalies = []
    for g in stats.get("goalies", []):
        if g.get("playerId") in goalie_ids:
            goalies.append({
                "id": g["playerId"], "name": goalie_names.get(g["playerId"], ""),
                "gp": int(num(g.get("gamesPlayed"))),
                "gs": int(num(g.get("gamesStarted"), num(g.get("gamesPlayed")))),
                "sv": num(g.get("savePercentage")), "sa": num(g.get("shotsAgainst")),
            })
    for gid in goalie_ids - {g["id"] for g in goalies}:
        goalies.append({"id": gid, "name": goalie_names[gid], "gp": 0, "gs": 0, "sv": 0, "sa": 0})
    return skaters, goalies


def get_game_log(pid):
    js = get_json(f"{NHL}/player/{pid}/game-log/now")
    return (js or {}).get("gameLog", [])


def get_standings_ga():
    js = get_json(f"{NHL}/standings/now") or {}
    out = {}
    for t in js.get("standings", []):
        gp = num(t.get("gamesPlayed"))
        if gp:
            out[name_of(t.get("teamAbbrev"))] = (num(t.get("goalAgainst")), gp)
    return out


# ----------------------------------------------------------------------------
# MoneyPuck
# ----------------------------------------------------------------------------
_MP_ROWS = {}


def load_mp(kind, season, situation="all"):
    key = (kind, season)
    if key not in _MP_ROWS:
        text = http_get(MP.format(season=season, kind=kind))
        if not text or "situation" not in text[:2000]:
            _MP_ROWS[key] = []
        else:
            _MP_ROWS[key] = list(csv.DictReader(io.StringIO(text)))
    return [r for r in _MP_ROWS[key] if r.get("situation") == situation]


def pick(row, *keys):
    for k in keys:
        if k in row and row[k] not in ("", None):
            return num(row[k])
    return 0.0


def mp_skaters(rows):
    out = {}
    for r in rows:
        try:
            pid = int(r["playerId"])
        except (KeyError, ValueError):
            continue
        out[pid] = {"ice": pick(r, "icetime", "iceTime") / 3600.0,       # hours
                    "xg": pick(r, "I_F_xGoals"), "g": pick(r, "I_F_goals"),
                    "pos": r.get("position", "")}
    return out


def mp_goalies(rows):
    out = {}
    for r in rows:
        try:
            pid = int(r["playerId"])
        except (KeyError, ValueError):
            continue
        out[pid] = {"xga": pick(r, "xGoals"), "ga": pick(r, "goals")}
    return out


def mp_teams(rows):
    out = {}
    for r in rows:
        team = MP_TEAM_FIX.get(r.get("team", ""), r.get("team", ""))
        out[team] = {"xga": pick(r, "xGoalsAgainst"),
                     "ice": pick(r, "iceTime", "icetime") / 3600.0,
                     "gp": pick(r, "games_played")}
    return out


# ----------------------------------------------------------------------------
# NHL stats service (api.nhle.com/stats): power-play time, team PP% / PK%
# ----------------------------------------------------------------------------
NHL_STATS = "https://api.nhle.com/stats/rest/en"


def get_pp_toi(season):
    sid = f"{season}{season + 1}"
    out, start = {}, 0
    while start < 3000:   # the service returns 100 rows per page
        js = get_json(f"{NHL_STATS}/skater/timeonice?start={start}&limit=100"
                      f"&sort=playerId&cayenneExp=seasonId={sid}%20and%20gameTypeId=2") or {}
        rows = js.get("data", [])
        for r in rows:
            if r.get("playerId"):
                out[r["playerId"]] = num(r.get("ppTimeOnIcePerGame")) / 60.0
        start += 100
        if len(rows) < 100 or start >= num(js.get("total"), 0):
            break
    return out


def get_team_special_teams(season):
    sid = f"{season}{season + 1}"
    js = get_json(f"{NHL_STATS}/team/summary?limit=-1&cayenneExp=seasonId={sid}%20and%20gameTypeId=2") or {}
    return {norm(r.get("teamFullName")): {"pp": num(r.get("powerPlayPct")), "pk": num(r.get("penaltyKillPct")),
                                         "gp": num(r.get("gamesPlayed"))}
            for r in js.get("data", [])}


# ----------------------------------------------------------------------------
# ESPN injury report
# ----------------------------------------------------------------------------
def get_espn_injuries():
    js = get_json("https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/injuries", use_cache=False) or {}
    out = {}
    for team in js.get("injuries", []):
        idx = out.setdefault(norm(team.get("displayName")), NameIndex())
        for inj in team.get("injuries", []):
            a = inj.get("athlete") or {}
            status = inj.get("status") or (inj.get("type") or {}).get("description", "")
            detail = (inj.get("details") or {}).get("type", "") or inj.get("shortComment", "")
            if a.get("displayName"):
                idx.add(a["displayName"], {"status": status, "detail": detail})
    return out


def espn_status_weight(status):
    s = (status or "").lower()
    if any(k in s for k in ("out", "injured reserve", "suspen", "ir")):
        return 0.0
    if "day" in s:            # Day-To-Day
        return 0.6
    return 1.0


# ----------------------------------------------------------------------------
# Daily Faceoff line combinations
# ----------------------------------------------------------------------------
def _next_data(html):
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html or "", re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except ValueError:
        return None


def team_slug(place, common):
    s = unicodedata.normalize("NFKD", f"{place} {common}").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")


def get_dfo_lines(slug):
    d = _next_data(http_get(f"https://www.dailyfaceoff.com/teams/{slug}/line-combinations", use_cache=False))
    if not d:
        return None
    pp = (d.get("props") or {}).get("pageProps") or {}
    comb = pp.get("combinations") or {}
    players = NameIndex()
    for p in comb.get("players") or []:
        if not norm(p.get("name")):
            continue
        g = (p.get("groupIdentifier") or "").lower()
        e = players.get(norm(p["name"]))
        if e is None:
            e = {"line": None, "pp": None, "injury": None, "gtd": False}
            players.add(p["name"], e)
        if re.fullmatch(r"[fd]\d", g):
            e["line"] = g.upper()
        elif re.fullmatch(r"pp\d", g):
            e["pp"] = g.upper()
        if p.get("injuryStatus"):
            e["injury"] = str(p["injuryStatus"])
        if p.get("gameTimeDecision"):
            e["gtd"] = True
    return {"players": players, "updated": comb.get("updatedAt"),
            "lineup_known": sum(1 for e in players.values() if e and e["line"]) >= 15}


# ----------------------------------------------------------------------------
# Sportsbook prices (optional): The Odds API, needs a free key in ODDS_API_KEY
# ----------------------------------------------------------------------------
ODDS = "https://api.the-odds-api.com/v4/sports/icehockey_nhl"


def _odds_get(url):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8")), r.headers.get("x-requests-remaining")
    except Exception as e:
        log(f"  ! odds request failed ({e})")
        return None, None


def get_market_odds(date_str, key):
    """{(norm player): {"best": int, "book": str, "implied": float, "n": int}}, remaining credits"""
    events, remaining = _odds_get(f"{ODDS}/events?apiKey={key}")
    out = {}
    for ev in events or []:
        try:
            start = dt.datetime.fromisoformat(ev["commence_time"].replace("Z", "+00:00")).astimezone(ET).date()
        except (KeyError, ValueError):
            continue
        if start.isoformat() != date_str:
            continue
        js, rem = _odds_get(f"{ODDS}/events/{ev['id']}/odds?apiKey={key}&regions=us"
                            "&markets=player_goal_scorer_anytime&oddsFormat=american")
        remaining = rem or remaining
        prices = {}
        for bk in (js or {}).get("bookmakers", []):
            for mk in bk.get("markets", []):
                for oc in mk.get("outcomes", []):
                    if (oc.get("name") or "").lower() == "no":
                        continue
                    player = oc.get("description") or oc.get("name")
                    price = oc.get("price")
                    if player and isinstance(price, (int, float)):
                        prices.setdefault(norm(player), []).append((int(price), bk.get("title", "")))
        for k, lst in prices.items():
            imp = sorted((100 / (p + 100)) if p > 0 else (-p / (-p + 100)) for p, _ in lst)
            best = max(lst, key=lambda x: x[0])
            out[k] = {"best": best[0], "book": best[1], "implied": imp[len(imp) // 2], "n": len(lst)}
    return out, remaining


# ----------------------------------------------------------------------------
# Daily Faceoff starting goalies (best effort; page format can change)
# ----------------------------------------------------------------------------
def get_starting_goalies(date_str):
    """Return list of dicts: {home, away, home_goalie, away_goalie, home_status, away_status}"""
    for url in DFO_URLS:
        html = http_get(url.format(date=date_str), use_cache=False)
        if not html:
            continue
        m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
        if not m:
            continue
        try:
            data = json.loads(m.group(1))
        except ValueError:
            continue
        found = []

        def walk(o):
            if isinstance(o, dict):
                keys = {k.lower(): k for k in o}
                hg = next((keys[k] for k in keys if "home" in k and "goalie" in k and "name" in k), None)
                ag = next((keys[k] for k in keys if "away" in k and "goalie" in k and "name" in k), None)
                if hg and ag:
                    def team_field(side):
                        for k in keys:
                            if side in k and "team" in k and ("name" in k or "slug" in k) \
                                    and isinstance(o[keys[k]], str):
                                return o[keys[k]]
                        return ""

                    def status(side):
                        for k in keys:
                            if side in k and ("strength" in k or "status" in k) \
                                    and isinstance(o[keys[k]], str):
                                return o[keys[k]]
                        return ""
                    found.append({"home": team_field("home"), "away": team_field("away"),
                                  "home_goalie": o[hg] or "", "away_goalie": o[ag] or "",
                                  "home_status": status("home"), "away_status": status("away")})
                for v in o.values():
                    walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)
        walk(data)
        if found:
            return found
    return []


def alt_key(name):
    """First initial + last name, e.g. 'Alexander Kerfoot' -> 'akerfoot' (matches 'Alex Kerfoot')."""
    parts = (name or "").split()
    return (norm(parts[0])[:1] + norm(" ".join(parts[1:]))) if len(parts) > 1 else norm(name)


class NameIndex(dict):
    """Lookup by full name, falling back to first initial + last name when that is unique."""
    def __init__(self):
        super().__init__()
        self.alt = {}

    def add(self, name, value):
        self[norm(name)] = value
        k = alt_key(name)
        self.alt[k] = None if (k in self.alt and self.alt[k] is not value) else value

    def find(self, name):
        return self.get(norm(name)) or self.alt.get(alt_key(name))


def norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z]", "", s.lower())


# ----------------------------------------------------------------------------
# Model
# ----------------------------------------------------------------------------
def shrink(events, hours, prior_rate, prior_hours):
    return (events + prior_rate * prior_hours) / (hours + prior_hours)


def poisson_p(lam):
    return 1.0 - math.exp(-max(lam, 0.0))


def american(p):
    if p <= 0:
        return "-"
    if p >= 0.5:
        return f"{-100 * p / (1 - p):.0f}" if p < 1 else "-"
    return f"+{100 * (1 - p) / p:.0f}"


def compute(date_str, fast=False, no_dfo=False, include_out=False):
    date = dt.date.fromisoformat(date_str)
    season = season_start_year(date)
    sources = ["NHL API"]

    log(f"Loading schedule for {date_str}")
    games = get_games(date_str)
    if not games:
        return {"date": date_str, "games": [], "results": [], "sources": sources,
                "notes": [f"No NHL games found for {date_str}."]}
    notes = []

    log("Downloading MoneyPuck expected-goals data")
    mp_cur = mp_skaters(load_mp("skaters", season))
    mp_prev = mp_skaters(load_mp("skaters", season - 1))
    gl_cur = mp_goalies(load_mp("goalies", season))
    gl_prev = mp_goalies(load_mp("goalies", season - 1))
    tm_cur = mp_teams(load_mp("teams", season))
    tm_ev = mp_teams(load_mp("teams", season, "5on5"))
    tm_pk = mp_teams(load_mp("teams", season, "4on5"))
    pp_cur = mp_skaters(load_mp("skaters", season, "5on4"))
    pp_prev = mp_skaters(load_mp("skaters", season - 1, "5on4"))
    have_mp = bool(mp_cur or mp_prev)
    src_list = []   # [{name, ok, detail}] shown on the page

    def status(name, ok, detail):
        src_list.append({"name": name, "ok": bool(ok), "detail": detail})

    status("NHL API", True, f"schedule, rosters, season stats ({len(games)} games)")
    if have_mp:
        status("MoneyPuck.com", True, "expected goals (all situations and power play), team defence, goalie quality")
    else:
        status("MoneyPuck.com", False, "unavailable - using NHL shots/goals only")
        notes.append("MoneyPuck data unavailable - using NHL shots/goals only (less accurate).")

    priors = {}
    for pos in ("F", "D"):
        xg = g = h = 0.0
        for src in (mp_cur, mp_prev):
            for r in src.values():
                if (r["pos"] == "D") == (pos == "D") and r["ice"] > 0:
                    xg += r["xg"]; g += r["g"]; h += r["ice"]
        priors[pos] = (xg / h, g / h) if h > 50 else (FALLBACK_RATE60[pos], FALLBACK_RATE60[pos])

    def rate(tbl):
        return sum(t["xga"] for t in tbl.values()) / max(sum(t["ice"] for t in tbl.values()), 1e-9)
    lg_ev60 = rate(tm_ev) if tm_ev else 0
    lg_pk60 = rate(tm_pk) if tm_pk else 0
    lg_pk_min = (sum(t["ice"] * 60 for t in tm_pk.values()) / max(sum(t["gp"] for t in tm_pk.values()), 1)
                 if tm_pk else 0)
    pp_prior = {}
    for pos in ("F", "D"):
        a = sum(r["xg"] for r in mp_cur.values() if (r["pos"] == "D") == (pos == "D"))
        b = sum(r["xg"] for pid, r in pp_cur.items() if (mp_cur.get(pid, {}).get("pos") == "D") == (pos == "D"))
        pp_prior[pos] = b / a if a > 20 else (0.2 if pos == "F" else 0.25)

    lg_xga60 = 1.0
    if tm_cur:
        lg_xga60 = sum(t["xga"] for t in tm_cur.values()) / max(sum(t["ice"] for t in tm_cur.values()), 1e-9)
    standings = {} if tm_cur else get_standings_ga()
    lg_ga_pg = (sum(v[0] for v in standings.values()) / max(sum(v[1] for v in standings.values()), 1)
                if standings else 0)

    teams = sorted({g["away"] for g in games} | {g["home"] for g in games})
    log(f"Loading rosters & season stats for {len(teams)} teams")
    with ThreadPoolExecutor(8) as ex:
        team_data = dict(zip(teams, ex.map(get_team, teams)))

    all_skaters = [p for sk, _ in team_data.values() for p in sk.values()]
    logs = {}
    if not fast:
        ids = [p["id"] for p in all_skaters]
        done = [0]

        def one(pid):
            out = get_game_log(pid)
            done[0] += 1
            if done[0] % 20 == 0 or done[0] == len(ids):
                log(f"Loading recent game logs: {done[0]} / {len(ids)} skaters")
            return out
        log(f"Loading recent game logs: 0 / {len(ids)} skaters")
        with ThreadPoolExecutor(8) as ex:
            logs = dict(zip(ids, ex.map(one, ids)))
    team_dates = {}
    for p in all_skaters:
        for gm in logs.get(p["id"], []):
            if gm.get("gameDate", "") < date_str:
                team_dates.setdefault(p["team"], set()).add(gm["gameDate"])

    # --- Extra sources -------------------------------------------------------
    log("Loading NHL power-play ice time and special-teams rates")
    pp_toi = get_pp_toi(season)
    special = get_team_special_teams(season)
    status("NHL stats service", bool(pp_toi or special),
           f"power-play ice time for {len(pp_toi)} skaters, team PP%/PK%" if pp_toi else "unavailable")

    log("Loading ESPN injury report")
    injuries = get_espn_injuries()
    n_inj = sum(len(v) for v in injuries.values())
    status("ESPN injury report", bool(injuries), f"{n_inj} players listed" if injuries else "unavailable")

    lines = {}
    if not no_dfo:
        log("Loading Daily Faceoff line combinations")
        tg = {g[k]: (g["places"][g[k]], g["names"][g[k]]) for g in games for k in ("away", "home")}
        with ThreadPoolExecutor(6) as ex:
            got = dict(zip(teams, ex.map(lambda t: get_dfo_lines(team_slug(*tg[t])), teams)))
        lines = {t: v for t, v in got.items() if v and v["players"]}
        status("Daily Faceoff line combinations", bool(lines),
               f"{len(lines)} of {len(teams)} teams" if lines else "unavailable")

    yesterday = (date - dt.timedelta(days=1)).isoformat()
    played_yday = {t for g in get_games(yesterday) for t in (g["away"], g["home"])}
    b2b = {t for t in teams if t in played_yday}
    status("Back-to-backs (NHL schedule)", True,
           ", ".join(sorted(b2b)) + " played yesterday" if b2b else "no team on a back-to-back")

    odds, odds_note = {}, ""
    key = os.environ.get("ODDS_API_KEY", "").strip()
    if key:
        hour = dt.datetime.now(ET).hour
        if hour >= 13 or os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch" or os.environ.get("ODDS_ALWAYS"):
            log("Loading sportsbook anytime-goal prices")
            odds, remaining = get_market_odds(date_str, key)
            odds_note = f"{len(odds)} players priced" + (f"; {remaining} API credits left this month" if remaining else "")
            status("Sportsbook prices (The Odds API)", bool(odds), odds_note if odds else "no anytime-goal prices returned")
        else:
            status("Sportsbook prices (The Odds API)", False, "fetched on the afternoon update only, to save credits")
    else:
        status("Sportsbook prices (The Odds API)", False, "not set up (add a free ODDS_API_KEY to turn on)")

    dfo = []
    if not no_dfo:
        log("Checking Daily Faceoff starting goalies")
        dfo = get_starting_goalies(date_str)
        status("Daily Faceoff starting goalies", bool(dfo), f"{len(dfo)} games" if dfo else "unavailable")
        if not dfo:
            notes.append("Daily Faceoff starting goalies unavailable - assuming each team's #1 goalie.")

    def starter(team, game):
        _, goalies = team_data[team]
        if not goalies:
            return None, "unknown"
        keys = {norm(game["names"][team]), norm(game["places"][team]), norm(team)}
        for d in dfo:
            for side in ("home", "away"):
                tname = norm(d[side])
                if tname and any(k and (k in tname or tname in k) for k in keys):
                    gname = norm(d[f"{side}_goalie"])
                    full = [gl for gl in goalies if gname and norm(gl["name"]) == gname]
                    last = [gl for gl in goalies if gname and norm(gl["name"].split(" ")[-1])
                            and norm(gl["name"].split(" ")[-1]) in gname]
                    match = full or last
                    if match:
                        return match[0], (d[f"{side}_status"] or "listed")
        best = max(goalies, key=lambda x: (x["gs"], x["gp"]))
        return best, "projected (most starts)"

    def goalie_factor(gl):
        if not gl:
            return 1.0
        c, p = gl_cur.get(gl["id"]), gl_prev.get(gl["id"])
        if c or p:
            ga = (c["ga"] if c else 0) + PRIOR_SEASON_WEIGHT * (p["ga"] if p else 0)
            xga = (c["xga"] if c else 0) + PRIOR_SEASON_WEIGHT * (p["xga"] if p else 0)
            f = (ga + GOALIE_SHRINK_XG) / (xga + GOALIE_SHRINK_XG)
        elif gl["sa"] > 0 and not have_mp:
            ga = gl["sa"] * (1 - gl["sv"]); exp = gl["sa"] * 0.10
            f = (ga + GOALIE_SHRINK_XG) / (exp + GOALIE_SHRINK_XG)
        else:
            f = 1.08
        return min(max(f, 0.75), 1.35)

    def split_factors(opp):
        """(even-strength factor, power-play factor) for shooting against `opp`"""
        if tm_ev.get(opp) and tm_pk.get(opp) and lg_ev60 and lg_pk60 and lg_pk_min:
            ev, pk = tm_ev[opp], tm_pk[opp]
            w = ev["gp"] / (ev["gp"] + TEAM_SHRINK_GAMES)
            evf = 1 + w * ((ev["xga"] / max(ev["ice"], 1e-9)) / lg_ev60 - 1)
            quality = (pk["xga"] / max(pk["ice"], 1e-9)) / lg_pk60          # how leaky their PK is
            volume = (pk["ice"] * 60 / max(pk["gp"], 1)) / lg_pk_min          # how often they're shorthanded
            ppf = 1 + w * (quality * volume - 1)
            return evf, min(max(ppf, 0.5), 1.8)
        f = team_factor(opp)
        return f, f

    def team_factor(opp):
        if tm_cur and opp in tm_cur and tm_cur[opp]["ice"] > 0:
            t = tm_cur[opp]
            ratio = (t["xga"] / t["ice"]) / lg_xga60
            w = t["gp"] / (t["gp"] + TEAM_SHRINK_GAMES)
            return 1 + w * (ratio - 1)
        if opp in standings and lg_ga_pg:
            ga, gp = standings[opp]
            return 1 + gp / (gp + TEAM_SHRINK_GAMES) * ((ga / gp) / lg_ga_pg - 1)
        return 1.0

    log("Scoring every skater")
    results = []
    for game in games:
        for team, opp, home in ((game["away"], game["home"], False), (game["home"], game["away"], True)):
            opp_goalie, g_status = starter(opp, game)
            gf = goalie_factor(opp_goalie)
            if not tm_cur and standings:
                gf = 1.0
            evf, ppf = split_factors(opp)
            tl = lines.get(team)
            sched_f = (B2B_OWN if team in b2b else 1.0) * (B2B_OPP if opp in b2b else 1.0)
            opp_st = special.get(norm(f'{game["places"][opp]} {game["names"][opp]}'), {})
            for p in team_data[team][0].values():
                pos = p["pos"]
                c, pr = mp_cur.get(p["id"]), mp_prev.get(p["id"])
                if c or pr:
                    hours = (c["ice"] if c else 0) + PRIOR_SEASON_WEIGHT * (pr["ice"] if pr else 0)
                    xg = (c["xg"] if c else 0) + PRIOR_SEASON_WEIGHT * (pr["xg"] if pr else 0)
                    g = (c["g"] if c else 0) + PRIOR_SEASON_WEIGHT * (pr["g"] if pr else 0)
                    xg60 = shrink(xg, hours, priors[pos][0], XG_SHRINK_HOURS)
                    g60 = shrink(g, hours, priors[pos][1], GOAL_SHRINK_HOURS)
                else:
                    hours = p.get("gp", 0) * p.get("toi_season", 0) / 60.0
                    xg60 = shrink(p.get("shots", 0) * LEAGUE_SH_PCT, hours, priors[pos][0], XG_SHRINK_HOURS)
                    g60 = shrink(p.get("goals", 0), hours, priors[pos][1], GOAL_SHRINK_HOURS)
                rate60 = XG_WEIGHT * xg60 + (1 - XG_WEIGHT) * g60

                plog = [x for x in logs.get(p["id"], []) if x.get("gameDate", "") < date_str]
                plog.sort(key=lambda x: x.get("gameDate", ""), reverse=True)
                recent = plog[:RECENT_GAMES]
                season_toi = p.get("toi_season", 0)
                if len(recent) >= 3:
                    rec_toi = sum(toi_to_min(x.get("toi")) for x in recent) / len(recent)
                    toi = RECENT_TOI_WEIGHT * rec_toi + (1 - RECENT_TOI_WEIGHT) * (season_toi or rec_toi)
                elif season_toi:
                    toi = season_toi
                elif recent:
                    toi = sum(toi_to_min(x.get("toi")) for x in recent) / len(recent)
                else:
                    toi = 0
                if toi <= 0:
                    continue

                missed = 0
                if logs:
                    last_played = plog[0]["gameDate"] if plog else ""
                    missed = sum(1 for d in team_dates.get(team, ()) if d > last_played)
                if missed >= EXCLUDE_IF_MISSED and not include_out:
                    continue
                avail = AVAILABILITY.get(missed, 0.35)

                flags = [] if missed == 0 else [f"missed last {missed}"]

                # ESPN injury report
                inj_idx = injuries.get(norm(f'{game["places"][team]} {game["names"][team]}'))
                inj = inj_idx.find(p["name"]) if inj_idx else None
                if inj:
                    w = espn_status_weight(inj["status"])
                    if w == 0 and not include_out:
                        continue
                    avail = min(avail, w if w > 0 else 0.05)
                    flags.append(f'{inj["status"]}' + (f' ({inj["detail"]})' if inj["detail"] else ""))
                # Daily Faceoff lineup
                dl = tl["players"].find(p["name"]) if tl else None
                line = dl["line"] if dl else None
                pp_unit = dl["pp"] if dl else None
                if dl and dl["injury"]:
                    flags.append(f"DFO: {dl['injury']}")
                    if dl["injury"].lower() in ("ir", "ltir", "out", "injured reserve") and not include_out:
                        continue
                    avail = min(avail, 0.6)
                if dl and dl["gtd"]:
                    flags.append("game-time decision")
                    avail = min(avail, GTD_WEIGHT)
                if tl and tl["lineup_known"] and not line:
                    flags.append("not in projected lineup")
                    avail = min(avail, NOT_IN_LINEUP_WEIGHT)
                if dl and line and inj and espn_status_weight(inj["status"]) > 0:
                    avail = max(avail, 0.85)    # listed day-to-day but in tonight's projected lines
                pstatus = "; ".join(flags) if flags else "active"

                # Power-play share of this player's chances
                ppc, ppp = pp_cur.get(p["id"]), pp_prev.get(p["id"])
                if c or pr:
                    pp_xg = (ppc["xg"] if ppc else 0) + PRIOR_SEASON_WEIGHT * (ppp["xg"] if ppp else 0)
                    share = (pp_xg + PP_SHARE_SHRINK_XG * pp_prior[pos]) / (xg + PP_SHARE_SHRINK_XG)
                else:
                    share = min(0.5, 2.2 * pp_toi.get(p["id"], 0) / max(toi, 1))
                if pp_unit == "PP1":
                    share = max(share, pp_prior[pos])
                elif not pp_unit and tl and tl["lineup_known"] and pp_toi.get(p["id"], 0) < 0.5:
                    share = min(share, 0.05)
                share = min(max(share, 0.0), 0.7)
                tf = (1 - share) * evf + share * ppf

                lam = rate60 * toi / 60.0 * tf * gf * sched_f * (HOME_FACTOR if home else AWAY_FACTOR)
                prob = avail * poisson_p(lam)
                mk = odds.get(norm(p["name"])) or next((v for k2, v in odds.items()
                                                        if k2.endswith(norm(p["name"].split()[-1]))
                                                        and k2[:1] == norm(p["name"])[:1]), None)
                results.append({
                    "id": p["id"], "player": p["name"], "team": team, "opp": opp, "home": home,
                    "pos": p.get("pos_code", pos), "group": pos, "prob": round(prob, 4),
                    "fair_odds": american(prob), "exp_goals": round(lam, 3),
                    "proj_toi": round(toi, 1), "rate60": round(rate60, 3), "xg60": round(xg60, 3),
                    "gp": p.get("gp", 0), "goals": p.get("goals", 0), "ppg": p.get("ppg", 0),
                    "l10_goals": sum(int(num(x.get("goals"))) for x in recent) if recent else None,
                    "l10_shots": sum(int(num(x.get("shots"))) for x in recent) if recent else None,
                    "opp_goalie": opp_goalie["name"] if opp_goalie else "?",
                    "goalie_status": g_status, "goalie_factor": round(gf, 3),
                    "opp_def_factor": round(tf, 3), "status": pstatus,
                    "line": line, "pp_unit": pp_unit, "pp_toi": round(pp_toi.get(p["id"], 0), 1) if p["id"] in pp_toi else None,
                    "pp_share": round(share, 3), "b2b": team in b2b, "opp_b2b": opp in b2b,
                    "opp_pk": round(opp_st["pk"] * 100, 1) if opp_st.get("pk") else None,
                    "book_odds": mk["best"] if mk else None, "book": mk["book"] if mk else None,
                    "mkt_prob": round(mk["implied"], 4) if mk else None,
                    "edge": round(prob - mk["implied"], 4) if mk else None,
                    "game": f'{game["away"]}@{game["home"]}',
                })

    results.sort(key=lambda r: r["prob"], reverse=True)
    for i, r in enumerate(results, 1):
        r["rank"] = i
    game_list = [{"key": f'{g["away"]}@{g["home"]}', "away": g["away"], "home": g["home"],
                  "start": g["start"], "state": g["state"],
                  "away_name": g["names"][g["away"]], "home_name": g["names"][g["home"]],
                  "b2b": [t for t in (g["away"], g["home"]) if t in b2b]}
                 for g in games]
    log("Done")
    sources = [x["name"] for x in src_list if x["ok"]]
    return {"date": date_str, "games": game_list, "results": results, "sources": sources, "source_status": src_list,
            "has_odds": bool(odds),
            "notes": notes, "generated": dt.datetime.now(ET).strftime("%b %d, %I:%M %p ET").replace(" 0", " ")}




# ----------------------------------------------------------------------------
# Page writer
# ----------------------------------------------------------------------------
HERE = os.path.dirname(os.path.abspath(__file__))
DOCS = os.path.join(HERE, "docs")


def write_page(data, archive_dates, out_path, rel):
    blob = json.dumps({"data": data, "archive": archive_dates, "rel": rel},
                      separators=(",", ":")).replace("<", "\\u003c")
    html = PAGE.replace("/*__DATA__*/null", blob)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write(html)


def main():
    ap = argparse.ArgumentParser(description="Build the daily NHL goal-odds page")
    ap.add_argument("--date", help="YYYY-MM-DD (default: today, US Eastern)")
    ap.add_argument("--fast", action="store_true", help="skip per-player game logs")
    args = ap.parse_args()
    date_str = args.date or dt.datetime.now(ET).date().isoformat()

    data = compute(date_str, fast=args.fast)
    days_dir = os.path.join(DOCS, "days")
    os.makedirs(days_dir, exist_ok=True)
    with open(os.path.join(days_dir, f"{date_str}.json"), "w", encoding="utf-8") as fh:
        json.dump(data, fh, separators=(",", ":"))

    archive = sorted({f[:-5] for f in os.listdir(days_dir)
                      if re.fullmatch(r"\d{4}-\d{2}-\d{2}\.json", f)}, reverse=True)[:90]
    with open(os.path.join(days_dir, "list.json"), "w", encoding="utf-8") as fh:
        json.dump(archive, fh)
    write_page(data, archive, os.path.join(days_dir, f"{date_str}.html"), "")
    # index.html always shows the most recent day that has been built
    latest = archive[0]
    if latest == date_str:
        write_page(data, archive, os.path.join(DOCS, "index.html"), "days/")
    else:
        with open(os.path.join(days_dir, f"{latest}.json"), encoding="utf-8") as fh:
            write_page(json.load(fh), archive, os.path.join(DOCS, "index.html"), "days/")
    with open(os.path.join(DOCS, ".nojekyll"), "w") as fh:
        fh.write("")
    print(f"Built page for {date_str}: {len(data['games'])} games, {len(data['results'])} skaters")


PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>NHL Anytime Goal Odds</title>
<style>
:root{--bg:#0d1117;--panel:#151b23;--panel2:#1c2430;--line:#2a3441;--text:#e6edf3;--muted:#8b98a8;
--accent:#4da3ff;--good:#3fb950;--warn:#d29922;--bar:#2f81f7}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:14px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
header{border-bottom:1px solid var(--line);padding:16px 22px;display:flex;flex-wrap:wrap;gap:12px 18px;align-items:center}
h1{font-size:19px;margin:0}
h1 span{color:var(--accent)}
.sub{color:var(--muted);font-size:13px}
.right{margin-left:auto;display:flex;gap:10px;align-items:center}
input,select,button{font:inherit;color:var(--text);background:var(--panel2);border:1px solid var(--line);border-radius:7px;padding:6px 9px}
button{cursor:pointer}
main{padding:18px 22px 40px;max-width:1500px;margin:0 auto}
.notes{color:var(--warn);font-size:13px;margin:0 0 12px}
h2{font-size:13px;text-transform:uppercase;letter-spacing:.5px;color:var(--muted);margin:4px 0 10px}
.games{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:10px;margin-bottom:22px}
.game{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:10px 12px;cursor:pointer}
.game:hover,.game.sel{border-color:var(--accent)}
.game .hd{display:flex;justify-content:space-between;font-weight:600;margin-bottom:6px}
.game .hd small{color:var(--muted);font-weight:400}
.game ol{margin:0;padding-left:18px;color:var(--muted);font-size:13px}
.game ol b{color:var(--text);font-weight:500}
.filters{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-bottom:10px}
.filters .count{margin-left:auto;color:var(--muted);font-size:13px}
.ctl{display:flex;align-items:center;gap:6px;color:var(--muted);font-size:13px}
.tablewrap{overflow-x:auto;border:1px solid var(--line);border-radius:10px}
table{border-collapse:collapse;width:100%;min-width:1000px}
th,td{padding:7px 10px;text-align:left;white-space:nowrap;border-bottom:1px solid var(--line)}
th{background:var(--panel);color:var(--muted);font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.4px;cursor:pointer;user-select:none}
th.sorted{color:var(--accent)}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
tbody tr:hover{background:var(--panel2)}
.pbar{display:flex;align-items:center;gap:8px;justify-content:flex-end}
.pbar i{display:block;height:7px;border-radius:4px;background:var(--bar)}
.pbar .track{width:80px;height:7px;background:var(--line);border-radius:4px;overflow:hidden}
.tag{font-size:11px;padding:1px 7px;border-radius:10px;border:1px solid var(--line);color:var(--muted)}
.tag.warn{color:var(--warn);border-color:#5a4512}
.tag.ok{color:var(--good);border-color:#1f4d2a}
.dim{color:var(--muted)}
.empty{padding:40px;text-align:center;color:var(--muted)}
footer{color:var(--muted);font-size:12px;margin-top:16px;line-height:1.6}
.game .b2b{font-size:11px;color:var(--warn);margin-top:6px}
details.src{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:10px 14px;margin-bottom:18px}
details.src summary{cursor:pointer;color:var(--muted);font-size:13px}
details.src ul{list-style:none;margin:10px 0 2px;padding:0;display:grid;gap:5px}
details.src li{font-size:13px}
details.src li b{font-weight:600}
.ok{color:var(--good)}.no{color:var(--warn)}
td.pos{color:var(--good)}td.neg{color:var(--muted)}
@media (max-width:640px){header,main{padding-left:12px;padding-right:12px}.right{margin-left:0}}
</style>
</head>
<body>
<header>
  <div>
    <h1>NHL <span>Anytime Goal</span> Odds</h1>
    <div class="sub" id="sub"></div>
  </div>
  <div class="right">
    <label class="ctl">Day <select id="day"></select></label>
    <button id="csv">Export CSV</button>
  </div>
</header>
<main>
  <div class="notes" id="notes"></div>
  <details class="src" id="srcbox"><summary id="srcsum">Data sources</summary><ul id="srclist"></ul></details>
  <h2>Games</h2>
  <div class="games" id="games"></div>
  <h2>All skaters</h2>
  <div class="filters">
    <select id="fGame"><option value="">All games</option></select>
    <select id="fTeam"><option value="">All teams</option></select>
    <select id="fPos"><option value="">All positions</option><option value="F">Forwards</option><option value="D">Defense</option></select>
    <label class="ctl">Min chance <input type="number" id="fMin" min="0" max="100" step="1" value="0" style="width:64px">%</label>
    <input type="search" id="fName" placeholder="Search player…">
    <span class="count" id="count"></span>
  </div>
  <div class="tablewrap">
    <table>
      <thead><tr id="thead"></tr></thead>
      <tbody id="tbody"></tbody>
    </table>
  </div>
  <footer>
    P(G) = model probability of scoring at least one goal. Fair = no-vig American odds implied by the model;
    compare with a sportsbook's anytime-goal price. xG = expected goals tonight. TOI = projected minutes.
    G = season goals, L10 = goals in last 10 games. Line / PP = Daily Faceoff's projected line and power-play unit;
    PP TOI = average power-play minutes per game. Book = best sportsbook price, Mkt = median implied chance across
    books (includes the bookmaker's margin), Edge = P(G) minus Mkt. Status flags come from ESPN's injury report,
    Daily Faceoff and recent games missed.
    Data: NHL API &amp; NHL stats, <a href="https://moneypuck.com" style="color:var(--accent)">MoneyPuck.com</a>,
    Daily Faceoff, ESPN, The Odds API (when set up).
    Updated automatically each morning and again late afternoon.
  </footer>
</main>
<script>
const BOOT = /*__DATA__*/null;
const DATA = BOOT.data;
const $ = id => document.getElementById(id);
const COLS = [
  ["rank","#","num"],["player","Player"],["team","Team"],["opp","Opp"],["pos","Pos"],["line","Line"],["pp_unit","PP"],
  ["prob","P(G)","num"],["fair_odds","Fair","num"]]
  .concat(DATA.has_odds ? [["book_odds","Book","num"],["mkt_prob","Mkt","num"],["edge","Edge","num"]] : [])
  .concat([["exp_goals","xG","num"],["proj_toi","TOI","num"],["pp_toi","PP TOI","num"],
  ["goals","G","num"],["l10_goals","L10","num"],["l10_shots","L10 SOG","num"],
  ["opp_goalie","Opp goalie"],["status","Status"]]);
let sortKey="prob", sortDir=-1;
function el(tag,text,cls){const e=document.createElement(tag); if(text!=null) e.textContent=text; if(cls) e.className=cls; return e;}
function fmtTime(iso){ if(!iso) return ""; return new Date(iso).toLocaleTimeString([], {hour:"numeric", minute:"2-digit"}); }
function fmtDate(d){ return new Date(d+"T12:00:00").toLocaleDateString([], {weekday:"short", month:"short", day:"numeric", year:"numeric"}); }

// header + day picker
$("sub").textContent = `${fmtDate(DATA.date)} · ${DATA.games.length} games · updated ${DATA.generated||""}`;
function fillDays(list){
  $("day").length=0;
  if(!list.includes(DATA.date)) list=[DATA.date].concat(list);
  for(const d of list){ const o=new Option(fmtDate(d), d); if(d===DATA.date) o.selected=true; $("day").add(o); }
}
fillDays(BOOT.archive);
// pages saved on earlier days pick up newer days from the shared list
fetch(BOOT.rel + "list.json", {cache:"no-store"}).then(r=>r.ok?r.json():null).then(l=>{ if(Array.isArray(l)) fillDays(l); }).catch(()=>{});
$("day").onchange = e => { location.href = BOOT.rel + e.target.value + ".html"; };
$("notes").textContent = (DATA.notes||[]).join("  ");
const SRC = DATA.source_status||[];
if(SRC.length){
  $("srcsum").textContent = `Data sources: ${SRC.filter(x=>x.ok).length} of ${SRC.length} loaded on this update`;
  for(const x of SRC){ const li=el("li"); li.appendChild(el("span",x.ok?"✓ ":"– ",x.ok?"ok":"no")); li.appendChild(el("b",x.name)); li.appendChild(document.createTextNode(" — "+x.detail)); $("srclist").appendChild(li); }
} else $("srcbox").style.display="none";

const R = DATA.results;
// game cards
for(const gm of DATA.games){
  const card=el("div",null,"game"); card.dataset.key=gm.key;
  const hd=el("div",null,"hd"); hd.appendChild(el("span",`${gm.away} @ ${gm.home}`)); hd.appendChild(el("small",fmtTime(gm.start))); card.appendChild(hd);
  const ol=el("ol");
  for(const p of R.filter(x=>x.game===gm.key).slice(0,3)){ const li=el("li"); li.appendChild(el("b",p.player)); li.appendChild(document.createTextNode(` ${p.team} · ${(p.prob*100).toFixed(0)}%`)); ol.appendChild(li); }
  card.appendChild(ol);
  if(gm.b2b&&gm.b2b.length) card.appendChild(el("div",`Back-to-back: ${gm.b2b.join(", ")}`,"b2b"));
  card.onclick=()=>{ $("fGame").value = $("fGame").value===gm.key ? "" : gm.key; table(); };
  $("games").appendChild(card);
  $("fGame").add(new Option(`${gm.away} @ ${gm.home}`, gm.key));
}
for(const t of [...new Set(R.map(x=>x.team))].sort()) $("fTeam").add(new Option(t,t));

function filtered(){
  const fg=$("fGame").value, ft=$("fTeam").value, fp=$("fPos").value, fm=(+$("fMin").value||0)/100, fn=$("fName").value.trim().toLowerCase();
  const rows=R.filter(x=>(!fg||x.game===fg)&&(!ft||x.team===ft)&&(!fp||x.group===fp)&&x.prob>=fm&&(!fn||x.player.toLowerCase().includes(fn)));
  const k=sortKey;
  rows.sort((a,b)=>{ let va=a[k], vb=b[k]; if(k==="fair_odds"){va=-a.prob; vb=-b.prob;}
    if(va==null) return 1; if(vb==null) return -1; return (typeof va==="string"?va.localeCompare(vb):va-vb)*sortDir; });
  return rows;
}
function table(){
  document.querySelectorAll(".game").forEach(c=>c.classList.toggle("sel", c.dataset.key===$("fGame").value));
  const th=$("thead"); th.replaceChildren();
  for(const [k,label,cls] of COLS){
    const h=el("th", label+(k===sortKey?(sortDir<0?" ▼":" ▲"):""), (cls||"")+(k===sortKey?" sorted":""));
    h.onclick=()=>{ if(sortKey===k) sortDir*=-1; else { sortKey=k; sortDir=(cls==="num"&&k!=="rank")?-1:1; } table(); };
    th.appendChild(h);
  }
  const tb=$("tbody"); tb.replaceChildren();
  if(!R.length){ const tr=el("tr"); const td=el("td",(DATA.notes||[])[0]||"No games today.","empty"); td.colSpan=COLS.length; tr.appendChild(td); tb.appendChild(tr); $("count").textContent=""; return; }
  const rows=filtered(), maxP=Math.max(...R.map(x=>x.prob), .01);
  $("count").textContent=`${rows.length} of ${R.length} skaters`;
  const frag=document.createDocumentFragment();
  for(const x of rows){
    const tr=el("tr");
    tr.appendChild(el("td",x.rank,"num")); tr.appendChild(el("td",x.player)); tr.appendChild(el("td",x.team));
    tr.appendChild(el("td",(x.home?"vs ":"@ ")+x.opp,"dim")); tr.appendChild(el("td",x.pos,"dim"));
    tr.appendChild(el("td",x.line||"–","dim")); tr.appendChild(el("td",x.pp_unit||"–",x.pp_unit==="PP1"?"":"dim"));
    const tp=el("td",null,"num"), pb=el("div",null,"pbar"), tk=el("div",null,"track"), bar=el("i");
    bar.style.width=(x.prob/maxP*100).toFixed(0)+"%"; tk.appendChild(bar); pb.appendChild(tk); pb.appendChild(el("span",(x.prob*100).toFixed(1)+"%")); tp.appendChild(pb); tr.appendChild(tp);
    tr.appendChild(el("td",x.fair_odds,"num"));
    if(DATA.has_odds){
      const b=el("td",x.book_odds==null?"–":(x.book_odds>0?"+":"")+x.book_odds,"num"); if(x.book) b.title=x.book; tr.appendChild(b);
      tr.appendChild(el("td",x.mkt_prob==null?"–":(x.mkt_prob*100).toFixed(1)+"%","num"));
      tr.appendChild(el("td",x.edge==null?"–":(x.edge>0?"+":"")+(x.edge*100).toFixed(1),"num "+(x.edge>0?"pos":"neg")));
    }
    tr.appendChild(el("td",x.exp_goals.toFixed(2),"num")); tr.appendChild(el("td",x.proj_toi.toFixed(1),"num"));
    tr.appendChild(el("td",x.pp_toi==null?"–":x.pp_toi.toFixed(1),"num"));
    tr.appendChild(el("td",x.goals,"num")); tr.appendChild(el("td",x.l10_goals??"–","num")); tr.appendChild(el("td",x.l10_shots??"–","num"));
    const tg=el("td"); tg.appendChild(document.createTextNode(x.opp_goalie+" "));
    const conf=/confirm/i.test(x.goalie_status), proj=/projected/i.test(x.goalie_status);
    tg.appendChild(el("span", conf?"confirmed":proj?"projected":x.goalie_status.toLowerCase(), "tag "+(conf?"ok":proj?"":"warn"))); tr.appendChild(tg);
    const ts=el("td"); ts.appendChild(el("span",x.status,"tag "+(x.status==="active"?"ok":"warn"))); tr.appendChild(ts);
    frag.appendChild(tr);
  }
  tb.appendChild(frag);
}
$("csv").onclick=()=>{
  const cols=["rank","player","team","opp","home","pos","line","pp_unit","prob","fair_odds","book_odds","book","mkt_prob","edge","exp_goals","proj_toi","pp_toi","pp_share","rate60","xg60","gp","goals","ppg","l10_goals","l10_shots","opp_goalie","goalie_status","goalie_factor","opp_def_factor","opp_pk","b2b","opp_b2b","status","game"];
  const esc=v=>{ v=v==null?"":String(v); return /[",\n]/.test(v)?'"'+v.replace(/"/g,'""')+'"':v; };
  const a=document.createElement("a");
  a.href=URL.createObjectURL(new Blob([[cols.join(",")].concat(filtered().map(r=>cols.map(c=>esc(r[c])).join(","))).join("\n")],{type:"text/csv"}));
  a.download=`nhl-goal-odds-${DATA.date}.csv`; a.click();
};
["fGame","fTeam","fPos","fMin","fName"].forEach(id=>$(id).addEventListener("input",table));
table();
</script>
</body>
</html>
"""


if __name__ == "__main__":
    main()
