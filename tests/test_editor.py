"""Corrections log round-trip and the editor's season resolution."""

import json
from pathlib import Path

import roster_publication as PUBLICATION

import pytest


@pytest.fixture()
def season_key():
    return "wlax-2025"


def build_editor_repo(tmp_path: Path) -> Path:
    """A minimal repo layout the editor can open (wlax-2025)."""
    root = tmp_path
    (root / "data" / "raw" / "teams").mkdir(parents=True, exist_ok=True)
    (root / "data" / "raw" / "csv").mkdir(parents=True, exist_ok=True)
    (root / "teams").mkdir(parents=True, exist_ok=True)
    (root / "corrections").mkdir(parents=True, exist_ok=True)
    (root / "data" / "raw" / "csv" / "rosters_wlax_2025.csv").write_text(
        "team,season,division,name,jersey,position,height,major,hometown,"
        "high_school,previous_school,url,class,ncaa_id\n")
    (root / "teams" / "2025_I_teams_with_urls.csv").write_text(
        "season,ncaa_division,ncaa_division_formatted,team_conference_name,"
        "team_id,school_name,sport_id,school_id,url\n"
        "2025,1,I,T,1001,Test U,WLA,300,https://t.edu/x\n")
    cache = {
        "schema_version": PUBLICATION.SCHEMA_VERSION, "sport": "wlax", "season": "2025", "division": "I",
        "fetched_at": "2025-08-01T00:00:00+00:00", "requested_url": "https://t.edu/x",
        "source_url": "https://t.edu/x", "roster_url": "", "fetcher": "BrowserFetcher",
        "season_verification": "matched", "platform": "sidearm", "team": "Test U",
        "ncaa_id": 1001, "school_id": 300, "url": "https://t.edu/x", "status": "ok",
        "detail": "", "player_count": 1,
        "players": [{
            "team": "Test U", "season": "2025", "division": "I", "name": "P One",
            "jersey": "7", "position": "M", "height": "", "major": "",
            "hometown": "Wrong", "high_school": "", "previous_school": "",
            "url": "", "class": "Junior", "ncaa_id": 1001,
        }],
    }
    (root / "data" / "raw" / "teams" / "wlax_1001_2025.json").write_text(
        json.dumps(cache), encoding="utf-8")
    return root


def test_available_seasons_and_manifest_resolution(tmp_path):
    import app as editor_app

    root = build_editor_repo(tmp_path)
    assert editor_app.available_seasons(root) == ["wlax-2025"]
    season = editor_app.Season("wlax", "2025", root)
    assert season.teams_csv.endswith("2025_I_teams_with_urls.csv")
    with pytest.raises(editor_app.EditorError):
        editor_app.Season("mlax", "2025", root)   # no men's data here


def test_corrections_survive_rebuild_log_roundtrip(tmp_path):
    import app as editor_app

    root = build_editor_repo(tmp_path)
    season = editor_app.Season("wlax", "2025", root)
    entry = {
        "season": "2025", "ncaa_id": "1001", "team": "Test U", "name": "P One",
        "jersey": "7", "action": "set", "column": "hometown",
        "old_value": "Wrong", "new_value": "Right", "batch_id": "b1",
        "note": "fix hometown", "edited_at": "2025-09-01T00:00:00",
    }
    report = season.save([entry])
    assert report["stale"] == [] and report["unmatched"] == []
    log = season.log
    assert log.exists()
    assert "hometown" in json.dumps(entry)
    snapshot = season.load(entry and season.entries())
    assert snapshot.players[0]["hometown"] == "Right"
    assert snapshot.scraped_players[0]["hometown"] == "Wrong"


def test_editor_api_rows_roundtrip(tmp_path):
    import app as editor_app

    root = build_editor_repo(tmp_path)
    editor_app.app.config["ROOT"] = root
    editor_app.app.config["DEFAULT_SEASON"] = "wlax-2025"
    client = editor_app.app.test_client()
    assert client.get("/").status_code == 200
    seasons = client.get("/api/seasons").get_json()
    assert seasons["default"] == "wlax-2025"
    rows = client.get("/api/rows?season=wlax-2025").get_json()
    assert rows["columns"][0] == "team"
    assert len(rows["rows"]) == 1
    row = rows["rows"][0]
    assert row["hometown"] == "Wrong"

    save = client.post("/api/corrections?season=wlax-2025", json={
        "note": "fix hometown",
        "changes": [{"key": row["_key"], "action": "set", "column": "hometown",
                     "new_value": "Right"}],
    })
    assert save.status_code == 200, save.get_json()
    assert save.get_json()["saved"] == 1

    rows2 = client.get("/api/rows?season=wlax-2025").get_json()
    assert rows2["rows"][0]["hometown"] == "Right"
    assert rows2["rows"][0]["_corrected"] == ["hometown"]

    # Undo the batch; the scraped value returns
    undo = client.delete(
        f"/api/batches/{save.get_json()['batch_id']}?season=wlax-2025", json={})
    assert undo.status_code == 200
    rows3 = client.get("/api/rows?season=wlax-2025").get_json()
    assert rows3["rows"][0]["hometown"] == "Wrong"
