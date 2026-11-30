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
def load_mp(kind, season):
    text = http_get(MP.format(season=season, kind=kind))
    if not text or "situation" not in text[:2000]:
        return []
    return [r for r in csv.DictReader(io.StringIO(text)) if r.get("situation") == "all"]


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


def norm(s):
    return re.sub(r"[^a-z]", "", (s or "").lower())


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
    have_mp = bool(mp_cur or mp_prev)
    if have_mp:
        sources.append("MoneyPuck.com")
    else:
        notes.append("MoneyPuck data unavailable - using NHL shots/goals only (less accurate).")

    priors = {}
    for pos in ("F", "D"):
        xg = g = h = 0.0
        for src in (mp_cur, mp_prev):
            for r in src.values():
                if (r["pos"] == "D") == (pos == "D") and r["ice"] > 0:
                    xg += r["xg"]; g += r["g"]; h += r["ice"]
        priors[pos] = (xg / h, g / h) if h > 50 else (FALLBACK_RATE60[pos], FALLBACK_RATE60[pos])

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

    dfo = []
    if not no_dfo:
        log("Checking Daily Faceoff starting goalies")
        dfo = get_starting_goalies(date_str)
        if dfo:
            sources.append("Daily Faceoff")
        else:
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
            tf = team_factor(opp)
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
                status = "active" if missed == 0 else f"missed last {missed}"

                lam = rate60 * toi / 60.0 * tf * gf * (HOME_FACTOR if home else AWAY_FACTOR)
                prob = avail * poisson_p(lam)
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
                    "opp_def_factor": round(tf, 3), "status": status,
                    "game": f'{game["away"]}@{game["home"]}',
                })

    results.sort(key=lambda r: r["prob"], reverse=True)
    for i, r in enumerate(results, 1):
        r["rank"] = i
    game_list = [{"key": f'{g["away"]}@{g["home"]}', "away": g["away"], "home": g["home"],
                  "start": g["start"], "state": g["state"],
                  "away_name": g["names"][g["away"]], "home_name": g["names"][g["home"]]}
                 for g in games]
    log("Done")
    return {"date": date_str, "games": game_list, "results": results, "sources": sources,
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
    G = season goals, L10 = goals in last 10 games. Goalie tags come from Daily Faceoff at build time.
    Data: NHL API, <a href="https://moneypuck.com" style="color:var(--accent)">MoneyPuck.com</a>, Daily Faceoff.
    Updated automatically each morning and again late afternoon.
  </footer>
</main>
<script>
const BOOT = /*__DATA__*/null;
const DATA = BOOT.data;
const $ = id => document.getElementById(id);
const COLS = [
  ["rank","#","num"],["player","Player"],["team","Team"],["opp","Opp"],["pos","Pos"],
  ["prob","P(G)","num"],["fair_odds","Fair","num"],["exp_goals","xG","num"],["proj_toi","TOI","num"],
  ["goals","G","num"],["l10_goals","L10","num"],["l10_shots","L10 SOG","num"],
  ["opp_goalie","Opp goalie"],["status","Status"]];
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

const R = DATA.results;
// game cards
for(const gm of DATA.games){
  const card=el("div",null,"game"); card.dataset.key=gm.key;
  const hd=el("div",null,"hd"); hd.appendChild(el("span",`${gm.away} @ ${gm.home}`)); hd.appendChild(el("small",fmtTime(gm.start))); card.appendChild(hd);
  const ol=el("ol");
  for(const p of R.filter(x=>x.game===gm.key).slice(0,3)){ const li=el("li"); li.appendChild(el("b",p.player)); li.appendChild(document.createTextNode(` ${p.team} · ${(p.prob*100).toFixed(0)}%`)); ol.appendChild(li); }
  card.appendChild(ol);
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
  if(!R.length){ const tr=el("tr"); const td=el("td",(DATA.notes||[])[0]||"No games today.","empty"); td.colSpan=14; tr.appendChild(td); tb.appendChild(tr); $("count").textContent=""; return; }
  const rows=filtered(), maxP=Math.max(...R.map(x=>x.prob), .01);
  $("count").textContent=`${rows.length} of ${R.length} skaters`;
  const frag=document.createDocumentFragment();
  for(const x of rows){
    const tr=el("tr");
    tr.appendChild(el("td",x.rank,"num")); tr.appendChild(el("td",x.player)); tr.appendChild(el("td",x.team));
    tr.appendChild(el("td",(x.home?"vs ":"@ ")+x.opp,"dim")); tr.appendChild(el("td",x.pos,"dim"));
    const tp=el("td",null,"num"), pb=el("div",null,"pbar"), tk=el("div",null,"track"), bar=el("i");
    bar.style.width=(x.prob/maxP*100).toFixed(0)+"%"; tk.appendChild(bar); pb.appendChild(tk); pb.appendChild(el("span",(x.prob*100).toFixed(1)+"%")); tp.appendChild(pb); tr.appendChild(tp);
    tr.appendChild(el("td",x.fair_odds,"num")); tr.appendChild(el("td",x.exp_goals.toFixed(2),"num")); tr.appendChild(el("td",x.proj_toi.toFixed(1),"num"));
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
  const cols=["rank","player","team","opp","home","pos","prob","fair_odds","exp_goals","proj_toi","rate60","xg60","gp","goals","ppg","l10_goals","l10_shots","opp_goalie","goalie_status","goalie_factor","opp_def_factor","status","game"];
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
