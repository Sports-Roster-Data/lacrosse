# Lacrosse Roster Scraper

NCAA lacrosse roster scraper (women's and men's) based on the field-hockey
scraper architecture. Both sports share one implementation in
`src/lacrosse_scraper.py`; `src/wlacrosse_roster_scraper.py` and
`src/mlacrosse_roster_scraper.py` are thin entry points that fix the sport's
configuration.

## Features

- Scrapes rosters from NCAA Division I, II and III teams
- One shared parser chain covering the layouts lacrosse team sites use:
  - Classic Sidearm list rosters (`li.sidearm-roster-player`)
  - Modern Sidearm list/card items (`sidearm-roster-list-item`,
    `sidearm-list-card-item`)
  - Sidearm card and `s-person-card` design-system layouts
  - Sidearm tables (`table--roster`, `s-table-body__row`)
  - PrestoSports `data-label` tables, Bridgeport-style `data-field-label`
    tables, generic `mod-roster` divs
  - WMT Digital (`div.roster__item`), custom WordPress (`li.person__item`)
- Extracts name, jersey number, position (per sport), height, academic year,
  major, hometown, high school, previous school, and profile URL
- Season verification: a page that names the wrong season is never published;
  bare current-roster URLs are accepted only with positive page-season evidence
- Per-team caches with resume, plus a publication pipeline (validate, rebuild,
  promote), a corrections log + browser editor, and a profile-detail backfiller

## Installation

This project uses [uv](https://docs.astral.sh/uv/) for dependency management.

```bash
uv sync                               # install dependencies into .venv
uv run playwright install chromium    # one-time: browser used for fetching
```

## Team manifests

The expected teams for a season come from the NCAA season exports in
`teams/` (`*_teams_with_urls.csv` for women's — one file per division;
`*_mens_with_urls.csv` / `*_all_mens_lacrosse_with_urls.csv` for men's).
The scraper resolves the default CSV per sport:

- Women's: `teams/{season}_{division}_teams_with_urls.csv` (division
  defaults to I if omitted)
- Men's: `teams/{season}_{division}_mens_with_urls.csv` if it exists, else
  `teams/{season}_all_mens_lacrosse_with_urls.csv` (all divisions, filtered
  by `--division` when given). Men's must never read `*_teams_with_urls.csv`,
  which lists women's teams.

Pass `--teams-csv` to override, or a comma-separated list to publish one
aggregate across several division files. Manifest rows identify the stable
school by `school_id` (used for per-team configuration) and the season-scoped
program by `team_id` (the `ncaa_id` in the output).

### Repairing manifest URLs

`src/discover_teams.py` (ported from field-hockey) replaces wrong or dead URLs
in the team CSVs using the athletics sites in the NCAA Membership Directory,
joined on `school_id`:

```bash
# 1. Snapshot the directory. It answers scripts with HTTP 403, so open
#    https://web3.ncaa.org/directory/api/directory/memberList?type=12&sportCode=WLA
#    (MLA for men's) in a browser, save the JSON, and import that file.
uv run src/discover_teams.py import --sport wlax --from-file ~/Downloads/memberList.json
# 2. Find the sport's page on each official site (resumable; or use --team ID)
uv run src/discover_teams.py resolve --sport wlax --season 2025 \
  --exceptions data/manifests/coverage_exceptions_wlax_2025.csv
# 3. Review data/manifests/url_resolution_wlax_2025.json, then update the CSVs
uv run src/discover_teams.py apply --sport wlax --season 2025
```

`resolve` never touches the CSVs. It accepts a link found on the official site,
or a conventional path there whose page names the sport, and never the other
gender's page. `--exceptions` selects rows whose reason contains `--reason`
(default `unreachable`). Season verification stays with the scraper. The
directory lists current sponsors only, so discontinued programs stay unresolved.

## Fetching strategy

By default the scraper renders each roster page in a real headless Chromium
browser (via Playwright). This gets past the bot protection used by Sidearm
Sports team sites, which return 403 to plain HTTP requests, and renders
JavaScript rosters without a separate tool.

- `--fetch auto` (default): use the browser if Playwright is available,
  otherwise fall back to `requests`/`cloudscraper`.
- `--fetch browser`: require the browser (error if unavailable).
- `--fetch requests`: plain HTTP only (fast, but blocked by most team sites).

The browser fetcher blocks images/fonts/media, jitters a short delay between
requests, retries transient failures with backoff, and caps concurrency
globally (`--concurrency`, default 6) and per site (`--per-host`, default 3).

## Roster URL patterns

Per-team overrides live in `TeamConfig.TEAM_CONFIGS` in
`src/lacrosse_scraper.py`, keyed by `school_id` (stable across seasons). They
record the URL shape a site actually uses:

```python
334: {'url_format': 'kentucky_season', 'notes': 'Kentucky - WMT Digital ...'}
```

Unlisted teams fall back to the standard Sidearm shape
(`{base}/roster/{season}`) and then to a wave of candidates:
`/roster/season/{season}`, `/roster/`, `/roster.aspx`, and a season-range path
(`/sports/wlax/2025-26/roster`). Past seasons (earlier than the default season)
are scraped from season-specific URLs only, never the current roster page.

`requires_js` is kept in the configs as documentation: the browser fetcher now
renders JavaScript for every team.

## Usage

Paths default to the repository root, so these work from any directory.

### Scrape all teams (women's D-I, men's D-I)

```bash
uv run src/wlacrosse_roster_scraper.py --season 2025 --division I
uv run src/mlacrosse_roster_scraper.py --season 2025 --division I
```

### Test against one team or a few

```bash
uv run src/wlacrosse_roster_scraper.py --season 2025 --team 593878 --output-dir /tmp/lax-test
uv run src/mlacrosse_roster_scraper.py --season 2025 --division I --limit 5 --output-dir /tmp/lax-test
```

A `--team` or `--limit` run updates only the selected teams' caches; the
derived outputs are never replaced by the run's subset. Publication only
rewrites the aggregate once **every** team in the manifest has a cache — until
then the run logs `Season outputs not published` and leaves the previous
aggregate (and reports) untouched. Run without `--team`/`--limit`, or against
a staging directory, to publish.

### Skip profile pages

```bash
uv run src/wlacrosse_roster_scraper.py --profiles never --season 2025
```

`--profiles {missing,always,never}` controls fetching individual player
profiles to fill blank hometown, high school, and previous school
(`missing` is the default and only fetches profiles for players that are
missing a target detail).

## Caching and resume

Each team's result is cached to `data/raw/teams/{sport}_{team_id}_{season}.json`
(sport-prefixed so both sports can share the directory) as it completes. Re-runs
skip teams that already succeeded (`ok`) or legitimately returned zero players
(`empty`), and automatically retry everything else, so an interrupted run
resumes without re-scraping. Caches record a schema version, season, division,
`school_id`, UTC fetch timestamp, requested and final URLs, fetcher, platform,
and the season-verification outcome; a cache whose identity no longer matches
the manifest is re-scraped rather than trusted. Use `--refresh` to ignore the
cache and re-scrape all teams. Cached players still honor the selected
`--profiles` mode.

Wrong-season pages trigger the remaining URL fallbacks and are never published
as the requested season. A season-qualified URL with no page label is recorded
as `url_only`.

## Publication, validation, and staging

Per-team caches are canonical. Aggregate JSON/CSV and reports are derived from
**every team in the manifest**, in manifest order. Names are
division-qualified when the manifest covers a single division
(`rosters_wlax_2025_I.*`) and plain otherwise (`rosters_mlax_2025.*`).

A full refresh is best run against a clean staging directory:

```bash
STAGE=data/staging/2025-wlax-I   # staging/ is ignored by Git
# 1. Scrape (caches land in $STAGE/teams/)
uv run src/wlacrosse_roster_scraper.py --season 2025 --division I \
  --output-dir "$STAGE" --fetch browser --refresh
# 2. Publish the candidate from the caches
uv run src/roster_publication.py rebuild --season 2025 --sport wlax \
  --teams-csv teams/2025_I_teams_with_urls.csv --raw-dir "$STAGE"
# 3. Fill blank profile details (hometown, high school, previous school)
uv run src/backfill_profile_details.py --season 2025 --sport wlax \
  --teams-csv teams/2025_I_teams_with_urls.csv --output-dir "$STAGE" \
  --fetch browser
# 4. Check the candidate strictly, then promote it into data/raw
uv run src/roster_publication.py validate --season 2025 --sport wlax \
  --teams-csv teams/2025_I_teams_with_urls.csv --raw-dir "$STAGE" --strict
uv run src/roster_publication.py promote --season 2025 --sport wlax \
  --teams-csv teams/2025_I_teams_with_urls.csv \
  --source "$STAGE" --dest data/raw --strict
```

`promote` validates the complete candidate before its first destination write
and refuses while the profile-enrichment report still has pending or failed
records — finish the backfill step first. Once validation passes, it atomically
replaces only the expected target-season files, with a per-file rollback
journal: any mid-flight failure restores the destination.

`roster_publication.py` subcommands:

- `rebuild` — regenerate aggregates and reports from the caches in `--raw-dir`
- `rebuild-historical` — same, tolerating older caches without full provenance
- `validate` — check caches, aggregates, and reports agree (raises on problems)
- `promote` — validate a staging directory and copy it into `data/raw` atomically

Every discovered program must have a successful, nonempty roster by default.
If an official site stays unavailable, document the team in a coverage
exceptions CSV (NCAA ID, reason, attempted URL, review date, error) and add
`--coverage-exceptions <csv> --allow-partial` to the scraper, backfiller,
validation, and promotion commands. Exceptions are never silent; the coverage
report lists every uncovered team and marks a season `partial`.

## Profile detail backfill

```bash
uv run src/backfill_profile_details.py --season 2025 --sport wlax \
  --teams-csv teams/2025_I_teams_with_urls.csv --fetch browser
```

Visits the stored player profile URLs, fills only blank hometown, high school
and previous-school fields, rewrites the changed caches, and republishes. The
enrichment report is checkpointed every batch and is resumable; identity keys
use the NCAA team ID plus normalized profile URL (or a digest for URL-less
rows), so roster reordering never transfers one player's status to another.
Use `--retry-all`, `--retry-no-values`, or `--retry-field {hometown,high_school,
previous_school}` to revisit players, and `--normalize-only` to repair cached
school fields without fetching.

A profile that comes back as a bot challenge or a pre-JavaScript shell parses
to nothing and is recorded as `no_values`; the scraped detail is still in the
cache, so rerun with `--retry-no-values` and slower pacing
(`--concurrency 2 --per-host 1 --delay-min 1 --delay-max 2`) to recover it.
Because `--profiles missing` fetches profiles during the scrape itself, a
freshly scraped cache is often already complete — the backfiller then only
reports how many sites omit those details.

## Correcting rosters

Fix individual errors in the small browser editor, not in the season CSV or
JSON (those files are regenerated; direct edits are lost):

```bash
uv run editor/app.py
# then open http://127.0.0.1:5051 and pick a sport-season
```

- **Edit cells:** click a cell, change it, then **Save edits** (one batch).
- **Delete selected rows** that aren't players; the editor can't add players.
- **Undo:** reverse any batch from the side panel.
- Column filters match text; `=` finds blanks, `!` finds filled cells.

Every batch needs a note and is recorded in `corrections/corrections_<season>.csv`,
one row per change with old and new values. Saving rebuilds that season's
CSV/JSON/reports, so commit the log and the rebuilt files together. The caches
in `data/raw/teams` stay exactly as scraped; scraping, backfilling, rebuilds,
validation and promotion all re-apply the log, so corrections survive a
re-scrape. Players are matched by their scraped NCAA ID, name and jersey.

## Testing

```bash
uv run pytest
```

Unit tests cover both position mappings and the field extractors;
`test_parsers.py` covers the classic Sidearm, modern list-item and PrestoSports
layout fixtures, dispatch order, and season verification; `test_season_url.py`
covers URL formats, candidate waves, and past-season rules; `test_publication.py`
covers manifests, snapshots, coverage exceptions, and promotion rollback;
`test_discover_teams.py` covers manifest URL repair;
`test_roster_manager.py` covers cache lifecycle and resume; `test_profile_backfill.py`
covers enrichment states; and `test_editor.py` covers the corrections log and
the editor's API. Parser tests never touch the network.

## Output

- `data/raw/teams/{sport}_{team_id}_{season}.json` — per-team caches (canonical)
- `data/raw/json/rosters_{sport}_{season}[_{division}].json` — all players
- `data/raw/csv/rosters_{sport}_{season}[_{division}].csv` — all players
- `data/raw/reports/zero_players_…json` — teams whose roster parsed to zero
- `data/raw/reports/failed_teams_…json` — failed, unsupported, or wrong-season teams
- `data/raw/reports/profile_enrichment_…json` — resumable profile results
- `data/raw/reports/coverage_…json` — per-division coverage and validation problems
- `corrections/corrections_<season>.csv` — manual corrections log

## Positions

- **Women's** (legacy mapping carried over when the script was adapted from the
  soccer scraper): `GK`, `D`, `M`, `F`
- **Men's**: `G`, `D`, `M`, `A`, plus `LSM` (long-stick midfield),
  `SSDM` (short-stick defensive midfield), and `FO` (faceoff)

## Known limitations

- Headless Chromium gets past most, but not all, bot protection. A few sites
  fail outright (HTTP 0 across every URL candidate); raise
  `--delay-min/--delay-max`, lower `--per-host`, or collect those teams by
  hand, then record them as coverage exceptions instead of pretending the
  roster exists.
- The Kentucky (`school_id` 334) bio enhancement and the Sidearm position
  backfill-from-bios fetch profile pages over plain HTTP as best effort; with
  `--fetch browser` those sites may still block plain requests.
- Division reclassifications between seasons are not tracked by the manifests.
- The team CSVs are NCAA season exports, not reviewed manifests, so the
  manifests carry no resolved `roster_url`; the cache keeps whichever URL
  candidate the scraper settled on.
