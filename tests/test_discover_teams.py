import json

import pytest

import discover_teams
from roster_publication import PublicationError

HOME = "https://athletics.test"


def ncaa_row(org_id, name="Example College", **extra):
    return {"orgId": org_id, "nameOfficial": name, "division": 3, "deactive": "N",
            "academicYear": 2027, "athleticWebUrl": "www.athletics.test/", **extra}


def team(team_id=1, school_id=10, url="https://dead.test/sports/womens-lacrosse"):
    return {"ncaa_id": team_id, "school_id": school_id, "team": "Example",
            "division": "III", "url": url}


DIRECTORY = {10: {"school_id": 10, "school": "Example College", "athletics_url": HOME}}


class FakeFetcher:
    def __init__(self, pages):
        self.pages = pages
        self.requested = []

    def fetch_many(self, items, wait_selector=None, **_):
        self.requested += [url for url, _ in items]
        results = []
        for url, _ in items:
            page = self.pages.get(url, (404, ""))
            results.append((page[0], page[1], page[2] if len(page) > 2 else url))
        return results


def resolve(pages, sport="wlax", **kwargs):
    return discover_teams.resolve_teams([team(**kwargs)], DIRECTORY, sport, FakeFetcher(pages))[0]


def test_import_normalizes_and_snapshot_hash_is_checked(tmp_path):
    source, path = tmp_path / "saved.json", tmp_path / "directory.json"
    source.write_text(json.dumps([ncaa_row(10)]), encoding="utf-8")
    discover_teams.import_ncaa_directory("wlax", source, path)
    row = discover_teams.load_directory(path, "wlax")[10]
    assert row["athletics_url"] == "https://www.athletics.test"
    assert row["division"] == "III"
    with pytest.raises(PublicationError, match="not for mlax"):
        discover_teams.load_directory(path, "mlax")
    path.write_text(path.read_text().replace("Example College", "Tampered"), encoding="utf-8")
    with pytest.raises(PublicationError, match="content_sha256"):
        discover_teams.load_directory(path, "wlax")


def test_import_rejects_duplicate_inactive_and_mixed_year_rows():
    with pytest.raises(PublicationError) as error:
        discover_teams.normalize_ncaa_directory([
            ncaa_row(1), ncaa_row(1), ncaa_row(2, deactive="Y"), ncaa_row(3, academicYear=2026),
        ])
    for text in ("duplicate orgId 1", "org_id 2: row is not active", "mixes academic years"):
        assert text in str(error.value)


@pytest.mark.parametrize("slug,expected", [
    ("womens-lacrosse", "wlax"), ("wlax", "wlax"), ("w-lax", "wlax"), ("w-lacros", "wlax"),
    ("mens-lacrosse", "mlax"), ("mlax", "mlax"), ("lacrosse", "neutral"), ("lax", "neutral"),
    ("womens-soccer", None), ("relax", None),
])
def test_slug_gender(slug, expected):
    assert discover_teams.slug_gender(slug) == expected


def test_link_resolution_separates_genders():
    html = """<a href="/sports/mens-lacrosse">Lacrosse</a>
              <a href="/sports/mens-lacrosse/roster">Roster</a>
              <a href="/sports/womens-lacrosse/schedule/2026">Schedule</a>"""
    pages = {HOME: (200, html),
             HOME + "/sports/womens-lacrosse": (200, "<title>x</title>"),
             HOME + "/sports/mens-lacrosse": (200, "<title>x</title>")}
    assert resolve(pages)["url"] == HOME + "/sports/womens-lacrosse"
    assert resolve(pages, "mlax")["url"] == HOME + "/sports/mens-lacrosse"


def test_mens_only_site_is_not_accepted_for_womens():
    html = '<a href="/sports/mens-lacrosse">Lacrosse</a>'
    result = resolve({HOME: (200, html)})
    assert result["status"] == "unresolved"
    assert result["url"] == ""


def test_neutral_slug_needs_a_page_that_is_not_the_other_gender():
    html = '<a href="/sports/lacrosse">Lacrosse</a>'
    page = HOME + "/sports/lacrosse"
    assert resolve({HOME: (200, html), page: (200, "<title>Men's Lacrosse</title>")})["status"] == "unresolved"
    assert resolve({HOME: (200, html), page: (200, "<title>Lacrosse - Example</title>")})["url"] == page


def test_links_follow_home_redirect_and_ignore_other_hosts():
    new = "https://renamed.test"
    html = """<a href="https://tickets.test/sports/womens-lacrosse">Lacrosse</a>
              <a href="/sports/wlax/index">Women's Lacrosse</a>"""
    result = resolve({HOME: (200, html, new + "/landing/index"),
                      new + "/sports/wlax/index": (200, "<title>x</title>")})
    assert result["url"] == new + "/sports/wlax/index"


def test_presto_index_link_is_kept_over_season_links():
    html = """<a href="/sports/wlax/2025-26/schedule">Schedule</a>
              <a href="/sports/wlax/2025-26/roster">Roster</a>
              <a href="/sports/wlax/index">Women's Lacrosse</a>"""
    assert discover_teams.discover_sport_url(HOME, html, "wlax") == (HOME + "/sports/wlax/index", True)


def test_probe_requires_the_page_to_name_the_sport():
    page = HOME + "/sports/womens-lacrosse"
    good = resolve({HOME: (200, ""), page: (200, "<title>Women's Lacrosse</title>")})
    assert (good["status"], good["method"]) == ("resolved", "probe")
    assert resolve({HOME: (200, ""), page: (200, "<title>Page not found</title>")})["status"] == "unresolved"
    redirected = resolve({HOME: (200, ""), page: (200, "<title>Women's Lacrosse</title>", HOME)})
    assert redirected["status"] == "unresolved"


def test_unlisted_school_and_blocked_site_stay_unresolved():
    fetcher = FakeFetcher({HOME: (403, "denied")})
    unlisted, blocked = discover_teams.resolve_teams(
        [team(1, 99), team(2, 10)], DIRECTORY, "wlax", fetcher)
    assert "not in the NCAA directory" in unlisted["detail"]
    assert blocked["detail"] == "athletics site returned HTTP 403"
    assert fetcher.requested == [HOME]


def test_apply_changes_only_resolved_urls(tmp_path):
    path = tmp_path / "teams.csv"
    path.write_bytes(b"team_id,school_name,url\r\n1,\"A, B\",https://dead.test/x\r\n2,C,https://ok.test/x\r\n")
    rows = {1: {"status": "resolved", "old_url": "https://dead.test/x", "url": "https://new.test/y"},
            2: {"status": "unresolved", "old_url": "https://ok.test/x", "url": ""}}
    assert discover_teams.apply_resolutions([path], rows) == 1
    expected = b"team_id,school_name,url\r\n1,\"A, B\",https://new.test/y\r\n2,C,https://ok.test/x\r\n"
    assert path.read_bytes() == expected
    assert discover_teams.apply_resolutions([path], rows) == 0

    rows[2] = {"status": "resolved", "old_url": "https://stale.test/x", "url": "https://z.test/y"}
    with pytest.raises(PublicationError, match="changed since"):
        discover_teams.apply_resolutions([path], rows)
    assert path.read_bytes() == expected
