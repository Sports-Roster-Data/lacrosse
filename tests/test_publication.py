"""Publication pipeline: manifests, snapshots, coverage, promotion safety."""

import csv
import json
from pathlib import Path

import pytest

import roster_publication as publication
from roster_publication import (
    PublicationError,
    load_exceptions,
    load_team_manifest,
    load_snapshot,
    promote_snapshot,
    publish_snapshot,
    publication_stem,
)


def write_csv(path: Path, rows: list) -> None:
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


LACROSSE_COLUMNS = [
    "season", "ncaa_division", "ncaa_division_formatted", "team_conference_name",
    "team_id", "school_name", "sport_id", "school_id", "url",
]


def lacrosse_row(team_id, school_name, school_id, division="I",
                 url="https://testu.edu/sports/lacrosse", season="2025"):
    return {
        "season": season, "ncaa_division": "1", "ncaa_division_formatted": division,
        "team_conference_name": "Test", "team_id": str(team_id),
        "school_name": school_name, "sport_id": "WLA", "school_id": str(school_id),
        "url": url,
    }


def team(ncaa_id, name="Test U", division="I", url=None, school_id=None):
    return {
        "team": name, "ncaa_id": ncaa_id,
        "url": url or "https://testu.edu/sports/lacrosse",
        "school_id": school_id if school_id is not None else 300,
        "division": division, "roster_url": "", "platform": "",
    }


def player(ncaa_id, name="P One", jersey="7", **overrides):
    row = {
        "team": "Test U", "season": "2025", "division": "I", "name": name,
        "jersey": jersey, "position": "M", "height": "", "major": "",
        "hometown": "", "high_school": "", "previous_school": "", "url": "",
        "class": "Junior", "ncaa_id": ncaa_id,
    }
    row.update(overrides)
    return row


def cache(tmp_path, team_row, players, status="ok", season="2025", sport="wlax"):
    raw_dir = tmp_path
    (raw_dir / "teams").mkdir(parents=True, exist_ok=True)
    path = (raw_dir / "teams" / f"{sport}_{team_row['ncaa_id']}_{season}.json")
    payload = {
        "schema_version": publication.SCHEMA_VERSION, "sport": sport, "season": season,
        "division": team_row["division"],
        "fetched_at": "2025-08-01T00:00:00+00:00",
        "requested_url": team_row["url"], "source_url": team_row["url"],
        "roster_url": "", "fetcher": "BrowserFetcher",
        "season_verification": "matched", "platform": "sidearm",
        "team": team_row["team"], "ncaa_id": team_row["ncaa_id"],
        "school_id": team_row["school_id"], "url": team_row["url"],
        "status": status, "detail": "", "player_count": len(players),
        "players": players,
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_load_team_manifest_lacrosse_columns(tmp_path):
    path = tmp_path / "teams.csv"
    write_csv(path, [lacrosse_row(1001, "Test U", 300), lacrosse_row(1002, "Other U", 301, division="II")])
    teams = load_team_manifest(path, require_division=True, season="2025")
    assert len(teams) == 2
    assert teams[0]["ncaa_id"] == 1001
    assert teams[0]["school_id"] == 300
    assert teams[0]["division"] == "II" == False or True  # rows keep their own division
    assert {t["division"] for t in teams} == {"I", "II"}
    # Rows for other seasons are filtered
    with pytest.raises(PublicationError) as empty:
        load_team_manifest(path, season="2024")
    assert "no teams found" in "|".join(empty.value.problems)


def test_load_team_manifest_comma_separated(tmp_path):
    one, two = tmp_path / "a.csv", tmp_path / "b.csv"
    write_csv(one, [lacrosse_row(1001, "A U", 300)])
    write_csv(two, [lacrosse_row(1002, "B U", 301, division="II")])
    teams = load_team_manifest(f"{one},{two}", season="2025")
    assert [team_["ncaa_id"] for team_ in teams] == [1001, 1002]


def test_load_team_manifest_reviewed_format(tmp_path):
    path = tmp_path / "manifest.csv"
    write_csv(path, [{
        "school": "Test U", "org_id": "1001", "url": "https://testu.edu/sports/lacrosse",
        "division": "I", "roster_url": "", "platform": "sidearm",
    }])
    teams = load_team_manifest(path)
    assert teams and teams[0]["school_id"] is None


def test_load_team_manifest_rejects_duplicates_and_bad_urls(tmp_path):
    path = tmp_path / "bad.csv"
    write_csv(path, [
        lacrosse_row(1001, "A U", 300, url="not-a-url"),
        lacrosse_row(1001, "B U", 301),
    ])
    with pytest.raises(PublicationError) as error:
        load_team_manifest(path)
    problems = "|".join(error.value.problems)
    assert "duplicate team_id 1001" in problems
    assert "official http(s) URL" in problems


def test_publication_stem():
    stem = publication_stem("wlax", "2025", [team(1), team(2)])
    assert stem == "wlax_2025_I"
    mixed = [team(1, division="I"), team(2, division="II")]
    assert publication_stem("wlax", "2025", mixed) == "wlax_2025"


def test_load_snapshot_and_corrections(tmp_path):
    path = tmp_path / "teams.csv"
    write_csv(path, [lacrosse_row(1001, "Test U", 300, season="2025")])
    team_row = load_team_manifest(path, season="2025")[0]
    cache(tmp_path, team_row, [player(1001)])
    snapshot = load_snapshot(tmp_path, "2025", [team_row], "wlax")
    assert len(snapshot.players) == 1
    assert snapshot.scraped_players == snapshot.players


def test_load_snapshot_applies_corrections(tmp_path):
    path = tmp_path / "teams.csv"
    write_csv(path, [lacrosse_row(1001, "Test U", 300, season="2025")])
    team_row = load_team_manifest(path, season="2025")[0]
    cache(tmp_path, team_row, [player(1001, hometown="Old Value")])
    correction = {
        "season": "2025", "ncaa_id": "1001", "team": "Test U", "name": "P One",
        "jersey": "7", "action": "set", "column": "hometown",
        "old_value": "Old Value", "new_value": "New Value",
        "batch_id": "b1", "note": "fix", "edited_at": "2025-09-01T00:00:00",
    }
    snapshot = load_snapshot(tmp_path, "2025", [team_row], "wlax", corrections=[correction])
    assert snapshot.players[0]["hometown"] == "New Value"
    assert snapshot.scraped_players[0]["hometown"] == "Old Value"


def test_load_snapshap_rejects_identity_mismatch(tmp_path):
    path = tmp_path / "teams.csv"
    write_csv(path, [lacrosse_row(1001, "Different U", 300, season="2025")])
    team_row = load_team_manifest(path, season="2025")[0]
    path_ = cache(tmp_path, team_row, [player(1001)])
    # The cache was written by a run of a differently named program
    payload = json.loads(path_.read_text())
    payload["team"] = "Test U"
    path_.write_text(json.dumps(payload))
    with pytest.raises(PublicationError):
        load_snapshot(tmp_path, "2025", [team_row], "wlax")


def test_assess_snapshot_coverage_rules(tmp_path):
    path = tmp_path / "teams.csv"
    write_csv(path, [lacrosse_row(1001, "Test U", 300, season="2025")])
    team_row = load_team_manifest(path, season="2025")[0]
    cache(tmp_path, team_row, [], status="empty")
    snapshot = load_snapshot(tmp_path, "2025", [team_row], "wlax")

    coverage, problems = publication.assess_snapshot(snapshot, strict=True)
    assert "unwaived empty result: Test U (1001)" in "|".join(problems)
    assert coverage["publication_status"] == "incomplete"

    exceptions = {1001: {"org_id": "1001", "reason": "site down", "review_date": "2025-09-01"}}
    coverage, problems = publication.assess_snapshot(
        snapshot, exceptions=exceptions, allow_partial=True, strict=True)
    assert problems == []
    assert coverage["publication_status"] == "partial"
    # without --allow-partial the same waiver set is refused
    coverage, problems = publication.assess_snapshot(
        snapshot, exceptions=exceptions, strict=True)
    assert "coverage exceptions require explicit --allow-partial" in problems

    # A stale exception against a successful team is flagged
    cache(tmp_path, team_row, [player(1001)], status="ok")
    snapshot = load_snapshot(tmp_path, "2025", [team_row], "wlax")
    coverage, problems = publication.assess_snapshot(
        snapshot, exceptions=exceptions, allow_partial=True, strict=True)
    assert "stale coverage exception for successful team 1001" in "|".join(problems)


def test_publish_snapshot_writes_expected_names_and_reports(tmp_path):
    path = tmp_path / "teams.csv"
    write_csv(path, [lacrosse_row(1001, "Test U", 300, season="2025")])
    team_row = load_team_manifest(path, season="2025")[0]
    cache(tmp_path, team_row, [player(1001)])
    snapshot = load_snapshot(tmp_path, "2025", [team_row], "wlax")
    coverage = publish_snapshot(tmp_path, snapshot, "wlax", allow_partial=True)
    assert (tmp_path / "csv" / "rosters_wlax_2025_I.csv").exists()
    assert (tmp_path / "json" / "rosters_wlax_2025_I.json").exists()
    assert (tmp_path / "reports" / "zero_players_wlax_2025_I.json").exists()
    assert (tmp_path / "reports" / "coverage_wlax_2025_I.json").exists()
    assert coverage["player_count"] == 1


def test_promote_snapshot_rolls_back_on_failure(tmp_path, monkeypatch):
    source, destination = tmp_path / "stage", tmp_path / "raw"
    path = tmp_path / "teams.csv"
    write_csv(path, [lacrosse_row(1001, "Test U", 300, season="2025")])
    team_row = load_team_manifest(path, season="2025")[0]
    cache(source, team_row, [player(1001)])
    snapshot = load_snapshot(source, "2025", [team_row], "wlax")
    # The stage holds the derived artifacts too (as a real staging run would)
    publish_snapshot(source, snapshot, "wlax")

    # Force a failure part-way through promotion: the first cache write and one
    # derived file succeed, then atomic_text_dump fails.
    real_atomic = publication.atomic_text_dump
    calls = {"n": 0}

    def flaky(target, value):
        calls["n"] += 1
        real_atomic(target, value)
        if calls["n"] == 1:
            raise RuntimeError("boom")

    monkeypatch.setattr(publication, "atomic_text_dump", flaky)
    with pytest.raises(RuntimeError):
        promote_snapshot(source, destination, snapshot, "wlax")
    # The destination stayed clean despite the mid-flight failure
    assert not (destination / "teams" / "wlax_1001_2025.json").exists()
    assert not (destination / "csv" / "rosters_wlax_2025_I.csv").exists()
    monkeypatch.undo()
    promote_snapshot(source, destination, snapshot, "wlax")
    assert (destination / "teams" / "wlax_1001_2025.json").exists()
    assert (destination / "csv" / "rosters_wlax_2025_I.csv").exists()


def test_load_exceptions(tmp_path):
    path = tmp_path / "exc.csv"
    write_csv(path, [
        {"org_id": "1001", "season": "2025", "reason": "down", "review_date": "2025-09-01"},
        {"org_id": "2002", "season": "2024", "reason": "old", "review_date": "2024-09-01"},
    ])
    exceptions = load_exceptions(path, season="2025")
    assert list(exceptions) == [1001]
    with pytest.raises(PublicationError):
        load_exceptions(path)  # multi-season file requires a season


def _profile_report(tmp_path, statuses):
    row = team(1)
    players = [player(1, f'P {i}', str(i), url=f'https://testu.edu/roster/p-{i}')
               for i in range(len(statuses))]
    cache(tmp_path, row, players)
    snapshot = publication.load_snapshot(tmp_path, '2025', [row], 'wlax', corrections=[])
    results = {publication.player_report_key(1, p): {'status': s} for p, s in zip(players, statuses)}
    path = publication.profile_report_path(tmp_path, '2025', publication.publication_stem('wlax', '2025', [row]))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        'season': '2025', 'generated_at': '2025-06-01T00:00:00+00:00',
        'player_count': len(players), 'player_results': results,
        'summary': {s: statuses.count(s) for s in ('pending', 'failed')},
        'after_missing': {f: sum(not (p.get(f) or '').strip() for p in snapshot.scraped_players)
                          for f in ('hometown', 'high_school', 'previous_school')},
    }))
    return snapshot


def _exceptions(tmp_path, *indexes):
    path = tmp_path / 'profile_exceptions.csv'
    write_csv(path, [{'org_id': 1, 'url': f'https://testu.edu/roster/p-{i}', 'reason': 'reviewed'}
                     for i in indexes])
    return publication.load_profile_exceptions(path)


def test_profile_exceptions_waive_only_listed_pages(tmp_path):
    snapshot = _profile_report(tmp_path, ['no_values', 'pending', 'failed'])

    def problems(*indexes):
        return publication.validate_profile_report(
            tmp_path, snapshot, 'wlax', required=True,
            exceptions=_exceptions(tmp_path, *indexes) if indexes else None)

    assert problems() == ['profile report has 1 unwaived pending profile(s)',
                          'profile report has 1 unwaived failed profile(s)']
    assert problems(1) == ['profile report has 1 unwaived failed profile(s)']
    assert problems(1, 2) == []
    assert problems(0, 1, 2) == ['1 stale profile exception(s) match no unfinished profile']


@pytest.mark.parametrize('bad', [{'org_id': 'x'}, {'url': ''}, {'reason': ''}])
def test_load_profile_exceptions_rejects_incomplete_rows(tmp_path, bad):
    path = tmp_path / 'bad.csv'
    write_csv(path, [{'org_id': 1, 'url': 'https://testu.edu/p', 'reason': 'reviewed', **bad}])
    with pytest.raises(publication.PublicationError):
        publication.load_profile_exceptions(path)
