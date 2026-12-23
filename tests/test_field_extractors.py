"""FieldExtractors: per-sport position modes, labels, and normalization."""

import pytest

import lacrosse_scraper as ls


@pytest.fixture()
def wlax():
    ls.set_position_mode('wlax')
    return ls.FieldExtractors


def test_wlax_positions(wlax):
    cases = {
        'Goalkeeper': 'GK', 'GK': 'GK', 'Goalie': 'GK',
        'Defense': 'D', 'DEFENDER': 'D', 'Back': 'D', 'DEF': 'D',
        'Midfielder': 'M', 'MIDFIELD': 'M', 'M': 'M',
        'Forward': 'F', 'A': 'F', 'Attack': 'F', 'ATK': 'F', 'ST': 'F', 'Winger': 'F',
    }
    for text, expected in cases.items():
        assert wlax.extract_position(text) == expected, text


def test_mlax_positions():
    ls.set_position_mode('mlax')
    extract = ls.FieldExtractors.extract_position
    cases = {
        'Goalkeeper': 'G', 'GOALIE': 'G', 'G': 'G', 'GK': 'G',
        'Defense': 'D', 'DEFENDER': 'D', 'DEF': 'D',
        'Midfielder': 'M', 'MIDFIELD': 'M', 'M': 'M',
        'Attack': 'A', 'ATTACKER': 'A', 'A': 'A', 'ATK': 'A',
        'LSM': 'LSM', 'Long Stick Midfielder': 'LSM',
        'SSDM': 'SSDM', 'Short Stick Defensive Midfielder': 'SSDM',
        'FO': 'FO', 'FOGO': 'FO', 'Faceoff': 'FO',
    }
    for text, expected in cases.items():
        assert extract(text) == expected, text


def test_empty_position(wlax):
    assert wlax.extract_position('') == ''
    assert wlax.extract_position('   ') == ''


def test_jersey_number(wlax):
    assert wlax.extract_jersey_number('#14') == '14'
    assert wlax.extract_jersey_number('Jersey Number: 22') == '22'
    assert wlax.extract_jersey_number('7') == '7'
    assert wlax.extract_jersey_number('') == ''


def test_height(wlax):
    assert wlax.extract_height("5'10\"") == "5'10\""
    assert wlax.extract_height('5-11') == '5-11'
    assert wlax.extract_height("5'10\"") == "5'10\""
    assert wlax.extract_height("5'10\" / 1.78m") == "5'10\" / 1.78m"
    assert wlax.extract_height('1.75m') == '1.75m'
    # A season range must never be read as a height
    assert wlax.extract_height('2024-25') == ''


def test_normalize_academic_year(wlax):
    assert wlax.normalize_academic_year('Fr.') == 'Freshman'
    assert wlax.normalize_academic_year('SR') == 'Senior'
    assert wlax.normalize_academic_year('R-So') == 'Redshirt Sophomore'
    assert wlax.normalize_academic_year('4th Year') == 'Senior'
    assert wlax.normalize_academic_year('Class: Sr') == 'Senior'
    assert wlax.normalize_academic_year('') == ''
    assert wlax.normalize_academic_year('Unknown word') == 'Unknown word'


def test_parse_hometown_school(wlax):
    assert wlax.parse_hometown_school('Baltimore, MD / Gilman School') == {
        'hometown': 'Baltimore, MD', 'high_school': 'Gilman School',
        'previous_school': '',
    }
    assert wlax.parse_hometown_school('Toronto, ON / High school / Liberty University') == {
        'hometown': 'Toronto, ON', 'high_school': 'High school',
        'previous_school': 'Liberty University',
    }
    parsed = wlax.parse_hometown_school('Lynbrook, NY / University of Maryland')
    assert parsed['previous_school'] == 'University of Maryland'


def test_extract_hometown_parts(wlax):
    assert wlax.extract_hometown_parts('Darien, CT / Darien HS') == ('Darien, CT', 'Darien HS')
    assert wlax.extract_hometown_parts('Rye, NY (Keio Academy)') == ('Rye, NY', 'Keio Academy')
    assert wlax.extract_hometown_parts('Only town') == ('Only town', '')


def test_match_bio_label(wlax):
    match = wlax.match_bio_label
    assert match('Hometown') == 'hometown'
    assert match('Hometown / High School') == 'hometown'
    assert match('Previous School') == 'previous_school'
    assert match('Last School') == 'previous_school'
    assert match('High School') == 'high_school'
    assert match('Position') == 'position'
    assert match('HT') == 'height'
    assert match('Weight') is None
    assert match('Class') == 'year'
    assert match('Eligibility') == 'year'
    assert match('Major') == 'major'
    assert match('Jersey Number') is None


def test_apply_bio_field_only_fills_empty(wlax):
    player = ls.Player(team_id=1, team='T', season='2025', name='P')
    assert wlax.apply_bio_field(player, 'Hometown', 'Darien, CT / Darien HS')
    assert player.hometown == 'Darien, CT'
    assert player.high_school == 'Darien HS'
    # Already filled: no overwrite
    assert not wlax.apply_bio_field(player, 'Hometown', 'Elsewhere')
    assert player.hometown == 'Darien, CT'
    assert not wlax.apply_bio_field(player, 'Position', 'Unknown junk')
    assert not wlax.apply_bio_field(player, 'Not A Field', 'Value')


def test_apply_bio_field_dedupe_school(wlax):
    row = {'high_school': '', 'previous_school': 'Cohasset HS'}
    assert wlax.apply_bio_field(row, 'High School', 'Cohasset HS')
    assert row['previous_school'] == ''


def test_reclassify_high_school_from_previous(wlax):
    player = ls.Player(team_id=1, team='T', season='2025', name='P',
                       previous_school='Twin Valley HS / Liberty University')
    assert wlax.reclassify_high_school_from_previous(player)
    assert player.high_school == 'Twin Valley HS'
    assert player.previous_school == 'Liberty University'
    # Ambiguous non-high-school names are left alone
    plain = ls.Player(team_id=1, team='T', season='2025', name='P',
                      previous_school='Liberty University')
    assert not wlax.reclassify_high_school_from_previous(plain)


def test_clean_text_strips_junk(wlax):
    assert wlax.clean_text('  Name   Full Bio ') == 'Name'
    assert wlax.clean_text('Hometown: Boston, MA') == 'Boston, MA'
    assert wlax.clean_text('') == ''


@pytest.mark.parametrize('high_school, previous_school, kept', [
    ('Geneva', 'Geneva HS', ''),
    ('Penn Yan', 'Penn Yan Academy', ''),
    ('Boston College High School', 'Boston College', 'Boston College'),
    ('Geneva', 'Hobart', 'Hobart'),
])
def test_dedupe_school_fields_ignores_high_school_suffix(high_school, previous_school, kept):
    row = {'high_school': high_school, 'previous_school': previous_school}
    ls.FieldExtractors.dedupe_school_fields(row)
    assert row['previous_school'] == kept


def test_yr_suffix_is_a_class():
    normalize = ls.FieldExtractors.normalize_academic_year
    assert [normalize(v) for v in ('1st YR', '2nd YR', '3rd yr.', '4th Year')] == [
        'Freshman', 'Sophomore', 'Junior', 'Senior']
