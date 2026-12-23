"""URL building: sport formats, season-qualified candidates, past-season waves."""

import datetime

import pytest

import lacrosse_scraper as ls
from lacrosse_scraper import URLBuilder


def test_default_sidearm():
    assert URLBuilder.build_roster_url('https://goheels.com/sports/womens-lacrosse', '2025') == \
        'https://goheels.com/sports/womens-lacrosse/roster/2025'


def test_index_format():
    assert URLBuilder.build_roster_url('https://aicyellowjackets.com/sports/wlax/index', '2025', 'lax_index') == \
        'https://aicyellowjackets.com/sports/wlax/roster/2025'
    # Without /index the format degrades to the default shape
    assert URLBuilder.build_roster_url('https://aicyellowjackets.com/sports/wlax', '2025', 'lax_index') == \
        'https://aicyellowjackets.com/sports/wlax/roster/2025'


def test_academic_and_table_formats():
    url = 'https://example.com/sports/wlax'
    assert URLBuilder.build_roster_url(url, '2025', 'virginia_season') == \
        'https://example.com/sports/wlax/roster/season/2025-26/'
    assert URLBuilder.build_roster_url(url, '2025', 'cincinnati_season_table') == \
        'https://example.com/sports/wlax/roster/season/2025-26?view=table'
    assert URLBuilder.build_roster_url(url, '2025', 'asu_season_table') == \
        'https://example.com/sports/wlax/roster/season/2026?view=table'
    assert URLBuilder.build_roster_url(url, '2025', 'gmu_next_year') == \
        'https://example.com/sports/wlax/roster/2026'
    assert URLBuilder.build_roster_url(url, '2025', 'kentucky_season') == \
        'https://example.com/sports/wlax/roster/season/2025/'
    assert URLBuilder.build_roster_url(url, '2024-25', 'kentucky_season') == \
        'https://example.com/sports/wlax/roster/season/2025/'
    assert URLBuilder.build_roster_url(url, '2024-25', 'clemson_roster') == \
        'https://example.com/sports/wlax/roster/season/2024/?view=table'
    assert URLBuilder.build_roster_url(url, '2025', 'lax_season_range') == \
        'https://example.com/sports/wlax/2025-26/roster'
    assert URLBuilder.build_roster_url(url, '2025', 'ucf_table') == \
        'https://example.com/sports/wlax/roster/season/2025?view=table'


def test_unknown_format_falls_back():
    assert URLBuilder.build_roster_url('https://example.com/sports/wlax', '2025', 'nope') == \
        'https://example.com/sports/wlax/roster/2025'


def test_team_config_both_sports_share_dict():
    #school_id 334 (Kentucky) uses the season format for both entry points
    for sport in ('wlax', 'mlax'):
        fmt = ls.TeamConfig.get_url_format(334, 'https://ukathletics.com/sports/wlax', sport)
        assert fmt == 'kentucky_season'
        # Unconfigured schools auto-detect per sport
        assert ls.TeamConfig.get_url_format(999, 'https://x.com/sports/wlax/index', 'wlax') == 'lax_index'
        assert ls.TeamConfig.get_url_format(999, 'https://x.com/sports/mlax/index', 'mlax') == 'lax_index'
        assert ls.TeamConfig.get_url_format(999, 'https://x.com/sports/mlax', 'mlax') == 'lax_plain'


def test_candidates_are_season_qualified():
    candidates = URLBuilder.roster_url_candidates('https://emueagles.com/sports/wlax/index', '2025')
    assert candidates == [
        'https://emueagles.com/sports/wlax/roster/2025',
        'https://emueagles.com/sports/wlax/roster/season/2025',
        'https://emueagles.com/sports/wlax/roster',
        'https://emueagles.com/sports/wlax/roster.aspx',
    ]


def test_past_season_urls():
    urls = URLBuilder.past_season_urls('https://example.com/sports/wlax', '2025')
    # Spring sport: season 2025 lives in academic 2024-25
    assert urls == [
        'https://example.com/sports/wlax/roster/2025',
        'https://example.com/sports/wlax/roster/2024-25',
        'https://example.com/sports/wlax/roster/season/2025',
        'https://example.com/sports/wlax/roster/season/2024-25',
        'https://example.com/sports/wlax/2024-25/roster',
    ]
    # The bare current roster is never a past-season candidate
    assert 'https://example.com/sports/wlax/roster' not in urls


def test_past_season_urls_rewrite_season_range_path():
    urls = URLBuilder.past_season_urls('https://gowasps.com/sports/wlax/2021-22/roster', '2023')
    assert urls == ['https://gowasps.com/sports/wlax/2022-23/roster']


def test_default_teams_csv_rules():
    wlax_csv = ls.default_teams_csv('wlax', '2025', 'I')
    assert wlax_csv.endswith('teams/2025_I_teams_with_urls.csv')
    mlax_csv = ls.default_teams_csv('mlax', '2025')
    assert mlax_csv.endswith('teams/2025_all_mens_lacrosse_with_urls.csv')
    mlax_div = ls.default_teams_csv('mlax', '2025', 'I')
    assert mlax_div.endswith('teams/2025_I_mens_with_urls.csv')
    # Women's teams CSVs must never resolve for men's runs
    with pytest.raises(FileNotFoundError):
        ls.default_teams_csv('mlax', '1999')


def test_season_completed_after_spring():
    done = URLBuilder.season_completed
    assert not done('2026', datetime.date(2026, 4, 1))
    assert done('2026', datetime.date(2026, 7, 1))
    assert not done('2027', datetime.date(2026, 12, 23))
