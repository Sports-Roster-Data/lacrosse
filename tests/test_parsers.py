"""Layout parsers against trimmed fixture HTML; never touches the network."""

import pytest
from bs4 import BeautifulSoup

import lacrosse_scraper as ls


TEAM = dict(team_id=101, team='Test U', season='2025', division='I',
            base_url='https://testu.edu/sports/lacrosse')


class DummyFetcher:
    def __init__(self, html=''):
        self.html = html
        self.pages_fetched = 0

    def fetch_many(self, items, wait_selector=None, wait_ms=None, concurrency=None):
        return [(200, self.html, url)
                for url, _referer in [(i if isinstance(i, tuple) else (i, None)) for i in items]]

    def close(self):
        pass


def make_scraper(html=''):
    return ls.StandardScraper(fetcher=DummyFetcher(html), profiles_mode='never')


def extract(html):
    scraper = make_scraper()
    return scraper._extract_players(
        BeautifulSoup(html, 'html.parser'), TEAM['team_id'], TEAM['team'],
        TEAM['season'], TEAM['division'], TEAM['base_url'],
    )


CLASSIC_HTML = """
<html><head><title>2025 Lacrosse Roster - Test U</title></head><body>
<ul>
  <li class="sidearm-roster-player">
    <span class="sidearm-roster-player-jersey-number">7</span>
    <h3><a href="/sports/lacrosse/roster/jane-doe/42">Jane Doe</a></h3>
    <div class="sidearm-roster-player-position">
      <span class="sidearm-roster-player-position-long-short">MIDFIELDER</span></div>
    <span class="sidearm-roster-player-height">5-9</span>
    <span class="sidearm-roster-player-academic-year">So.</span>
    <span class="sidearm-roster-player-hometown">Darien, CT / Darien HS</span>
    <span class="sidearm-roster-player-previous-school">Northwestern</span>
  </li>
  <li class="sidearm-roster-player">
    <span class="sidearm-roster-player-jersey-number">1</span>
    <h3><a href="/sports/lacrosse/roster/jane-two/41">Jane Two</a></h3>
  </li>
</ul>
</body></html>
"""


def test_classic_sidearm_layout():
    players = extract(CLASSIC_HTML)
    assert len(players) == 2
    player = players[0]
    assert player.name == 'Jane Doe'
    assert player.jersey == '7'
    assert player.position == 'M'
    assert player.height == '5-9'
    assert player.year == 'Sophomore'
    assert player.hometown == 'Darien, CT / Darien HS'
    assert player.high_school == ''
    assert player.previous_school == 'Northwestern'
    assert player.url == 'https://testu.edu/sports/lacrosse/roster/jane-doe/42'
    as_dict = player.to_dict()
    assert as_dict['class'] == 'Sophomore'
    assert as_dict['ncaa_id'] == 101
    # Second entry: only name/jersey/url populated
    assert players[1].name == 'Jane Two'
    assert players[1].year == ''


LIST_ITEM_HTML = """
<html><body><ul>
 <li class="sidearm-roster-list-item">
   <div class="sidearm-roster-list-item-link"></div>
   <div class="sidearm-roster-list-item-photo-number"><span>11</span></div>
   <div class="sidearm-roster-list-item-name"><a href="/roster/sam-smith/9">Sam Smith</a></div>
   <span class="sidearm-roster-list-item-position">A</span>
   <span class="sidearm-roster-list-item-height">5'10"</span>
   <span class="sidearm-roster-list-item-year">Jr.</span>
   <div class="sidearm-roster-list-item-hometown">Rye, NY</div>
   <span class="sidearm-roster-list-item-highschool">Rye Country Day School</span>
   <span class="sidearm-roster-list-item-previous-school">Colgate</span>
 </li>
</ul></body></html>
"""


def test_sidearm_list_item_layout():
    players = extract(LIST_ITEM_HTML)
    assert len(players) == 1
    player = players[0]
    assert player.name == 'Sam Smith'
    assert player.jersey == '11'
    assert player.position == 'F'  # women's legacy mode normalizes A -> F
    assert player.height == "5'10\""
    assert player.year == 'Junior'
    assert player.hometown == 'Rye, NY'
    assert player.high_school == 'Rye Country Day School'
    assert player.previous_school == 'Colgate'
    assert player.url == 'https://testu.edu/roster/sam-smith/9'


PRESTO_HTML = """
<html><body><table>
 <tr><td data-label="Name"><a href="/bios/henry-lax/33">Henry Lax</a></td>
     <td data-label="No.">33</td>
     <td data-label="Pos">MID</td><td data-label="Year">Freshman</td>
     <td data-label="HT">6-1</td></tr>
 <tr><td data-label="Name"><a href="/bios/al-abe/7">Al Abe</a></td>
     <td data-label="No.">7</td>
     <td data-label="Hometown/High School">Baltimore, MD / Gilman School</td></tr>
</table></body></html>
"""


def test_presto_table_layout():
    players = extract(PRESTO_HTML)
    assert len(players) == 2
    player = players[0]
    assert player.name == 'Henry Lax'
    assert player.jersey == '33'
    assert player.position == 'M'
    assert player.year == 'Freshman'
    assert player.height == '6-1'
    assert player.url == 'https://testu.edu/bios/henry-lax/33'
    second = players[1]
    assert second.hometown == 'Baltimore, MD'
    assert second.high_school == 'Gilman School'


def test_dispatch_order_prefers_marked_layouts():
    # Classic markup present beats everything else
    classic = extract(CLASSIC_HTML)
    assert classic and classic[0].name == 'Jane Doe'
    # list-item markup routes to the list-item parser
    assert extract(LIST_ITEM_HTML)[0].name == 'Sam Smith'
    # PrestoSports data-label cells route to the presto parser
    assert extract(PRESTO_HTML)[0].name == 'Henry Lax'


def test_pipeline_excludes_staff_profile_rows():
    # Coaches sit in the same modern card/list markup but link to /staff/
    # pages; they must never be published as players.
    html = """
    <html><body>
      <div class="roster-card-item">
        <span class="roster-card-item__jersey-number">#9</span>
        <h3 class="roster-card-item__title"><a class="roster-card-item__title-link"
           href="/sports/lacrosse/roster/staff/coach-joe/99">Coach Joe</a></h3>
      </div>
      <div class="roster-card-item">
        <span class="roster-card-item__jersey-number">#7</span>
        <h3 class="roster-card-item__title"><a class="roster-card-item__title-link"
           href="/sports/lacrosse/roster/al-player/77">Al Player</a></h3>
        <div class="roster-card-item__position">A</div>
      </div>
    </body></html>
    """
    players = extract(html)
    assert [p.name for p in players] == ['Al Player']


@pytest.mark.parametrize('section', ['staff', 'coaches'])
def test_roster_result_drops_staff_and_coach_profiles(section):
    html = CLASSIC_HTML.replace('</ul>', f"""
      <li class="sidearm-roster-player">
        <h3><a href="/sports/lacrosse/roster/{section}/coach-joe/99">Coach Joe</a></h3>
      </li></ul>""", 1)
    assert 'Coach Joe' in [p.name for p in extract(html)]
    result = make_scraper()._parse_roster_result(
        {'team': 'Test U', 'ncaa_id': 1, 'url': 'https://t.test/sports/lacrosse'},
        '2025', 'I', 200, html, '', 'https://t.test/sports/lacrosse/roster/2025')
    names = [p.name for p in result.players]
    assert 'Jane Doe' in names and 'Coach Joe' not in names


def test_season_mismatch_reported_by_verifier():
    soup = BeautifulSoup("""<html><head><title>2026 Roster - Test U</title></head>
    <body><h1>2026 Lacrosse Roster</h1></body></html>""", 'html.parser')
    assert ls.SeasonVerifier.classify(soup, '2025') == 'mismatch'
    assert ls.SeasonVerifier.classify(soup, '2026') == 'matched'
    soup_unknown = BeautifulSoup('<html><head><title>Team Home</title></head><body></body></html>',
                                 'html.parser')
    assert ls.SeasonVerifier.classify(soup_unknown, '2025') == 'unknown'


def positions():
    return None


def test_pipeline_splits_combined_hometown():
    scraper = make_scraper()
    result = scraper._parse_roster_result(
        {'ncaa_id': 101, 'team': 'Test U', 'url': TEAM['base_url'], 'school_id': 0},
        '2025', 'I', 200, CLASSIC_HTML, TEAM['base_url'], TEAM['base_url'],
    )
    assert result.status == 'ok'
    player = result.players[0]
    assert player.hometown == 'Darien, CT'
    assert player.high_school == 'Darien HS'
    assert player.previous_school == 'Northwestern'
    assert result.season_verification == 'matched'  # fixture title names the season


def test_pipeline_rejects_wrong_season():
    scraper = make_scraper()
    result = scraper._parse_roster_result(
        {'ncaa_id': 101, 'team': 'Test U', 'url': TEAM['base_url'], 'school_id': 0},
        '2024', 'I', 200, CLASSIC_HTML, TEAM['base_url'], TEAM['base_url'],
    )
    # Title says 2025; a 2024 request must fail rather than save the wrong season
    assert result.status == 'season_mismatch'


def test_parser_to_player_columns_roundtrip():
    players = extract(CLASSIC_HTML)
    row = players[0].to_dict()
    expected_keys = ls.FieldExtractors and [
        'team', 'season', 'division', 'name', 'jersey', 'position', 'height',
        'major', 'hometown', 'high_school', 'previous_school', 'url', 'class',
        'ncaa_id',
    ]
    assert list(row.keys()) == expected_keys
