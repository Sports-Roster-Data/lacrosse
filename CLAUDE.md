# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

NCAA lacrosse roster scrapers (women's D-I/II/III, men's) that turn school athletics sites into CSV/JSON.

## Commands

There is no build, lint config, test suite, or dependency manifest. Run everything from the repo root, since the `teams/` and `data/raw/` paths are relative.

```bash
pip install beautifulsoup4 requests tldextract

# Women's: I, II or III (the matching teams CSV is picked automatically)
python src/wlacrosse_roster_scraper.py --season 2025 --division I

# Men's: same flags
python src/mlacrosse_roster_scraper.py --season 2025 --division II

# Test a change against one team or a few, writing outside data/raw
python src/wlacrosse_roster_scraper.py --season 2025 --team 593878 --output-dir /tmp/lax-test
python src/wlacrosse_roster_scraper.py --season 2025 --division I --limit 5 --output-dir /tmp/lax-test
```

- Partial runs add `_team{id}` or `_limit{n}` to output and report filenames, so they don't overwrite full-run files. Keep that when changing `save_results`, and still use `--output-dir` for test runs to keep them out of `data/raw`.
- `--team` searches the D-I CSV unless `--division` or `--teams-csv` says otherwise.
- The men's script uses `{season}_{division}_mens_with_urls.csv`, else `{season}_all_mens_lacrosse_with_urls.csv` filtered by division. It must never fall back to `*_teams_with_urls.csv`, which lists women's teams.
- JavaScript-rendered sites are fetched with `uv run shot-scraper html`, so `uv` and `shot-scraper` (plus its browser) must be available. The "Install with: uv sync" error message is misleading: there is no `pyproject.toml`.

## Architecture

The two scripts in `src/` are self-contained, roughly 3,500-line near-copies with no shared module. They differ mainly in `extract_position`, URL format names (`wlax_*` / `mlax_*`), default teams CSV, and output prefix (`rosters_wlax_` / `rosters_mlax_`). **A parsing or URL fix usually has to be made in both.** Some docstrings and help text still say "soccer", left over from the scraper this was adapted from.

Flow for each team row:

1. `RosterManager` picks `JSScraper` if `TeamConfig.requires_javascript(id)`, otherwise `StandardScraper`.
2. `TeamConfig.get_url_format` (explicit config entry, else guessed from the CSV `url`) feeds `URLBuilder.build_roster_url`. The scraper then tries fallback URL patterns.
3. `StandardScraper._extract_players` detects the site layout from the HTML (Sidearm list, cards and tables, PrestoSports, WMT Digital, WordPress, etc.) and dispatches to one of the `_extract_players_from_*` methods. Support for a new layout means a new method plus a detection branch there; the order of the checks matters.
4. `FieldExtractors` normalizes values, and `Player.to_dict` renames `year` to `class` and `team_id` to `ncaa_id` in output.

Behavior that is easy to miss:

- `JSScraper` returns **no players at all** if name or jersey coverage is under 80%, or position or class coverage is under 70%. `StandardScraper` has no such check.
- Both `scrape_team` methods catch their own exceptions and return `[]`, so errors show up in the `_zero_players.csv` report and rarely in `_failed.csv`. Check the log for the cause. Old reports are not deleted when a later run has none.
- A season mismatch on the page only logs a warning, so rosters from another season can be saved.
- `TeamConfig.TEAM_CONFIGS` is keyed by the integer compared against the CSV `team_id`, but many entries use what is the `school_id` in the CSVs (e.g. 457 North Carolina, 746 Virginia), so they never match. The same applies to the `team_id == 334` Kentucky special case. Check which ID you are using when adding an override. The men's dictionary was copied from the women's and has no entry matching a men's `team_id`.
- `TeamConfig.get_scraper_type` is dead code that references undefined attributes.

## Data

- `teams/{season}_{I,II,III}_teams_with_urls.csv` are the women's inputs (`sport_id` `WLA`). Men's inputs are `2025_I_mens_with_urls.csv` and `2025_all_mens_lacrosse_with_urls.csv` (`MLA`). Only files with a `url` column can be scraped; the 2010–2025 files without one are team lists for reference.
- Output goes to `data/raw/{csv,json}/` and is committed to the repo.
