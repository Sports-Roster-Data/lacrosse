"""Profile backfill: identities, resume states, and cached field fills."""

import json
from pathlib import Path

import pytest

import lacrosse_scraper as ls
import roster_publication as PUBLICATION
import backfill_profile_details as backfill
from backfill_profile_details import ProfileBackfiller, field_counts


PROFILE_HTML = """
<html><body>
<div class="sidearm-roster-player-bio">
  <div class="sidearm-roster-player-bio-item">
    <span class="sidearm-roster-player-bio-label">Hometown</span>
    <span class="sidearm-roster-player-bio-value">Darien, CT / Darien HS</span>
  </div>
  <div class="sidearm-roster-player-bio-item">
    <span class="sidearm-roster-player-bio-label">Previous School</span>
    <span class="sidearm-roster-player-bio-value">Liberty University</span>
  </div>
</div>
</body></html>
"""


class FakeFetcher:
    def __init__(self):
        self.pages_fetched = 0

    def fetch_many(self, items, wait_selector=None, wait_ms=None, concurrency=None):
        return [(200, PROFILE_HTML, url) for url, _referer in
                [(i if isinstance(i, tuple) else (i, None)) for i in items]]

    def close(self):
        pass


def build_dataset(tmp_path, players):
    """One team cache plus its manifest; returns (raw_dir, cache_path, manifest)."""
    raw_dir = tmp_path
    (raw_dir / "teams").mkdir(parents=True, exist_ok=True)
    (raw_dir / "reports").mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": PUBLICATION.SCHEMA_VERSION, "sport": "wlax", "season": "2025", "division": "I",
        "fetched_at": "2025-08-01T00:00:00+00:00", "requested_url": "https://t.edu/x",
        "source_url": "https://t.edu/x", "roster_url": "", "fetcher": "BrowserFetcher",
        "season_verification": "matched", "platform": "sidearm", "team": "Test U",
        "ncaa_id": 1001, "school_id": 300, "url": "https://t.edu/x", "status": "ok",
        "detail": "", "player_count": len(players), "players": players,
    }
    cache_path = raw_dir / "teams" / "wlax_1001_2025.json"
    cache_path.write_text(json.dumps(payload), encoding="utf-8")
    manifest = raw_dir / "teams.csv"
    manifest.write_text(
        "season,ncaa_division,ncaa_division_formatted,team_conference_name,"
        "team_id,school_name,sport_id,school_id,url\n"
        "2025,1,I,T,1001,Test U,WLA,300,https://t.edu/x\n"
    )
    return raw_dir, cache_path, manifest


def run_backfiller(raw_dir, manifest, monkeypatch, **kwargs):
    monkeypatch.setattr(backfill, "build_fetcher", lambda mode, **kw: FakeFetcher())
    backfiller = ProfileBackfiller(Path(raw_dir), "2025", sport="wlax",
                                   teams_csv=str(manifest), **kwargs)
    return backfiller.run()


def base_player(**overrides):
    row = {
        "team": "Test U", "season": "2025", "division": "I", "name": "P One",
        "jersey": "7", "position": "M", "height": "", "major": "",
        "hometown": "", "high_school": "", "previous_school": "",
        "url": "https://t.edu/roster/p-one/7", "class": "Junior", "ncaa_id": 1001,
    }
    row.update(overrides)
    return row


def test_backfill_fills_blank_fields(tmp_path, monkeypatch):
    raw_dir, cache_path, manifest = build_dataset(tmp_path, [base_player()])
    report = run_backfiller(raw_dir, manifest, monkeypatch)
    assert report["summary"]["updated"] == 1
    payload = json.loads(cache_path.read_text())
    player = payload["players"][0]
    assert player["hometown"] == "Darien, CT"
    assert player["high_school"] == "Darien HS"
    assert player["previous_school"] == "Liberty University"
    ids = list(report["player_results"])
    assert ids and ":url:" in ids[0]
    # Second run is a no-op (values now filled -> not_needed)
    report2 = run_backfiller(raw_dir, manifest, monkeypatch)
    assert report2["summary"]["not_needed"] == 1
    assert report2["summary"]["updated"] == 0


def test_backfill_no_values_state(tmp_path, monkeypatch):
    empty_html = "<html><body>No bio here</body></html>"
    monkeypatch.setattr(
        backfill, "build_fetcher",
        lambda mode, **kw: type("F", (), {
            "fetch_many": lambda self, items, **kw2: [(200, empty_html, url) for url, _ in
                [(i if isinstance(i, tuple) else (i, None)) for i in items]],
            "close": lambda self: None,
        })(),
    )
    raw_dir, _cache_path, manifest = build_dataset(tmp_path, [base_player()])
    report = backfill.ProfileBackfiller(
        Path(raw_dir), "2025", sport="wlax", teams_csv=str(manifest)
    ).run()
    assert report["summary"]["no_values"] == 1


def test_normalize_only_repairs_cached_fields(tmp_path, monkeypatch):
    raw_dir, cache_path, manifest = build_dataset(
        tmp_path, [base_player(previous_school="Darien HS", hometown="Darien, CT")])
    report = backfill.ProfileBackfiller(
        Path(raw_dir), "2025", sport="wlax", teams_csv=str(manifest)
    ).run(normalize_only=True)
    payload = json.loads(cache_path.read_text())
    assert payload["players"][0]["previous_school"] == ""
    assert payload["players"][0]["high_school"] == "Darien HS"
    # No fetch happens: unvisited players stay pending in the report
    assert report["summary"]["pending"] == 1
    assert report["summary"]["updated"] == 0


def test_field_counts():
    players = [base_player(hometown="X"), base_player()]
    counts = field_counts(players)
    assert counts == {"hometown": 1, "high_school": 2, "previous_school": 2}


def test_retry_field_revisits_only_finished_rows_missing_it(tmp_path, monkeypatch):
    players = [
        base_player(),
        base_player(name="P Two", jersey="8", high_school="Darien HS",
                    url="https://t.edu/roster/p-two/8"),
    ]
    raw_dir, cache_path, manifest = build_dataset(tmp_path, players)
    empty = type("F", (), {
        "fetch_many": lambda self, items, **kw: [(200, "<html></html>", i[0]) for i in items],
        "close": lambda self: None,
    })
    monkeypatch.setattr(backfill, "build_fetcher", lambda mode, **kw: empty())
    first = ProfileBackfiller(Path(raw_dir), "2025", sport="wlax", teams_csv=str(manifest)).run()
    assert first["summary"]["no_values"] == 2

    monkeypatch.setattr(backfill, "build_fetcher", lambda mode, **kw: FakeFetcher())
    second = ProfileBackfiller(
        Path(raw_dir), "2025", sport="wlax", teams_csv=str(manifest)
    ).run(retry_field="high_school")
    assert second["summary"]["updated"] == 1
    assert second["summary"]["no_values"] == 1
    saved = json.loads(cache_path.read_text())["players"]
    assert [p["high_school"] for p in saved] == ["Darien HS", "Darien HS"]
    assert saved[1]["previous_school"] == ""
