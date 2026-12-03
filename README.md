# NHL Anytime Goal Odds — daily page

A web page that rebuilds itself every day with every skater in that day's NHL
games, ranked by his probability of scoring at least one goal.

GitHub runs `build_page.py` at about 10 AM and again at about 4:30 PM Eastern,
after most starting goalies are confirmed. The script pulls data from:

| Source | What it adds |
|---|---|
| **NHL API** | Schedule, rosters, season stats, last-10-game logs (recent ice time, games missed), back-to-backs |
| **NHL stats service** | Each player's power-play minutes; each team's power-play and penalty-kill rates |
| **MoneyPuck.com** | Expected goals overall and on the power play, even-strength and penalty-kill defence, goalie quality. Free for non-commercial use; the page credits MoneyPuck. |
| **Daily Faceoff** | Starting goalies; projected lines, power-play units and game-time decisions |
| **ESPN** | Injury report (out, injured reserve, day-to-day) |
| **The Odds API** *(optional)* | Sportsbook anytime-goal prices, to compare the model with the market |

Each update lists on the page which sources loaded, so you can see when one is
missing. Natural Stat Trick blocks automated downloads from GitHub's servers,
and Evolving-Hockey is subscription-only, so neither is used.

**How the model uses them:** a player's scoring rate (expected goals and goals,
pulled toward the league average) × projected minutes. His chances are split
into even strength and power play. The even-strength part is scaled by the
opponent's 5-on-5 defence. The power-play part is scaled by how leaky the
opponent's penalty kill is and how often they're shorthanded. Then come the
opposing starting goalie, home ice, and back-to-back fatigue. Injury,
game-time-decision and lineup flags lower the chance he plays at all.

## Optional: sportsbook prices

1. Get a free key at https://the-odds-api.com. The free plan has 500 credits a
   month. Each game costs one credit per update, and prices are fetched only on
   the afternoon update (and on manual runs), so about 7 games a day uses
   roughly 220 credits a month.
2. In the repository: **Settings → Secrets and variables → Actions → New
   repository secret**. Name it `ODDS_API_KEY`, paste the key, click
   **Add secret**.
3. From the next afternoon update, the table gains **Book** (best price),
   **Mkt** (the market's implied chance) and **Edge** (the model's chance minus
   the market's) columns.

## One-time setup (about 10 minutes)

1. **Create a free GitHub account** at github.com, if you don't have one.
2. **Make a new repository:** click **+ → New repository**, name it
   `nhl-goal-odds`, choose **Public** (free GitHub Pages needs a public
   repository), and click **Create repository**.
3. **Upload these files:** on the new repository's page, click
   **uploading an existing file**. Drag in everything from this folder,
   including the hidden `.github` folder, then click **Commit changes**.
   - On a Mac, press Cmd+Shift+. in Finder to show hidden folders.
   - If `.github` won't drag in, click **Add file → Create new file**, type
     `.github/workflows/daily.yml` as the name, paste in that file's contents,
     and commit.
4. **Run it the first time:** **Actions** tab → *Build daily goal-odds page* →
   **Run workflow**. Wait about 2 minutes for a green check.
5. **Turn on the page:** **Settings → Pages**. Under *Build and deployment*,
   set Source to **Deploy from a branch**, Branch **main**, folder **/docs**,
   and click **Save**.
6. **Open your page:** `https://<your-username>.github.io/nhl-goal-odds/`.
   Bookmark it. It now updates on its own every day.

## Good to know

- **Manual refresh:** Actions → *Build daily goal-odds page* → **Run workflow**.
- **Change the update times:** edit the two `cron:` lines in
  `.github/workflows/daily.yml`. The times are UTC.
- **Tune the model:** the weights are at the top of `build_page.py`.
- **When GitHub pauses the schedule:** GitHub stops scheduled runs in a
  repository with no activity for 60 days. The daily commits count as activity,
  so this normally won't happen. If it does, GitHub emails you and you
  re-enable the schedule on the Actions tab.
- **Run it yourself:** `python build_page.py --date 2026-12-05`, then open
  `docs/index.html`.
