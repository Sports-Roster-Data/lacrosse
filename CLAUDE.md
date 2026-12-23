# CLAUDE.md

This file provides guidance to Claude Code when working with code in this repository.

NCAA lacrosse roster scrapers (women's D-I/II/III and men's) that turn school athletics sites into CSV/JSON, built on the same architecture as `~/code/field-hockey`.

## Commands

```bash
uv sync                            # install dependencies into .venv
uv run playwright install chromium # one-time browser for fetching
uv run pytest                      # run the test suite

# Women's: I, II or III (the matching teams CSV is picked automatically)
uv run src/wlacrosse_roster_scraper.py --season 2025 --division I

# Men's: same flags
uv run src/mlacrosse_roster_scraper.py --season 2025 --division I

# Test a change against one team or a few, writing outside data/raw
uv run src/wlacrosse_roster_scraper.py --season 2025 --team 593878 --output-dir /tmp/lax-test
uv run src/mlacrosse_roster_scraper.py --season 2025 --division I --limit 5 --output-dir /tmp/lax-test
```

- Both entry points are thin wrappers around `src/lacrosse_scraper.py` (`main('wlax')` / `main('mlax')`); all flags (`--season`, `--division`, `--team`, `--limit`, `--teams-csv`, `--output-dir`, `--fetch auto|browser|requests`, `--refresh`, `--profiles missing|always|never`, `--concurrency`, `--per-host`, `--delay-min/max`, `--coverage-exceptions`, `--allow-partial`) come from there.
- A `--team`/`--limit` run updates only those caches and then re-publishes the season aggregate from the **full manifest's** caches — partial runs cannot overwrite full-run aggregates.
- Use `--output-dir` for test runs to keep them out of `data/raw`.

## Architecture

`src/lacrosse_scraper.py` is the single implementation for both sports; sport-specific bits are in `SPORT_CONFIGS` and the `default_teams_csv` resolver:

- **Fetching**: `BrowserFetcher` (Playwright Chromium on a background loop, sync API) is the default; `RequestsFetcher` (cloudscraper) is the fallback; `build_fetcher` selects. This replaced the old `uv run shot-scraper html` path — there is no `JSScraper` any more, and its old 80/70% coverage thresholds are gone.
- **URL builder**: keeps the lacrosse-specific URL formats (`ucf_table`, `asu_season_table`, `cincinnati_season_table`, `gmu_next_year`, `virginia_season`, `clemson_roster`, `kentucky_season`, `lax_index`, `lax_plain`, `lax_season_range`); `roster_url_candidates`/`past_season_urls` build the retry waves. `scrape_rosters` advances candidates on 404/empty/unsupported/season-mismatch; bare current-roster pages are accepted only with season evidence.
- **SeasonVerifier**: three-way (`matched|mismatch|unknown`); wrong-season pages are never published.
- **Parsing**: the spliced layout extractors (Sidearm classic/list/card, data-field and mod-roster tables, PrestoSports, `s-person-card`, WMT, WordPress, Kentucky) are shared verbatim — they used to be duplicated across both per-sport scripts. `extract_position` dispatches on the active sport mode; women's keeps the legacy GK/D/M/F mapping, men's normalizes to G/D/M/A + LSM/SSDM/FO (`set_position_mode`).
- **Caching / resume**: `RosterManager` writes `data/raw/teams/{sport}_{team_id}_{season}.json` (schema 2, with `school_id` and provenance). `ok`/`empty` caches are served; failed/invalid/stale caches retry. `publish_season` derives aggregates from the full manifest via `roster_publication`.
- **Publication** (`src/roster_publication.py`): `rebuild`, `rebuild-historical`, `validate`, `promote` subcommands; caches are canonical, aggregates/reports derived, corrections applied at load time. Aggregate names are division-qualified when the manifest is single-division (`rosters_wlax_2025_I.csv`), plain otherwise.
- **Corrections** (`src/roster_corrections.py` + `editor/app.py`): manual fixes live in `corrections/corrections_<season>.csv` and survive re-scrapes; caches stay as scraped.

Behavior that is easy to miss:

- `TeamConfig.TEAM_CONFIGS` is keyed by `school_id` (stable across seasons, shared by both sports) — the per-sport `wlax_*`/`mlax_*` format names from the old scripts were merged into one unified dictionary (`lax_*` names map to the same URL shapes). `requires_js` is documentation only now.
- The men's script must never fall back to `*_teams_with_urls.csv` (women's); `default_teams_csv('mlax', ...)` implements that rule.
- A season mismatch on the page is no longer a warning: the result is `season_mismatch` and retries the next URL candidate.
- Kentucky (school_id 334) bio enhancement and Sidearm position-backfill-from-bios still run over plain requests as best effort, even in browser fetch mode.
- `src/discover_teams.py` (`import`/`resolve`/`apply`) repairs `url` values in `teams/*_with_urls.csv` from the NCAA directory, joined on `school_id`; `resolve` writes only `data/manifests/url_resolution_{sport}_{season}.json`. The original URLs were often guesses, so an HTTP 0 usually means a wrong domain, not a blocked one.
- `backfill_profile_details.py` fills blank hometown/high_school/previous_school from stored profile URLs without re-scraping rosters; its report is resumable and keyed by `player_report_key`.
