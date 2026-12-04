# Game Library Aggregator

Aggregate your **Steam** and **Heroic Games Launcher** (Epic, GOG, Amazon, Sideloaded) libraries into a single offline HTML dashboard and CSV—sortable by **Critic Score** and **User Score**, with genres, themes, and Steam Deck / ProtonDB compatibility.

Zero external dependencies (Python 3 stdlib only).

## Highlights

- **Auto-discovers libraries:** Reads your full owned Steam backlog from local `packageinfo.vdf` / `appinfo.vdf` *(no Steam API key needed)* + Heroic's Epic, GOG, Amazon & Sideloaded caches, filtering out DLCs/content packs/test servers and merging cross-store duplicates.
- **Reviews & metadata:** IGDB (Critic Score with parent/remaster inheritance, Genres, Themes, non-Steam User Score fallback) + Steam Metacritic fallback + Steam User Reviews (`%` & review count).
- **Linux / Deck compatibility:** Steam Deck Verified status & ProtonDB tier badges.
- **Interactive dashboard:** Steam-style cover **Tiles** & **Table** views, unrated (`—`) games pinned to the bottom when sorting, Genre/Theme/Store/Compatibility/"No Critic Score"/Played Status filters, personal **Played** tracking with **Liked / Mixed / Not Liked** ratings (auto-saved in browser + optional **Secret GitHub Gist** cloud backup + JSON export/import), and CSV export.
- **SQLite cache (`cache.db`):** Caches results for 30 days so future runs only fetch new games.

## Quick Start

```bash
git clone https://github.com/BuneZT/game-library-aggregator.git
cd game-library-aggregator
cp .env.example .env
```

Add your free Twitch/IGDB credentials to `.env` (create a Confidential app at <https://dev.twitch.tv/console/apps> with redirect URL `http://localhost`):

```env
IGDB_CLIENT_ID=your_client_id
IGDB_CLIENT_SECRET=your_client_secret
```

Run and open the dashboard:

```bash
python3 aggregate_games.py
xdg-open output/games.html
```

## Played Tracking & Secret GitHub Gist Backup

- Click **Mark Played** on any game card or table row and pick **Liked**, **Mixed**, or **Not Liked** (every played game requires an opinion, so games stay visible while filtering by *Unplayed Only* until you pick a rating).
- Ratings are saved automatically in browser `localStorage`, and you can download/restore `played_status.json` anytime via **Save Status** / **Import Status**.
- **Optional off-device cloud backup (keeps your repo public while ratings stay private):**
  1. Create a GitHub token with the `gist` scope at <https://github.com/settings/tokens>.
  2. Click **Gist Sync** in `output/games.html`, paste your token (leave Gist ID blank to auto-create a Secret Gist), and click **Save & Sync Now** — every rating change auto-syncs to your Secret Gist.
  3. Optionally add `GITHUB_GIST_TOKEN` and `GITHUB_GIST_ID` to `.env` so `python3 aggregate_games.py` also syncs with your Secret Gist on each run. (You can always find your Secret Gist ID later at `https://gist.github.com/<your-username>/secret`.)

## CLI Flags

- `--dry-run` — List discovered libraries without calling APIs
- `--limit N` — Process only the first `N` games
- `--refresh` — Re-fetch all cached scores and compatibility ratings
- `--steam-local` — Read installed Steam games only (`appmanifest_*.acf`)
- `--skip-steam` / `--skip-heroic` / `--no-compat` — Skip specific sources
- `--status-file PATH` — Load/save played/rating status from a JSON backup (defaults to `played_status.json` if present)
- `--gist-id ID` / `--push-gist` / `--no-gist` — Sync played/rating status with a Secret GitHub Gist (`GITHUB_GIST_TOKEN` & `GITHUB_GIST_ID` in `.env`)

## License

[MIT](LICENSE)
