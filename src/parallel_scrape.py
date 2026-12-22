#!/usr/bin/env python3
"""Run a season scrape as several parallel worker processes.

Each worker gets its own Chromium and a disjoint slice of the manifest, all
writing per-team caches into the same output directory, which is safe because
caches are one file per team. Teams are partitioned by site host (round-robin)
so two workers never hammer the same host under their per-host caps at once.
Workers resume from existing caches, so re-running this launcher just covers
the remaining teams.

Usage:
    uv run src/parallel_scrape.py --sport wlax --season 2025 \
      --teams-csv teams/2025_I_teams_with_urls.csv,teams/2025_II_teams_with_urls.csv,teams/2025_III_teams_with_urls.csv \
      --output-dir data/staging/2025-wlax --workers 4 --concurrency 6
"""

import argparse
import csv
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

import tldextract

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lacrosse_scraper import default_teams_csv  # noqa: E402
from roster_publication import load_team_manifest  # noqa: E402

SCRIPTS = {'wlax': 'src/wlacrosse_roster_scraper.py',
           'mlax': 'src/mlacrosse_roster_scraper.py'}


def host_of(url: str) -> str:
    extracted = tldextract.extract(url)
    domain = (extracted.domain + '.' + extracted.suffix) if extracted.domain else url
    return ((extracted.subdomain + '.') if extracted.subdomain else '') + domain


def partition_by_host(teams, workers: int):
    """Round-robin whole hosts across workers."""
    host_order = {}
    slices = [[] for _ in range(workers)]
    for team in teams:
        host = host_of(team['url'])
        index = host_order.setdefault(host, len(host_order))
        slices[index % workers].append(team)
    return slices


def read_raw_rows(teams_csv: str) -> dict[int, dict[str, str]]:
    raw_rows: dict[int, dict[str, str]] = {}
    for path in teams_csv.split(','):
        with open(path.strip(), newline='', encoding='utf-8-sig') as handle:
            for row in csv.DictReader(handle):
                raw_rows[int(row['team_id'])] = dict(row)
    return raw_rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sport', required=True, choices=('wlax', 'mlax'))
    parser.add_argument('--season', required=True)
    parser.add_argument('--teams-csv')
    parser.add_argument('--output-dir', required=True)
    parser.add_argument('--workers', type=int, default=4)
    parser.add_argument('--concurrency', type=int, default=6,
                        help='Batch size / page concurrency per worker')
    parser.add_argument('--per-host', type=int, default=3)
    parser.add_argument('--fetch', default='browser',
                        choices=('auto', 'browser', 'requests'))
    parser.add_argument('--refresh', action='store_true')
    args = parser.parse_args()

    teams_csv = args.teams_csv or default_teams_csv(
        args.sport, args.season, getattr(args, 'division', '') or '')
    all_teams = load_team_manifest(teams_csv, require_division=True, season=args.season)
    workers = max(1, min(args.workers, 12))
    raw_rows = read_raw_rows(teams_csv)
    columns = list(next(iter(raw_rows.values())).keys())

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    slices = partition_by_host(all_teams, workers)
    slice_paths = []
    for index, slice_teams in enumerate(slices):
        slice_path = out_dir / f'workers_slice_{index}.csv'
        with open(slice_path, 'w', newline='', encoding='utf-8') as handle:
            writer = csv.DictWriter(handle, fieldnames=columns)
            writer.writeheader()
            for team in slice_teams:
                writer.writerow(raw_rows[team['ncaa_id']])
        slice_paths.append(slice_path)
        print(f"worker {index}: {len(slice_teams)} teams -> {slice_path.name}")

    procs = []
    for index, slice_path in enumerate(slice_paths):
        cmd = [
            'uv', 'run', SCRIPTS[args.sport],
            '--season', args.season,
            '--teams-csv', str(slice_path),
            '--output-dir', args.output_dir,
            '--fetch', args.fetch,
            '--concurrency', str(args.concurrency),
            '--per-host', str(args.per_host),
        ]
        if args.refresh:
            cmd.append('--refresh')
        procs.append((index, subprocess.Popen(cmd)))

    failures = []
    for index, proc in procs:
        code = proc.wait()
        if code != 0:
            failures.append(f'worker {index} exited {code}')
    if failures:
        print('\n'.join(failures))
        sys.exit(1)
    print(f'All {len(procs)} workers finished.')


if __name__ == '__main__':
    main()
