"""Diagnostic: checks which extra data sources respond from GitHub's servers."""
import json, re, urllib.request, gzip, io, csv
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
def get(url):
    try:
        r = urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "gzip"}), timeout=30)
        b = r.read()
        if r.headers.get("Content-Encoding") == "gzip": b = gzip.decompress(b)
        return r.status, b.decode("utf-8", "replace")
    except urllib.error.HTTPError as e: return e.code, ""
    except Exception as e: return str(e), ""
def show(name, url):
    s, t = get(url); print(f"\n=== {name}: {s} len={len(t)}"); return t
def keys(o, d=0, maxd=4, path=""):
    if d > maxd: return
    if isinstance(o, dict):
        for k, v in list(o.items())[:40]:
            print("  "*d + f"{path}.{k}: {type(v).__name__}" + (f" = {str(v)[:80]!r}" if not isinstance(v,(dict,list)) else f" [{len(v)}]"))
            keys(v, d+1, maxd, "")
    elif isinstance(o, list) and o:
        keys(o[0], d+1, maxd, "[0]")

t = show("ESPN injuries", "https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/injuries")
if t: keys(json.loads(t), maxd=5)
t = show("NHL team summary", "https://api.nhle.com/stats/rest/en/team/summary?cayenneExp=seasonId=20262027%20and%20gameTypeId=2")
if t: d=json.loads(t); print(d.get("total"), json.dumps(d["data"][0])[:900])
t = show("NHL skater TOI", "https://api.nhle.com/stats/rest/en/skater/timeonice?limit=3&cayenneExp=seasonId=20262027%20and%20gameTypeId=2")
if t: d=json.loads(t); print(d.get("total"), json.dumps(d["data"][0])[:900])
t = show("NHL skater PP", "https://api.nhle.com/stats/rest/en/skater/powerplay?limit=3&cayenneExp=seasonId=20262027%20and%20gameTypeId=2")
if t: d=json.loads(t); print(d.get("total"), json.dumps(d["data"][0])[:900])
t = show("DFO lines TOR", "https://www.dailyfaceoff.com/teams/toronto-maple-leafs/line-combinations")
m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', t, re.S)
if m:
    d = json.loads(m.group(1)); pp = d.get("props",{}).get("pageProps",{})
    keys(pp, maxd=3)
    s = json.dumps(pp); i = s.find("pp1"); print("pp1 ctx:", s[max(0,i-600):i+400])
t = show("MoneyPuck skaters", "https://moneypuck.com/moneypuck/playerData/seasonSummary/2026/regular/skaters.csv")
if t:
    rows = list(csv.DictReader(io.StringIO(t))); print(sorted({r['situation'] for r in rows}), len(rows))
t = show("NST playerteams", "https://www.naturalstattrick.com/playerteams.php?fromseason=20262027&thruseason=20262027&stype=2&sit=all&score=all&stdoi=std&rate=n&team=ALL&pos=S&loc=B&toi=0&gpfilt=none&fd=&td=&tgp=410&lines=single&draftteam=ALL")
print(t[:300].replace("\n"," ")); h = re.findall(r"<th[^>]*>(.*?)</th>", t)[:60]; print(h)
t = show("NST teamtable", "https://www.naturalstattrick.com/teamtable.php?fromseason=20262027&thruseason=20262027&stype=2&sit=5v5&score=all&rate=y&team=all&loc=B&gpf=410&fd=&td=")
print(re.findall(r"<th[^>]*>(.*?)</th>", t)[:40])
t = show("Odds API (no key)", "https://api.the-odds-api.com/v4/sports/icehockey_nhl/events?apiKey=")
