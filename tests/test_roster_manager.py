"""RosterManager cache lifecycle with a stubbed scraper (no network)."""

import json

import pytest

import lacrosse_scraper as ls
import roster_publication as publication


class FakeScraper:
    def __init__(self, **kwargs):
        self.profiles_mode = kwargs.get('profiles_mode', 'missing')
        self.fetcher = type('F', (), {'__name__': 'FakeFetcher'})()
        self._results = getattr(self, '_results', {})

    def scrape_rosters(self, teams, season, division="", sport='wlax'):
        return [self._results.get(team['ncaa_id'], ls.TeamResult()) for team in teams]

    def enrich_profiles(self, players):
        pass

    def close(self):
        pass


def ok_result(team, season='2025', division='I', n=2):
    players = [
        ls.Player(team_id=team['ncaa_id'], team=team['team'], season=season,
                  division=division, name=f'Player {i}', jersey=str(i % 10))
        for i in range(n)
    ]
    return ls.TeamResult(players=players, status='ok', fetched_at='2025-08-01T00:00:00+00:00',
                         requested_url=team['url'], source_url=team['url'],
                         season_verification='matched', platform='sidearm')


def make_manager(tmp_path, results, monkeypatch):
    cls = type('FakeScraperBound', (FakeScraper,), {})
    cls._results = results
    monkeypatch.setattr(ls, 'StandardScraper', cls)
    return ls.RosterManager(season='2025', sport='wlax', output_dir=str(tmp_path),
                            fetch_mode='never', concurrency=2)


def team_row(ncaa_id=1001, **overrides):
    row = ls.__dict__ and {
        'ncaa_id': ncaa_id, 'team': f'Team {ncaa_id}',
        'url': f'https://site{ncaa_id}.edu/sports/lacrosse',
        'school_id': 300 + ncaa_id, 'division': 'I', 'roster_url': '', 'platform': '',
    }
    row.update(overrides)
    return row


def test_cache_roundtrip_and_resume(tmp_path, monkeypatch):
    results = {1001: ok_result(team_row(1001))}
    manager = make_manager(tmp_path, results, monkeypatch)
    all_players = manager.scrape_teams([team_row(1001)])
    assert len(all_players) == 2
    cache_file = tmp_path / 'teams' / 'wlax_1001_2025.json'
    payload = json.loads(cache_file.read_text())
    assert payload['schema_version'] == publication.SCHEMA_VERSION
    assert payload['sport'] == 'wlax'
    assert payload['school_id'] == 1301
    assert payload['status'] == 'ok'
    assert payload['player_count'] == 2

    # A second run serves the settled cache instead of re-scraping
    results2 = {1001: ok_result(team_row(1001), n=5)}  # different result is ignored
    manager2 = make_manager(tmp_path, results2, monkeypatch)
    seen = []
    original_load = manager2._load_cache

    def spied(team):
        cached = original_load(team)
        if cached is not None:
            seen.append(team['ncaa_id'])
        return cached

    manager2._load_cache = spied
    players2 = manager2.scrape_teams([team_row(1001)])
    assert seen == [1001]
    assert len(players2) == 2


def test_failed_cache_is_retied(tmp_path, monkeypatch):
    results = {1001: ls.TeamResult(players=[], status='http_error', detail='HTTP 500',
                                   fetched_at='x', requested_url='u', source_url='u')}
    manager = make_manager(tmp_path, results, monkeypatch)
    manager.scrape_teams([team_row(1001)])
    # A failed status is not settled: loading the cache returns None
    assert manager._load_cache(team_row(1001)) is None


def test_zero_player_status_is_cached(tmp_path, monkeypatch):
    results = {1001: ls.TeamResult(players=[], status='empty', detail='no players parsed',
                                   fetched_at='x', requested_url='u', source_url='u',
                                   season_verification='unknown', platform='sidearm')}
    manager = make_manager(tmp_path, results, monkeypatch)
    manager.scrape_teams([team_row(1001)])
    cached = manager._load_cache(team_row(1001))
    assert cached is not None and cached['status'] == 'empty'


def test_identity_mismatch_retries(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, {1001: ok_result(team_row(1001))}, monkeypatch)
    manager.scrape_teams([team_row(1001)])
    cached = json.loads((tmp_path / 'teams' / 'wlax_1001_2025.json').read_text())
    cached['school_id'] = 999
    (tmp_path / 'teams' / 'wlax_1001_2025.json').write_text(json.dumps(cached))
    assert manager._load_cache(team_row(1001)) is None


def test_publish_season_uses_full_manifest(tmp_path, monkeypatch):
    results = {1001: ok_result(team_row(1001))}
    manager = make_manager(tmp_path, results, monkeypatch)
    manifest = tmp_path / 'teams.csv'
    manifest.write_text(
        "season,ncaa_division,ncaa_division_formatted,team_conference_name,"
        "team_id,school_name,sport_id,school_id,url\n"
        "2025,1,I,T,1001,Team 1001,WLA,1301,https://site1001.edu/sports/lacrosse\n"
    )
    teams = manager.load_teams(str(manifest))
    manager.scrape_teams(teams, max_teams=None)
    coverage = manager.publish_season(teams)
    assert coverage['publication_status'] == 'complete'
    assert coverage['player_count'] == 2
    assert (tmp_path / 'json' / 'rosters_wlax_2025_I.json').exists()
