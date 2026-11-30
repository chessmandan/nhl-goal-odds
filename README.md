# NHL Anytime Goal Odds — daily page

A web page that rebuilds itself every day with every skater in that day's NHL
games, ranked by his probability of scoring at least one goal.

GitHub runs `build_page.py` at about 10 AM and again at about 4:30 PM Eastern,
after most starting goalies are confirmed. The script pulls data from:

- **NHL API:** schedule, rosters, season stats, last-10-game logs
- **MoneyPuck.com:** expected goals, team defence and goalie quality. Free for
  non-commercial use; the page credits MoneyPuck.
- **Daily Faceoff:** confirmed and likely starting goalies

The finished page is published to GitHub Pages. Each day is also saved under
`docs/days/`, and a **Day** menu on the page lets you look back.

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
