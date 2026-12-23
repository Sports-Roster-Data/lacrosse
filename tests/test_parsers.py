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


ROSTER_CARD_HTML = """
<html><head><title>2026 Lacrosse Roster</title></head><body>
<div class="roster-card"><h3><a class="roster-card__title-link"
   href="/sports/lacrosse/roster/season/2026/player/ann-one">Ann One</a></h3>
  <strong class="roster-card__jersey-number">#00</strong>
  <div class="roster-player-card-profile-field">
    <span class="roster-player-card-profile-field__value">Freshman</span></div>
  <span class="roster-card__position">ATK</span>
  <span class="roster-card__hometown">Alpharetta, GA</span></div>
<div class="roster-card"><h3><a class="roster-card__title-link"
   href="/sports/lacrosse/roster/season/2026/player/bea-two">Bea Two</a></h3>
  <span class="roster-card__position">Draw / Defense</span>
  <span class="roster-players-cards-item__info-item">5-5</span>
  <span class="roster-players-cards-item__info-item">Hampstead, Md.</span>
  <span class="roster-players-cards-item__info-item">Manchester Valley</span>
  <span class="roster-players-cards-item__info-item">Junior</span></div>
<div class="roster-card"><h3><a class="roster-card__title-link"
   href="/sports/lacrosse/roster/season/2026/staff/coach-joe">Coach Joe</a></h3></div>
</body></html>
"""


def test_wmt_roster_card_layout():
    ann, bea = extract(ROSTER_CARD_HTML)
    assert (ann.name, ann.jersey, ann.position, ann.year, ann.hometown) == \
        ('Ann One', '00', 'F', 'Freshman', 'Alpharetta, GA')
    assert (bea.position, bea.height, bea.year, bea.hometown, bea.high_school) == \
        ('D', '5-5', 'Junior', 'Hampstead, Md.', 'Manchester Valley')


def test_wmt_table_bio_layout():
    def bio(kind, name):
        return f"""<tr><td><div class="roster-table-bio">
          <span class="roster-table-bio__number">4</span>
          <a class="roster-table-bio__title-link"
             href="/sports/wlax/roster/season/2025-26/{kind}/x-{name}">{name}</a>
          <strong class="roster-table-bio__position">Midfield/Draw Specialist</strong>
          <div class="profile-fields-item"><small class="profile-fields-item__label">Hometown</small>
          <span class="profile-fields-item__value">Rockville, Md.</span></div></div></td></tr>"""
    players = extract('<table class="roster-table__table">' + bio('player', 'Kat')
                      + bio('player', 'Mo') + bio('staff', 'Coach') + '</table>')
    assert [(p.name, p.jersey, p.position, p.hometown) for p in players] == \
        [('Kat', '4', 'M', 'Rockville, Md.'), ('Mo', '4', 'M', 'Rockville, Md.')]


def test_completed_season_uses_school_format_and_prior_academic_year(monkeypatch):
    monkeypatch.setattr(ls.URLBuilder, 'season_completed', staticmethod(lambda season: True))
    urls = []

    class NotFound(DummyFetcher):
        def fetch_many(self, items, **kwargs):
            urls.extend(url for url, _referer in items)
            return [(404, '', url) for url, _referer in items]

    scraper = ls.StandardScraper(fetcher=NotFound(), profiles_mode='never')
    scraper.scrape_rosters([{'ncaa_id': 612719, 'school_id': 147, 'team': 'Clemson',
                             'url': 'https://c.test/sports/wlax'}], '2026')
    assert 'https://c.test/sports/wlax/roster/season/2025-26' in urls
    assert urls[-1] == 'https://c.test/sports/wlax/roster/season/2025/?view=table'
    assert not any('2026-27' in url for url in urls)


def test_wmt_profile_fields():
    html = """<div class="profile-fields-item">
      <small class="profile-fields-item__label">Hometown</small>
      <span class="profile-fields-item__value">Hampton, N.H.</span></div>
      <div class="profile-fields-item">
      <small class="profile-fields-item__label">High School</small>
      <span class="profile-fields-item__value">Winnacunnet</span></div>"""
    row = {'season': '2026', 'class': 'Junior', 'hometown': '', 'high_school': ''}
    assert ls.parse_player_profile(BeautifulSoup(html, 'html.parser'), row)
    assert (row['hometown'], row['high_school'], row['class']) == \
        ('Hampton, N.H.', 'Winnacunnet', 'Junior')


MOD_ROSTER_HTML = """
<html><head><title>2025 Lacrosse Roster - Test U</title></head><body>
<div class="mod-roster"><table>
  <thead><tr>
    <th><button aria-label="sort table using number: column">No.</button></th>
    <th><button aria-label="sort table using last_name: column">Name</button></th>
    <th>Hometown</th><th>High School</th><th>Previous School</th>
  </tr></thead>
  <tbody>
    <tr><td><span class="label">No.:</span> 1</td>
      <th class="name"><a href="/sports/wlax/2024-25/bios/doe_jane">Jane Doe</a></th>
      <td><span class="label">Hometown:</span> Darien, CT</td>
      <td><span class="label">High School:</span> Darien</td>
      <td><span class="label">Previous School:</span> Northwestern</td></tr>
    <tr><td><span class="label">No.:</span> 2</td>
      <th class="name"><a href="/sports/wlax/2024-25/bios/two_jane">Jane Two</a></th>
      <td><span class="label">Hometown:</span> /</td>
      <td><span class="label">High School:</span></td>
      <td><span class="label">Previous School:</span></td></tr>
  </tbody>
</table></div></body></html>
"""


def test_mod_roster_school_columns_and_empty_hometown():
    result = make_scraper()._parse_roster_result(
        {'ncaa_id': 101, 'team': 'Test U', 'url': TEAM['base_url'], 'school_id': 0},
        '2025', 'I', 200, MOD_ROSTER_HTML, TEAM['base_url'], TEAM['base_url'],
    )
    first, second = result.players
    assert (first.hometown, first.high_school, first.previous_school) == (
        'Darien, CT', 'Darien', 'Northwestern')
    assert (second.hometown, second.high_school, second.previous_school) == ('', '', '')


def _list_card(name, schools):
    slug = name.lower().replace(' ', '-')
    return f"""<li class="sidearm-list-card-item">
      <a class="sidearm-roster-player-name" href="/sports/womens-lacrosse/roster/{slug}/1">{name}</a>
      <div class="sidearm-roster-details-hometown-schools">{schools}</div></li>"""


def test_list_card_keeps_hometown_and_schools_apart():
    html = '<ul>' + _list_card('Jane Doe', """
        <span class="sidearm-roster-player-hometown">Prosper, Texas</span>
        <span class="sidearm-roster-player-highschool">Prosper</span>""") + _list_card('Jane Two', """
        <span class="sidearm-roster-player-hometown">Syracuse, NY</span>
        <span class="sidearm-roster-player-previous-school">Central Connecticut</span>""") + \
        _list_card('Jane Three', 'Darien, CT / Darien') + '</ul>'
    players = make_scraper()._extract_players_from_card_items(
        BeautifulSoup(html, 'html.parser'), 101, 'Test U', '2025', 'I', TEAM['base_url'])
    assert [(p.hometown, p.high_school, p.previous_school) for p in players] == [
        ('Prosper, Texas', 'Prosper', ''),
        ('Syracuse, NY', '', 'Central Connecticut'),
        ('Darien, CT', 'Darien', ''),
    ]


@pytest.mark.parametrize('label, value, expected', [
    ('Highschool:', 'North Babylon', ('North Babylon', '')),
    ('Prev School:', 'Conestoga High School', ('Conestoga High School', '')),
    ('Prev School:', 'Drexel', ('', 'Drexel')),
])
def test_profile_school_label_variants(label, value, expected):
    row = {'season': '2026', 'class': '', 'high_school': '', 'previous_school': ''}
    html = f'<dl><dt>{label}</dt><dd>{value}</dd></dl>'
    assert ls.parse_player_profile(BeautifulSoup(html, 'html.parser'), row)
    assert (row['high_school'], row['previous_school']) == expected


def test_list_card_keeps_class_height_and_major_apart():
    html = """<ul><li class="sidearm-list-card-item">
      <a class="sidearm-roster-player-name" href="/roster/jane-doe/1">Jane Doe</a>
      <div class="sidearm-roster-details-height-weight-year-custom">
        <span class="sidearm-roster-player-height">5'7"</span>
        <span class="sidearm-roster-player-academic-year">Jr.</span>
        <span class="sidearm-roster-player-player-major">Biology</span></div></li></ul>"""
    player, = make_scraper()._extract_players_from_card_items(
        BeautifulSoup(html, 'html.parser'), 101, 'Test U', '2025', 'I', TEAM['base_url'])
    assert (player.height, player.year, player.major) == ("5'7\"", 'Junior', 'Biology')


@pytest.mark.parametrize('header', ['No.', '#', 'Number'])
def test_minor_column_is_not_the_jersey_number(header):
    html = f"""<html><head><title>2025 Women's Lacrosse Roster - Test U</title></head><body>
      <table class="sidearm-table"><thead><tr><th>{header}</th><th>Full Name</th><th>Yr.</th>
      <th>Pos.</th><th>Major (Minor)</th></tr></thead><tbody><tr><td>1</td>
      <td><a href="/sports/womens-lacrosse/roster/jane-doe/1">Jane Doe</a></td><td>Fr.</td>
      <td>A</td><td>Nursing</td></tr></tbody></table></body></html>"""
    result = make_scraper()._parse_roster_result(
        {'ncaa_id': 101, 'team': 'Test U', 'url': TEAM['base_url'], 'school_id': 0},
        '2025', 'I', 200, html, TEAM['base_url'], TEAM['base_url'])
    assert [(p.name, p.jersey) for p in result.players] == [('Jane Doe', '1')]


def _table_page(head, row):
    return ('<html><head><title>2025 Lacrosse Roster - Test U</title></head><body>'
            f'<table><thead><tr>{head}</tr></thead><tbody><tr>{row}</tr></tbody></table></body></html>')


def test_data_field_number_sign_and_major_columns():
    labels = ['#', 'Name', 'Year', 'Hometown/High School', 'Major']
    cells = ['1', '<a href="/sports/wlax/2024-25/bios/doe_jane">Jane Doe</a>', 'Fr.',
             'Plymouth, MA / Plymouth South', '<span class="label">Major:</span> Biology']
    html = _table_page(''.join(f'<th data-field-label="{x}">{x}</th>' for x in labels),
                          ''.join(f'<td data-field="f{i}">{x}</td>' for i, x in enumerate(cells)))
    player, = make_scraper()._extract_players_from_data_field_table(
        BeautifulSoup(html, 'html.parser'), 101, 'Test U', '2025', 'I', TEAM['base_url'])
    assert (player.jersey, player.year, player.major) == ('1', 'Freshman', 'Biology')


def test_mod_roster_cl_header_is_the_class():
    html = _table_page('<th>No.</th><th>Name</th><th>Cl.</th><th>Hometown/High School</th>',
                          '<td>2</td><th><a href="/sports/wlax/2024-25/bios/doe_jane">Jane Doe</a></th>'
                          '<td><span class="label">Cl.:</span> Jr.</td><td>York, Pa. / Central York</td>')
    html = html.replace('<table>', '<div class="mod-roster"><div class="roster"><table>').replace(
        '</table>', '</table></div></div>')
    player, = make_scraper()._extract_players_from_generic_roster_table(
        BeautifulSoup(html, 'html.parser'), 101, 'Test U', '2025', 'I', TEAM['base_url'])
    assert player.year == 'Junior'


def test_table_school_label_is_not_part_of_the_school():
    html = _table_page('<th>No.</th><th>Name</th><th>Yr.</th><th>Pos.</th><th>Hometown</th><th>High School/Previous School</th>',
                          '<td>2</td><td><a href="/sports/wlax/2024-25/bios/doe_jane">Jane Doe</a></td><td>Jr.</td><td>D</td>'
                          '<td>Saraland, Alabama</td><td><span class="label">High School/Previous School:</span> Saraland HS</td>')
    player, = make_scraper()._extract_players_from_table(
        BeautifulSoup(html, 'html.parser'), 101, 'Test U', '2025', 'I', TEAM['base_url'])
    assert player.high_school == 'Saraland HS'
