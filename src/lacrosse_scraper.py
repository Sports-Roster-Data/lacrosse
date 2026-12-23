#!/usr/bin/env python3
"""
NCAA Lacrosse Roster Scraper — one shared implementation for men's and women's.

Entry points are the thin wrappers ``src/wlacrosse_roster_scraper.py`` (women's)
and ``src/mlacrosse_roster_scraper.py`` (men's), which call ``run(sport, ...)``.
Everything sport-specific — position normalization, teams-CSV defaults, output
prefix — is declared in SPORT_CONFIGS below; parsing, fetching, caching and
publication are shared.

Usage:
    uv run src/wlacrosse_roster_scraper.py --season 2025 --division I
    uv run src/mlacrosse_roster_scraper.py --season 2025 --team 593904

Fetching:
    By default roster pages are rendered in a real headless Chromium browser
    (via Playwright) to get past the bot protection used by Sidearm Sports
    sites. Use --fetch requests to fall back to plain HTTP
    (cloudscraper/requests), or --fetch browser to require the browser path.
    One-time browser setup on a new machine: ``uv run playwright install
    chromium``.
"""

import re
import csv
import json
import time
import random
import asyncio
import datetime
import threading
import argparse
import logging
from typing import Any, Dict, List, Optional, Tuple
from dataclasses import dataclass, asdict, field
from pathlib import Path
from urllib.parse import urlparse, urljoin

import requests
from bs4 import BeautifulSoup
import tldextract

from roster_publication import (
    SCHEMA_VERSION as CACHE_SCHEMA_VERSION,
    PublicationError,
    atomic_json_dump,
    load_exceptions,
    load_snapshot,
    load_team_manifest,
    normalize_season,
    publication_stem,
    profile_report_path,
    publish_snapshot,
    utc_now,
)

try:
    import cloudscraper
    CLOUDSCRAPER_AVAILABLE = True
except ImportError:
    CLOUDSCRAPER_AVAILABLE = False

# Repo root, so default paths work regardless of the current working directory
REPO_ROOT = Path(__file__).resolve().parent.parent

# Configure logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

# Lacrosse is a spring sport: season year N is played in the academic year
# (N-1)/N, e.g. season 2025 = "2024-25". The default season is the calendar
# year we are running in (the upcoming spring season).
DEFAULT_SEASON = str(datetime.date.today().year)

DEFAULT_USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
)

# ============================================================================
# SPORT CONFIGURATION
# ============================================================================

# Everything the shared implementation needs to know about each sport. The
# position mode selects which position normalization to apply (women's keeps
# the long-standing legacy mapping, men's the lacrosse-specific one); the
# teams_csv_default callback resolves the manifest CSV from season/division.
SPORT_CONFIGS: Dict[str, Dict[str, Any]] = {
    'wlax': {
        'label': "Women's Lacrosse",
        'position_mode': 'wlax',
        'output_stem_prefix': 'wlax',
    },
    'mlax': {
        'label': "Men's Lacrosse",
        'position_mode': 'mlax',
        'output_stem_prefix': 'mlax',
    },
}


def default_teams_csv(sport: str, season: str, division: str = '') -> str:
    """Resolve the default teams manifest CSV for a sport.

    Women's uses the per-division ``teams/{season}_{division}_teams_with_urls.csv``
    (division defaults to I, matching the original scraper). Men's prefers
    ``teams/{season}_{division}_mens_with_urls.csv`` and otherwise falls back to
    ``teams/{season}_all_mens_lacrosse_with_urls.csv`` (all divisions, filtered
    later by division). Men's must never read ``*_teams_with_urls.csv``, which
    lists women's teams.
    """
    teams_dir = REPO_ROOT / 'teams'
    if sport == 'wlax':
        division = division or 'I'
        path = teams_dir / f'{season}_{division}_teams_with_urls.csv'
        if not path.exists():
            legacy = teams_dir / f'{season}_{division}_teams.csv'
            path = legacy if legacy.exists() else path
        return str(path)

    if sport == 'mlax':
        if division:
            division_path = teams_dir / f'{season}_{division}_mens_with_urls.csv'
            if division_path.exists():
                return str(division_path)
        all_path = teams_dir / f'{season}_all_mens_lacrosse_with_urls.csv'
        if all_path.exists():
            return str(all_path)
        raise FileNotFoundError(
            f"No men's lacrosse teams CSV for season {season}"
            + (f", division {division}" if division else '')
            + " (looked for {season}_{division}_mens_with_urls.csv and "
              "{season}_all_mens_lacrosse_with_urls.csv)"
        )
    raise ValueError(f"Unknown sport {sport!r}; expected 'wlax' or 'mlax'")


# The active position normalization, selected per run by set_position_mode().
# FieldExtractors.extract_position stays a plain static method so the existing
# per-layout parsers can call it exactly as before.
_POSITION_MODE = 'wlax'


def set_position_mode(mode: str) -> None:
    global _POSITION_MODE
    if mode not in ('wlax', 'mlax'):
        raise ValueError(f"Unknown position mode {mode!r}")
    _POSITION_MODE = mode


# ============================================================================
# DATA STRUCTURES
# ============================================================================

@dataclass
class Player:
    """Player data structure for NCAA lacrosse rosters"""
    team_id: int
    team: str
    season: str
    division: str = ""
    player_id: Optional[str] = None
    name: str = ""
    jersey: str = ""
    position: str = ""
    height: str = ""
    year: str = ""  # Academic year (class)
    major: str = ""  # Lacrosse rosters often include major
    hometown: str = ""
    high_school: str = ""
    previous_school: str = ""
    url: str = ""

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for CSV output"""
        d = asdict(self)

        # Clean string fields to remove excessive whitespace/newlines before output
        for k, v in list(d.items()):
            if isinstance(v, str):
                d[k] = FieldExtractors.clean_text(v)

        # Map 'year' field to 'class' for CSV output
        d['class'] = d.pop('year', '')
        # Map team_id to ncaa_id
        d['ncaa_id'] = d.pop('team_id')
        # Remove player_id from CSV output (internal use only)
        d.pop('player_id', None)
        return d


@dataclass
class TeamResult:
    """Outcome of scraping a single team's roster."""
    players: List[Player] = field(default_factory=list)
    status: str = "empty"   # ok | empty | unsupported | http_error | season_* | error
    detail: str = ""
    fetched_at: str = ""
    requested_url: str = ""
    source_url: str = ""
    season_verification: str = "unknown"
    platform: str = ""


# ============================================================================
# FIELD EXTRACTORS
# ============================================================================

class FieldExtractors:
    """Common utilities for extracting player fields from text and HTML"""

    # Canonical bio field name -> the CSV/dict key it maps to (Player attrs match
    # the canonical name except 'year', which is written as 'class' in output).
    _FIELD_TO_DICT_KEY = {'year': 'class'}

    @staticmethod
    def clean_text(text: str) -> str:
        """Clean and normalize text"""
        if not text:
            return ""

        # Remove extra whitespace and normalize
        cleaned = re.sub(r'\s+', ' ', text.strip())

        # Remove common unwanted elements
        cleaned = re.sub(r'\s*(Full Bio|Instagram|Twitter|Opens in a new window).*$', '', cleaned)

        # Strip common labelled prefixes
        cleaned = FieldExtractors.clean_field_labels(cleaned)

        return cleaned

    @staticmethod
    def clean_field_labels(text: str) -> str:
        """
        Remove label prefixes like 'Class:', 'Hometown:', 'High school:', 'Ht.:', 'Pos.:'

        This helps with sites that dump labelled content into table cells or bio blocks.
        """
        if not text:
            return text

        # Common label patterns to strip
        patterns = [
            r'\bClass:\s*', r'\bHometown:\s*', r'\bHigh school:\s*',
            r'\bPrevious College:\s*', r'\bPrevious School:\s*',
            r'\bHt\.?:\s*', r'\bPos\.?:\s*', r'\bMajor:\s*',
            r'^High school:\s*', r'^Hometown:\s*', r'^No\.?:\s*',
        ]

        for p in patterns:
            text = re.sub(p, '', text, flags=re.IGNORECASE).strip()

        return text

    @staticmethod
    def school_value_key(value: str) -> str:
        """Normalize a school value for duplicate comparison."""
        return re.sub(r'\W+', '', FieldExtractors.clean_text(value).casefold(),
                      flags=re.UNICODE)

    @staticmethod
    def school_values_match(first: str, second: str) -> bool:
        first_key = FieldExtractors.school_value_key(first)
        return bool(first_key) and first_key == FieldExtractors.school_value_key(second)

    @staticmethod
    def dedupe_school_fields(store) -> bool:
        """Clear previous_school when it duplicates high_school."""
        is_dict = isinstance(store, dict)
        high_school = ((store.get('high_school') or '') if is_dict
                       else (getattr(store, 'high_school', '') or ''))
        previous_school = ((store.get('previous_school') or '') if is_dict
                           else (getattr(store, 'previous_school', '') or ''))
        # "Geneva" / "Geneva HS" is one school too. Only previous_school loses
        # its suffix: "Boston College High School" / "Boston College" is not.
        bare_previous = re.sub(r'\s+(?:H\.?S\.?|High School|Academy)$', '',
                               previous_school.strip(), flags=re.IGNORECASE)
        if not (FieldExtractors.school_values_match(high_school, previous_school)
                or FieldExtractors.school_values_match(high_school, bare_previous)):
            return False
        if is_dict:
            store['previous_school'] = ''
        else:
            setattr(store, 'previous_school', '')
        return True

    @staticmethod
    def reclassify_high_school_from_previous(store) -> bool:
        """Move an explicitly high-school-like previous_school value.

        Ambiguous bare school names and generic colleges are deliberately left
        alone. Combined values retain the transfer institution in
        previous_school, e.g. ``Twin Valley HS / Liberty``.
        """
        is_dict = isinstance(store, dict)

        def get(field_name: str) -> str:
            return ((store.get(field_name) or '') if is_dict
                    else (getattr(store, field_name, '') or ''))

        def put(field_name: str, value: str) -> None:
            if is_dict:
                store[field_name] = value
            else:
                setattr(store, field_name, value)

        if get('high_school') or not get('previous_school'):
            return False
        value = FieldExtractors.clean_text(get('previous_school'))
        marker = (
            r'(?:\bH\.?S\.?\b|High School|Secondary School|Grammar School|'
            r'Preparatory School|Prep School|Academy|Gymnasium|Lyceum|'
            r'\bSchool(?:\s+of\b|\b))'
        )
        if not re.search(marker, value, re.IGNORECASE):
            return False

        slash = re.match(rf'^(.+?{marker})\s*/\s*(.+)$', value, re.IGNORECASE)
        if slash:
            put('high_school', FieldExtractors.clean_text(slash.group(1)))
            put('previous_school', FieldExtractors.clean_text(slash.group(2)))
            return True

        transfer_suffix = re.match(
            rf'^(.+?{marker})\s+\(((?:UC\s+.+)|(?:.*University.*))\)$',
            value, re.IGNORECASE,
        )
        if transfer_suffix:
            put('high_school', FieldExtractors.clean_text(transfer_suffix.group(1)))
            put('previous_school', FieldExtractors.clean_text(transfer_suffix.group(2)))
            return True

        put('high_school', value)
        put('previous_school', '')
        return True

    @staticmethod
    def extract_jersey_number(text: str) -> str:
        """Extract jersey number from various text patterns"""
        if not text:
            return ''

        patterns = [
            r'Jersey Number[:\s]+(\d+)',
            r'#(\d{1,2})\b',
            r'No\.?[:\s]*(\d{1,2})\b',
            r'\b(\d{1,2})\s+(?=[A-Z])',  # Number followed by capitalized name
            r'^\s*(\d{1,2})\s*$',  # Plain number (1-2 digits)
        ]

        for pattern in patterns:
            match = re.search(pattern, text)
            if match:
                return match.group(1)
        return ''

    @staticmethod
    def extract_height(text: str) -> str:
        """
        Extract height from various formats (imperial and metric)

        Formats supported:
        - 6'2" or 6-2 (imperial)
        - 6'2" / 1.88m (both)
        - 1.88m (metric only)
        """
        if not text:
            return ''

        patterns = [
            r"(\d+['\′]\s*\d+[\"\″']{1,2}(?:\s*/\s*\d+\.\d+m)?)",  # 6'2" or 6'2" / 1.88m
            r"(\d+['\′]\s*\d+[\"\″']{1,2})",  # 6'2"
            r"\b([4-7]['\′\’]\s*\d{1,2})\b",  # 6'2 (no closing inch mark)
            r"^\s*([4-7]['\′])\s*$",  # 5' (whole feet)
            r"\b([4-7]-\d{1,2})\b",  # 6-2 (feet 4-7, avoids matching e.g. 2024-25)
            r"(\d+\.\d+m)",  # 1.88m
            r"Height:\s*([^\,\n]+)",  # Height: label format
        ]

        for pattern in patterns:
            match = re.search(pattern, text)
            if match:
                return match.group(1).strip()
        return ''

    @staticmethod
    def extract_position(text: str) -> str:
        """Extract position from text, normalized per the active sport mode.

        Selected by ``set_position_mode`` (called by the entry-point wrappers):
        women's keeps the long-standing legacy mapping, men's normalizes to
        G/D/M/A plus LSM, SSDM and FO.
        """
        if _POSITION_MODE == 'mlax':
            return FieldExtractors.extract_position_mlax(text)
        return FieldExtractors.extract_position_wlax(text)

    @staticmethod
    def extract_position_wlax(text: str) -> str:
        """
        Extract position from text - WOMEN'S LACROSSE VERSION

        Positions: GK, D, M, F (Goalkeeper, Defense, Midfield, Forward/Attack),
        using the long-established legacy mapping (originally adapted from the
        soccer scraper; women's lacrosse reuses it).
        """
        if not text:
            return ''

        # Clean the text
        text = text.strip()

        # Look for abbreviated position patterns (most common first)
        position_match = re.search(
            r'\b(GK|G|GOALKEEPER|'  # Goalkeeper variations
            r'D|DEF|DF|DEFENDER|B|BACK|CB|LB|RB|LCB|RCB|FB|LWB|RWB|'  # Defender variations (B=Back)
            r'M|MF|MID|MIDFIELDER|CM|CDM|CAM|DM|AM|LM|RM|'  # Midfielder variations
            r'F|FW|FOR|FORWARD|ST|STRIKER|A|ATT|ATK|ATTACKER|W|WING|WINGER|LW|RW)\b',
            text,
            re.IGNORECASE
        )
        if position_match:
            pos = position_match.group(1).upper()

            # Normalize variations to standard positions (GK, D, M, F)
            # Goalkeeper
            if pos in ('GK', 'G', 'GOALKEEPER'):
                return 'GK'
            # Defender (including B for Back)
            elif pos in ('DEF', 'DF', 'DEFENDER', 'B', 'BACK', 'CB', 'LB', 'RB', 'LCB', 'RCB', 'FB', 'LWB', 'RWB'):
                return 'D'
            # Midfielder
            elif pos in ('MID', 'MF', 'MIDFIELDER', 'CM', 'CDM', 'CAM', 'DM', 'AM', 'LM', 'RM'):
                return 'M'
            # Forward
            elif pos in ('FOR', 'FW', 'FORWARD', 'ST', 'STRIKER', 'A', 'ATT', 'ATK', 'ATTACKER', 'W', 'WING', 'WINGER', 'LW', 'RW'):
                return 'F'
            # Return as-is if it's one of the standard forms
            return pos

        # Look for full position names (fallback)
        text_upper = text.upper()
        if 'GOALKEEPER' in text_upper or 'GOALIE' in text_upper or 'KEEPER' in text_upper:
            return 'GK'
        elif 'DEFENDER' in text_upper or 'DEFENCE' in text_upper or 'DEFENSE' in text_upper or 'BACK' in text_upper:
            return 'D'
        elif 'MIDFIELDER' in text_upper or 'MIDFIELD' in text_upper:
            return 'M'
        elif 'FORWARD' in text_upper or 'STRIKER' in text_upper or 'ATTACKER' in text_upper or 'ATTACK' in text_upper:
            return 'F'

        return ''

    @staticmethod
    def extract_position_mlax(text: str) -> str:
        """
        Extract position from text - MEN'S LACROSSE VERSION

        Men's lacrosse positions:
        - G (Goalie/Goalkeeper), D (Defense), M (Midfield), A (Attack)
        - LSM (Long Stick Midfielder), SSDM (Short Stick Defensive Midfielder)
        - FO (Faceoff specialist)
        """
        if not text:
            return ''

        # Clean the text
        text = text.strip()

        # Look for abbreviated position patterns (most specific first)
        # Men's lacrosse specific positions; the spelled-out specialty names
        # must match before the generic MID alternation claims them.
        position_match = re.search(
            r'\b(SSDM|SHORT\s*STICK|LONG\s*STICK|LSM|'  # specialty midfield first
            r'FOGO|FO|'  # Faceoff specialists
            r'GK|G|GOALIE|GOALKEEPER|'  # Goalie variations
            r'DEF|D|DEFENSE|DEFENDER|'  # Defense variations
            r'MID|M|MIDFIELD|MIDFIELDER|'  # Midfield variations
            r'ATT|ATK|A|ATTACK|ATTACKER)\b',  # Attack variations
            text,
            re.IGNORECASE
        )
        if position_match:
            pos = position_match.group(1).upper()
            pos = re.sub(r'\s+', ' ', pos)

            # Normalize variations to standard positions
            # Goalie
            if pos in ('GK', 'G', 'GOALIE', 'GOALKEEPER'):
                return 'G'
            # Defense
            elif pos in ('DEF', 'D', 'DEFENSE', 'DEFENDER'):
                return 'D'
            # Midfield (standard)
            elif pos in ('MID', 'M', 'MIDFIELD', 'MIDFIELDER'):
                return 'M'
            # Attack
            elif pos in ('ATT', 'ATK', 'A', 'ATTACK', 'ATTACKER'):
                return 'A'
            # LSM (Long Stick Midfielder)
            elif pos in ('LSM', 'LONG STICK'):
                return 'LSM'
            # SSDM (Short Stick Defensive Midfielder)
            elif pos in ('SSDM', 'SHORT STICK'):
                return 'SSDM'
            # Faceoff
            elif pos in ('FO', 'FOGO'):
                return 'FO'
            # Return as-is if it's one of the standard forms
            return pos

        # Look for full position names (fallback)
        text_upper = text.upper()
        if 'GOALKEEPER' in text_upper or 'GOALIE' in text_upper:
            return 'G'
        elif 'DEFENSE' in text_upper or 'DEFENDER' in text_upper:
            return 'D'
        elif 'LONG STICK' in text_upper and 'MID' in text_upper:
            return 'LSM'
        elif 'SHORT STICK' in text_upper:
            return 'SSDM'
        elif 'FACEOFF' in text_upper or 'FACE-OFF' in text_upper:
            return 'FO'
        elif 'MIDFIELDER' in text_upper or 'MIDFIELD' in text_upper:
            return 'M'
        elif 'ATTACK' in text_upper or 'ATTACKER' in text_upper:
            return 'A'

        return ''

    @staticmethod
    def normalize_academic_year(year_text: str) -> str:
        """Normalize academic year abbreviations to full forms"""
        if not year_text:
            return ''
        # Some templates render the label inside the value ("Cl.: Sr"), and a
        # position can land in the class column ("Pos.: D").
        if re.match(r'\s*pos(?:ition)?\.?\s*:', year_text, re.IGNORECASE):
            return ''
        year_text = re.sub(r'^\s*(?:class|cl|year|yr)\.?\s*:\s*', '', year_text,
                           flags=re.IGNORECASE)

        year_map = {
            'Fr': 'Freshman', 'Fr.': 'Freshman', 'FR': 'Freshman',
            'So': 'Sophomore', 'So.': 'Sophomore', 'SO': 'Sophomore',
            'Jr': 'Junior', 'Jr.': 'Junior', 'JR': 'Junior',
            'Sr': 'Senior', 'Sr.': 'Senior', 'SR': 'Senior',
            'Gr': 'Graduate', 'Gr.': 'Graduate', 'GR': 'Graduate',
            'R-Fr': 'Redshirt Freshman', 'R-Fr.': 'Redshirt Freshman',
            'R-So': 'Redshirt Sophomore', 'R-So.': 'Redshirt Sophomore',
            'R-Jr': 'Redshirt Junior', 'R-Jr.': 'Redshirt Junior',
            'R-Sr': 'Redshirt Senior', 'R-Sr.': 'Redshirt Senior',
            'Soph': 'Sophomore', 'Grad': 'Graduate',
            'RFr': 'Redshirt Freshman', 'RS Fr': 'Redshirt Freshman',
            'R-Fy': 'Redshirt Freshman', 'Redshirt First-Year': 'Redshirt Freshman',
            'RSo': 'Redshirt Sophomore', 'RS So': 'Redshirt Sophomore',
            'RJr': 'Redshirt Junior', 'RS Jr': 'Redshirt Junior',
            'RSr': 'Redshirt Senior', 'RS Sr': 'Redshirt Senior',
            'Fy': 'Freshman', 'Fy.': 'Freshman', 'First-Year': 'Freshman',
            '1st': 'Freshman', 'First': 'Freshman',
            '2nd': 'Sophomore', 'Second': 'Sophomore',
            '3rd': 'Junior', 'Third': 'Junior',
            '4th': 'Senior', 'Fourth': 'Senior',
            '5th': 'Graduate', 'Fifth': 'Graduate',
        }

        # Exact match first (preserves original behavior)
        if year_text in year_map:
            return year_map[year_text]

        # Case-insensitive match on the abbreviation, tolerating a trailing period
        key = year_text.strip().rstrip('.')
        for k, v in year_map.items():
            if k.rstrip('.').lower() == key.lower():
                return v

        # "4th Year" / "First Year" style: strip a trailing "year" and retry.
        stripped = re.sub(r'\s*(?:years?|yr)\s*$', '', key, flags=re.IGNORECASE).strip()
        if stripped and stripped.lower() != key.lower():
            for k, v in year_map.items():
                if k.rstrip('.').lower() == stripped.lower():
                    return v

        return year_text

    @staticmethod
    def parse_hometown_school(text: str) -> Dict[str, str]:
        """
        Parse hometown and school information from combined text

        Handles:
        - "City, State / High School"
        - "City, Country / High School" (international players)
        - "City, State / High School / Previous College"
        """
        result = {'hometown': '', 'high_school': '', 'previous_school': ''}

        if not text:
            return result

        # Clean the text
        text = re.sub(r'\s*(Instagram|Twitter|Opens in a new window).*$', '', text)
        text = re.sub(r'\s+', ' ', text).strip()

        # Pattern 1: City, State/Country followed by school info separated by /
        if '/' in text:
            parts = [p.strip() for p in text.split('/')]
            result['hometown'] = parts[0] if parts else ''

            if len(parts) > 1:
                # Check if second part looks like a college/university
                college_indicators = ['University', 'College', 'State', 'Tech', 'Institute']
                if any(indicator in parts[1] for indicator in college_indicators):
                    result['previous_school'] = parts[1]
                else:
                    result['high_school'] = parts[1]

            if len(parts) > 2:
                result['previous_school'] = parts[2]
        else:
            # No separator, just store as hometown
            result['hometown'] = text

        return result

    # Full academic-year forms, used to classify unlabeled roster values.
    _YEAR_FORMS = {
        'freshman', 'sophomore', 'junior', 'senior', 'graduate',
        'redshirt freshman', 'redshirt sophomore', 'redshirt junior',
        'redshirt senior',
    }

    @staticmethod
    def looks_like_year(text: str) -> bool:
        """True if the text is (or abbreviates to) an academic year.

        Used for card layouts that render height and class as unlabeled,
        order-dependent values.
        """
        if not text:
            return False
        cleaned = FieldExtractors.clean_text(text)
        if cleaned.lower() in FieldExtractors._YEAR_FORMS:
            return True
        return FieldExtractors.normalize_academic_year(cleaned) != cleaned

    @staticmethod
    def extract_hometown_parts(hometown_text: str) -> Tuple[str, str]:
        """
        Extract hometown and high school from combined text

        Returns:
            (hometown, high_school) tuple
        """
        if not hometown_text:
            return ('', '')

        # Look for patterns like "City, State / High School"
        # (either side may be blank, e.g. "/" when a school lists neither)
        match = re.match(r'\s*([^/]*?)\s*/\s*(.*)', hometown_text)
        if match:
            return (match.group(1).strip(), match.group(2).strip())

        # Look for patterns like "City, State (High School)"
        match = re.match(r'(.+?)\s*\(([^)]+)\)\s*$', hometown_text)
        if match:
            return (match.group(1).strip(), match.group(2).strip())

        # No high school info, just hometown
        return (hometown_text.strip(), '')

    @staticmethod
    def match_bio_label(label: str) -> Optional[str]:
        """
        Map a roster/bio field label to a canonical Player field name.

        Uses whole-word matching (not substring), so 'Weight' does not match
        height ('ht') and 'High School' does not false-match on stray 'hs'.
        Returns one of: position, height, year, major, hometown, high_school,
        previous_school -- or None if the label is not recognized.
        """
        if not label:
            return None

        norm = re.sub(r'[^a-z0-9 ]', ' ', label.lower())
        words = set(norm.split())

        def has(*tokens: str) -> bool:
            return any(t in words for t in tokens)

        # Order matters: check more specific / combined labels first.
        if has('hometown') or 'home town' in norm:
            # A combined "Hometown / High School" label is handled at apply time.
            return 'hometown'
        if ('previous school' in norm or 'prev school' in norm
                or 'last school' in norm or has('transfer')):
            return 'previous_school'
        if 'high school' in norm or has('hs', 'highschool'):
            return 'high_school'
        if has('position', 'pos'):
            return 'position'
        if has('height', 'ht'):
            return 'height'
        if has('class', 'year', 'yr', 'eligibility', 'cl'):
            return 'year'
        if has('major', 'academic'):
            return 'major'
        return None

    @staticmethod
    def apply_bio_field(store, label: str, value: str) -> bool:
        """
        Apply a single bio label/value pair to a store (a Player or a dict row).

        Only fills fields that are currently empty (never overwrites existing
        data). Returns True if anything was written. This is the single shared
        implementation used by every profile/bio parsing path.
        """
        value = FieldExtractors.clean_text(value)
        if not value or value == '-':
            return False

        field_name = FieldExtractors.match_bio_label(label)
        if not field_name:
            return False

        is_dict = isinstance(store, dict)

        def get(f: str) -> str:
            key = FieldExtractors._FIELD_TO_DICT_KEY.get(f, f) if is_dict else f
            return (store.get(key) or '') if is_dict else (getattr(store, f, '') or '')

        def put(f: str, v: str) -> None:
            key = FieldExtractors._FIELD_TO_DICT_KEY.get(f, f) if is_dict else f
            if is_dict:
                store[key] = v
            else:
                setattr(store, f, v)

        if field_name == 'position':
            if not get('position'):
                normalized = FieldExtractors.extract_position(value)
                if normalized:
                    put('position', normalized)
                    return True
        elif field_name == 'height':
            if not get('height'):
                put('height', FieldExtractors.extract_height(value) or value)
                return True
        elif field_name == 'year':
            if not get('year'):
                put('year', FieldExtractors.normalize_academic_year(value))
                return True
        elif field_name == 'major':
            if not get('major'):
                put('major', value)
                return True
        elif field_name == 'hometown':
            changed = False
            hometown, hs = FieldExtractors.extract_hometown_parts(value)
            if hometown and not get('hometown'):
                put('hometown', hometown)
                changed = True
            if hs and not get('high_school'):
                put('high_school', hs)
                if FieldExtractors.school_values_match(hs, get('previous_school')):
                    put('previous_school', '')
                changed = True
            return changed
        elif field_name == 'high_school':
            if not get('high_school'):
                put('high_school', value)
                if FieldExtractors.school_values_match(value, get('previous_school')):
                    put('previous_school', '')
                return True
        elif field_name == 'previous_school':
            if not get('previous_school'):
                if FieldExtractors.school_values_match(value, get('high_school')):
                    return False
                put('previous_school', value)
                return True
        return False


def _extract_bio_high_school_candidate(html) -> Optional[Tuple[str, str]]:
    """Return a conservative high-school candidate from a labeled bio section."""
    for heading in html.find_all(['strong', 'b', 'h3', 'h4', 'h5']):
        label = FieldExtractors.clean_text(heading.get_text())
        if not re.match(r'^high school(?:\s*/\s*club)?\s*:', label, re.IGNORECASE):
            continue
        text = FieldExtractors.clean_text(heading.parent.get_text(' ', strip=True))
        text = re.sub(r'^high school(?:\s*/\s*club)?\s*:\s*', '', text,
                      flags=re.IGNORECASE)
        patterns = (
            r'\b(?:at|attended|graduated from)\s+'
            r'([A-Z][^.…;]{1,80}?(?:High School|Secondary School|Grammar School|'
            r'Prep(?:aratory)? School|Academy|Gymnasium|College))\b',
            r'\bwith\s+([A-Z][A-Za-z0-9&.\'’ -]{2,60}?)(?=\s*(?:…|\.\.\.|;|'
            r',?\s+(?:where|and was|named|was)))',
        )
        for pattern in patterns:
            match = re.search(pattern, text)
            if match:
                candidate = FieldExtractors.clean_text(match.group(1)).strip(' ,.;:-')
                if candidate and not candidate.lower().startswith(('the team', 'her team')):
                    return candidate, text[:500]
    return None


def parse_player_profile(html, store, audit: Optional[Dict[str, Any]] = None) -> bool:
    """
    Extract bio fields from a parsed player profile page into a store.

    Handles Sidearm bio-item spans, definition lists, detail tables, compact
    fields, and a conservative biography-text fallback. `store` may be a Player
    or a CSV dict row. Returns True if any field was populated.
    """
    is_dict = isinstance(store, dict)
    class_key = 'class' if is_dict else 'year'
    before = (store.get(class_key) if is_dict else getattr(store, class_key, '')) or ''
    changed = _parse_profile_fields(html, store, audit)

    # Old profile links redirect to the player's latest season, so a profile's
    # class is never evidence for a past season: keep whatever the roster said.
    season = str((store.get('season') if is_dict else getattr(store, 'season', '')) or '')
    if season.isdigit() and int(season) < int(DEFAULT_SEASON):
        if is_dict:
            store[class_key] = before
        else:
            setattr(store, class_key, before)
    return changed


def _parse_profile_fields(html, store, audit: Optional[Dict[str, Any]] = None) -> bool:
    changed = False

    # 1. div.sidearm-roster-player-bio with label/value spans
    bio_section = html.find('div', class_='sidearm-roster-player-bio')
    if bio_section:
        for item in bio_section.find_all('div', class_='sidearm-roster-player-bio-item'):
            label_elem = item.find('span', class_='sidearm-roster-player-bio-label')
            value_elem = item.find('span', class_='sidearm-roster-player-bio-value')
            if label_elem and value_elem:
                if FieldExtractors.apply_bio_field(store, label_elem.get_text(), value_elem.get_text()):
                    changed = True

    # 2. dl/dt/dd definition lists. Newer Sidearm pages use many small generic
    # dl elements rather than one sidearm-roster-player-bio wrapper.
    for dl_section in html.find_all('dl'):
        for dt in dl_section.find_all('dt'):
            dd = dt.find_next_sibling('dd')
            if dd and FieldExtractors.apply_bio_field(store, dt.get_text(), dd.get_text()):
                changed = True

    # 3. detail tables (label in first cell, value in second)
    for table in html.find_all('table', class_='sidearm-table'):
        for row in table.find_all('tr'):
            cells = row.find_all(['th', 'td'])
            if len(cells) >= 2:
                if FieldExtractors.apply_bio_field(store, cells[0].get_text(), cells[1].get_text()):
                    changed = True

    # 4. Sidearm's compact profile fields: a label span followed by an
    # unclassed sibling value span.
    for label_elem in html.find_all('span', class_='sidearm-roster-player-field-label'):
        value_elem = label_elem.find_next_sibling()
        if value_elem and FieldExtractors.apply_bio_field(
                store, label_elem.get_text(), value_elem.get_text()):
            changed = True

    # 5. WMT's labeled bio fields (Cincinnati, Arizona St.).
    for field_elem in html.find_all(class_='profile-fields-item'):
        label_elem = field_elem.find(class_='profile-fields-item__label')
        value_elem = field_elem.find(class_='profile-fields-item__value')
        if label_elem and value_elem and FieldExtractors.apply_bio_field(
                store, label_elem.get_text(), value_elem.get_text()):
            changed = True

    # 6. Explicitly labeled biography prose. These values are lower confidence
    # than structured fields and are recorded in the enrichment audit.
    is_dict = isinstance(store, dict)
    current_high_school = ((store.get('high_school') or '') if is_dict
                           else (getattr(store, 'high_school', '') or ''))
    if not current_high_school:
        candidate = _extract_bio_high_school_candidate(html)
        if candidate:
            value, evidence = candidate
            if FieldExtractors.apply_bio_field(store, 'High School', value):
                changed = True
                if audit is not None:
                    audit.setdefault('low_confidence_fields', {})['high_school'] = {
                        'value': value,
                        'source': 'profile_biography',
                        'evidence': evidence,
                    }

    if FieldExtractors.reclassify_high_school_from_previous(store):
        changed = True
    if FieldExtractors.dedupe_school_fields(store):
        changed = True
    return changed


# ============================================================================
# SEASON VERIFICATION
# ============================================================================

class SeasonVerifier:
    """Classify the season identified by roster-relevant page headings.

    ``spring=True`` (lacrosse is a spring sport) reads academic-year ranges by
    their END year: season 2025 lives in "2024-25", and a page titled "2025-26"
    belongs to season 2026.
    """

    @staticmethod
    def classify(html, season: str, spring=True) -> str:
        candidates = []
        if html.title and html.title.get_text():
            candidates.append(('title', html.title.get_text()))
        for tag in html.find_all(['h1', 'h2', 'h3']):
            candidates.append(('heading', tag.get_text()))
        if not any(text.strip() for _kind, text in candidates):
            return 'unknown'
        try:
            expected = int(season)
        except ValueError:
            return 'unknown'

        def end_year(match):
            raw = match.group(2)
            return int(raw) if len(raw) == 4 else int(f"20{raw}")

        def year_evidence(raw_text):
            text = re.sub(r'[–—]', '-', FieldExtractors.clean_text(raw_text))
            ranges = list(re.finditer(r'\b(20\d{2})\s*-\s*(20\d{2}|\d{2})\b', text))
            if spring:
                # Spring-sport season year is the END year of the academic
                # range, so a bare range cannot mask the request season.
                if any(end_year(match) == expected for match in ranges):
                    return 'matched'
                without_ranges = re.sub(r'\b20\d{2}\s*-\s*(?:20\d{2}|\d{2})\b', ' ', text)
                if re.search(rf'(?<!\d){expected}(?!\d)', without_ranges):
                    return 'matched'
                if ranges or re.search(r'\b20\d{2}\b', without_ranges):
                    return 'mismatch'
                return 'unknown'
            if any(int(match.group(1)) == expected for match in ranges):
                return 'matched'
            # Remove academic-year ranges before looking for a standalone year,
            # so 2025-26 cannot satisfy a fall-2025 request.
            without_ranges = re.sub(r'\b20\d{2}\s*-\s*(?:20\d{2}|\d{2})\b', ' ', text)
            if re.search(rf'(?<!\d){expected}(?!\d)', without_ranges):
                return 'matched'
            if ranges or re.search(r'\b20\d{2}\b', without_ranges):
                return 'mismatch'
            return 'unknown'

        # An explicitly dated page title outweighs unrelated schedule/nav
        # headings carrying another year.
        title_evidence = year_evidence(candidates[0][1]) if candidates[0][0] == 'title' else 'unknown'
        if title_evidence in ('matched', 'mismatch'):
            return title_evidence

        if any(year_evidence(text) == 'matched' for _kind, text in candidates):
            return 'matched'
        if any(year_evidence(text) == 'mismatch' for _kind, text in candidates):
            return 'mismatch'
        return 'unknown'

    @staticmethod
    def verify_season_on_page(html, season: str) -> bool:
        """Backward-compatible boolean wrapper around three-way verification."""
        return SeasonVerifier.classify(html, season) == 'matched'


# ============================================================================
# URL BUILDER
# ============================================================================

class URLBuilder:
    """Build roster URLs for the site patterns lacrosse sites actually use."""

    @staticmethod
    def build_roster_url(base_url: str, season: str, url_format: str = 'default') -> str:
        """
        Build roster URL based on site pattern.

        Args:
            base_url: Team's URL from the teams CSV (e.g. 'https://emueagles.com/sports/wlax')
            season: Season string (e.g. '2025')
            url_format: URL pattern type; names are unified across both sports
                (the old wlax_*/mlax_* spellings mapped to the same forms).

        Returns:
            Full roster URL
        """
        base_url = base_url.rstrip('/')

        if url_format == 'default':
            # Most common: Sidearm Sports pattern.
            # Example: https://ualbanysports.com/sports/womens-lacrosse/roster/2025
            return f"{base_url}/roster/{season}"

        elif url_format == 'lax_index':
            # /sports/*/index pattern.
            # teams CSV has /sports/wlax/index, need /sports/wlax/roster/2025
            if '/index' in base_url:
                return base_url.replace('/index', f'/roster/{season}')
            else:
                return f"{base_url}/roster/{season}"

        elif url_format == 'lax_plain':
            # /sports/mlax without /index (e.g., Rollins) — same shape as default
            return f"{base_url}/roster/{season}"

        elif url_format == 'ucf_table':
            # UCF uses /roster/season/{season}?view=table
            return f"{base_url}/roster/season/{season}?view=table"

        elif url_format == 'asu_season_table':
            # Arizona State uses /roster/season/YYYY?view=table with next year.
            try:
                year = int(season)
                next_year = year + 1
                return f"{base_url}/roster/season/{next_year}?view=table"
            except ValueError:
                # If season is already in YYYY-YY format, extract first year and add 1
                if '-' in season:
                    year = int(season.split('-')[0])
                    next_year = year + 1
                    return f"{base_url}/roster/season/{next_year}?view=table"
                else:
                    logger.warning(f"Could not parse season '{season}' for ASU URL format")
                    return f"{base_url}/roster/season/{season}?view=table"

        elif url_format == 'cincinnati_season_table':
            # Cincinnati uses /roster/season/YYYY-YY?view=table format
            try:
                year = int(season)
                next_year = str(year + 1)[-2:]  # Get last 2 digits
                season_range = f"{year}-{next_year}"
                return f"{base_url}/roster/season/{season_range}?view=table"
            except ValueError:
                # If season is already a range, use as-is
                if '-' in season:
                    return f"{base_url}/roster/season/{season}?view=table"
                else:
                    logger.warning(f"Could not parse season '{season}' for Cincinnati URL format")
                    return f"{base_url}/roster/season/{season}?view=table"

        elif url_format == 'gmu_next_year':
            # George Mason uses /roster/YYYY with next year
            try:
                year = int(season)
                next_year = year + 1
                return f"{base_url}/roster/{next_year}"
            except ValueError:
                # If season is already in YYYY-YY format, extract first year and add 1
                if '-' in season:
                    year = int(season.split('-')[0])
                    next_year = year + 1
                    return f"{base_url}/roster/{next_year}"
                else:
                    logger.warning(f"Could not parse season '{season}' for GMU URL format")
                    return f"{base_url}/roster/{season}"

        elif url_format == 'virginia_season':
            # Virginia uses /roster/season/{season-range}/
            try:
                year = int(season)
                next_year = str(year + 1)[-2:]  # Get last 2 digits
                season_range = f"{year}-{next_year}"
                return f"{base_url}/roster/season/{season_range}/"
            except ValueError:
                # If season is already a range, use as-is
                return f"{base_url}/roster/season/{season}/"

        elif url_format == 'clemson_roster':
            # Clemson uses /roster/season/{year}/ with the academic year's
            # START year: spring 2026 ("Lacrosse 2025-26") is /season/2025/.
            try:
                year = int(URLBuilder._season_end_year(season)) - 1
                return f"{base_url}/roster/season/{year}/?view=table"
            except (ValueError, IndexError):
                # Fallback to just using season as-is
                return f"{base_url}/roster/season/{season}/?view=table"

        elif url_format == 'kentucky_season':
            # Kentucky uses /roster/season/{year}/ (just year, no conversion needed)
            try:
                year = URLBuilder._season_end_year(season)
                return f"{base_url}/roster/season/{year}/"
            except (ValueError, IndexError):
                # Fallback to just using season as-is
                return f"{base_url}/roster/season/{season}/"

        elif url_format == 'lax_season_range':
            # /sports/*/YYYY-YY/roster format (e.g. Emory & Henry)
            try:
                year = int(season)
                next_year = str(year + 1)[-2:]  # Get last 2 digits
                season_range = f"{year}-{next_year}"
                return f"{URLBuilder._strip_index(base_url)}/{season_range}/roster"
            except ValueError:
                # If season is already a range, use as-is
                return f"{URLBuilder._strip_index(base_url)}/{season}/roster"

        else:
            # Fallback to default
            logger.warning(f"Unknown url_format '{url_format}', using default")
            return f"{base_url}/roster/{season}"

    @staticmethod
    def _season_end_year(season: str) -> str:
        """'2024-25' -> '2025'; '2025' -> '2025'."""
        if '-' in season:
            year = season.split('-')[1]
            if len(year) == 2:
                year = f"20{year}"
        else:
            year = season
        return year

    @staticmethod
    def season_completed(season: str, today: Optional[datetime.date] = None) -> bool:
        """Whether a spring season is over and sites have moved on from it.

        Lacrosse ends in May; from July a site's bare roster page may already
        show the next season, so only season-specific URLs are safe.
        """
        return (today or datetime.date.today()) >= datetime.date(int(season), 7, 1)

    @staticmethod
    def _strip_index(base_url: str) -> str:
        base_url = base_url.rstrip('/')
        if base_url.endswith('/index'):
            base_url = base_url[:-len('/index')]
        return base_url

    @staticmethod
    def season_range_url(base_url: str, season: str) -> str:
        """Season-range alternative (e.g. .../wlax/2025-26/roster) for any base."""
        try:
            year = int(season)
            next_year = str(year + 1)[-2:]
            return f"{URLBuilder._strip_index(base_url)}/{year}-{next_year}/roster"
        except ValueError:
            logger.warning(f"Could not parse season '{season}' for range URL")
            return f"{URLBuilder._strip_index(base_url)}/{season}/roster"

    @staticmethod
    def roster_url_candidates(base_url: str, season: str) -> List[str]:
        """Candidate roster URLs for a team, likeliest first.

        Starts with the current-season Sidearm forms, then the bare current
        roster (accepted only with positive page-season evidence).
        """
        base = URLBuilder._strip_index(base_url)
        return [
            base + f'/roster/{season}',
            base + f'/roster/season/{season}',
            base + '/roster',
            base + '/roster.aspx',
        ]

    @staticmethod
    def past_season_urls(url: str, season: str) -> List[str]:
        """Season-specific roster URLs for a completed season, likeliest first.

        ``url`` is a team's base or current roster URL. Lacrosse is a spring
        sport, so season N maps to the academic range (N-1)/N. The bare
        current-season roster is deliberately excluded: it can never be a past
        season.
        """
        season_year = int(season)
        academic = f'{season_year - 1}-{season_year % 100:02d}'
        url = url.split('?')[0].rstrip('/')
        if re.search(r'/20\d{2}-\d{2}(?=/|$)', url):  # season-range path
            return [re.sub(r'/20\d{2}-\d{2}(?=/|$)', f'/{academic}', url)]
        base = URLBuilder._strip_index(re.sub(r'/roster(?:/.*)?$', '', url))
        return [f'{base}/roster/{season}', f'{base}/roster/{academic}',
                f'{base}/roster/season/{season}', f'{base}/roster/season/{academic}',
                f'{base}/{academic}/roster']

    @staticmethod
    def extract_base_url(full_url: str) -> str:
        """
        Extract base URL (scheme + host) from full team URL

        Example:
            'https://goheels.com/sports/womens-lacrosse' -> 'https://goheels.com'
        """
        extracted = tldextract.extract(full_url)
        if extracted.subdomain:
            domain = f"{extracted.subdomain}.{extracted.domain}.{extracted.suffix}"
        else:
            domain = f"{extracted.domain}.{extracted.suffix}"
        return f"https://{domain}"

    @staticmethod
    def domain_for_url(base_url: str) -> str:
        """Return the host (with subdomain) for building absolute profile URLs."""
        extracted = tldextract.extract(base_url)
        domain = f"{extracted.domain}.{extracted.suffix}"
        if extracted.subdomain:
            domain = f"{extracted.subdomain}.{domain}"
        return domain


# ============================================================================
# TEAM CONFIGURATION
# ============================================================================

class TeamConfig:
    """Team-specific configuration shared by both lacrosse scripts.

    Keyed by ``school_id`` (stable across seasons), not by the per-season
    team_id. Both original scripts shipped the same entries under per-sport
    URL-format names (wlax_*/mlax_*) that map to the same unified form, so a
    single dictionary serves both entry points.
    """

    # Format: school_id: {'url_format': 'format_type', 'requires_js': bool, 'notes': '...'}
    TEAM_CONFIGS = {
        14: {'url_format': 'default', 'notes': 'Albany - Standard Sidearm'},
        72: {'url_format': 'default', 'notes': 'Bradley - Vue.js rendered roster'},
        74: {'url_format': 'lax_season_range', 'notes': 'Bridgeport - /sports/lax/YYYY-YY/roster format with data-field attributes'},
        28: {'url_format': 'asu_season_table', 'notes': 'Arizona State - /roster/season/YYYY?view=table format (uses next year, e.g., 2026 for 2025-26 season)'},
        127: {'url_format': 'lax_season_range', 'notes': 'Central Connecticut State - /sports/lax/YYYY-YY/roster format'},
        140: {'url_format': 'cincinnati_season_table', 'notes': 'Cincinnati - /roster/season/YYYY-YY?view=table format'},
        128: {'url_format': 'ucf_table', 'notes': 'UCF - Custom URL, roster is JS-rendered'},
        147: {'url_format': 'clemson_roster', 'notes': 'Clemson - Custom WordPress roster with person__item structure'},
        216: {'url_format': 'lax_season_range', 'notes': 'Emory & Henry - /sports/lax/YYYY-YY/roster format'},
        248: {'url_format': 'default', 'notes': 'George Mason - Standard Sidearm /roster/YYYY format; list items are JS-rendered'},
        334: {'url_format': 'kentucky_season', 'notes': 'Kentucky - WMT Digital /roster/season/YYYY/ format; bio-page data is fetched for enhancement'},
        513: {'url_format': 'virginia_season', 'notes': 'Notre Dame - WMT Digital /roster/season/YYYY-YY/ format'},
        648: {'url_format': 'kentucky_season', 'notes': 'South Carolina - WMT Digital /roster/season/YYYY/'},
        1023: {'url_format': 'lax_season_range', 'notes': 'Coker - /sports/lax/YYYY-YY/roster format'},
        457: {'url_format': 'default', 'notes': 'UNC - Standard Sidearm'},
        523: {'url_format': 'cincinnati_season_table', 'notes': 'Old Dominion - /roster/season/YYYY-YY?view=table format'},
        539: {'url_format': 'ucf_table', 'notes': 'Penn State - /roster/season/YYYY?view=table format'},
        626: {'url_format': 'asu_season_table', 'notes': 'San Diego State - /roster/season/YYYY?view=table format (uses next year)'},
        742: {'url_format': 'cincinnati_season_table', 'notes': 'Virginia Tech - /roster/season/YYYY-YY?view=table format'},
        674: {'url_format': 'asu_season_table', 'notes': 'Stanford - /roster/season/YYYY?view=table format (uses next year)'},
        630: {'url_format': 'ucf_table', 'notes': 'San Jose State - Custom URL, roster is JS-rendered'},
        746: {'url_format': 'virginia_season', 'notes': 'Virginia - WMT Digital /roster/season/YYYY-YY/ format'},
        813: {'url_format': 'default', 'notes': 'Yale - Standard Sidearm'},
        1000: {'url_format': 'lax_season_range', 'notes': 'Carson-Newman - /sports/lax/YYYY-YY/roster format'},
        1356: {'url_format': 'ucf_table', 'notes': 'Seattle - Custom URL, roster is JS-rendered'},
        186: {'url_format': 'lax_season_range', 'notes': 'Dist. Columbia - /sports/lax/YYYY-YY/roster format; player names are JS-rendered'},
        8956: {'url_format': 'lax_season_range', 'notes': 'Dominican (NY) - /sports/lax/YYYY-YY/roster format'},
    }

    # ``requires_js`` is retained from the original scripts but is no longer a
    # dispatch flag: the default browser fetcher renders JavaScript for every
    # team. It documents which rosters were previously JS-only.

    @classmethod
    def get_url_format(cls, school_id: int, team_url: str = '', sport: str = 'wlax') -> str:
        """
        Get URL format for a team.

        Can auto-detect from the URL pattern when school_id is not configured.
        """
        # Check if explicitly configured
        if school_id in cls.TEAM_CONFIGS:
            return cls.TEAM_CONFIGS[school_id].get('url_format', 'default')

        # Auto-detect from URL if provided
        if team_url:
            url_lower = team_url.lower()
            if sport == 'wlax':
                if '/sports/wlax/index' in url_lower or '/sports/wsoc' in team_url:
                    return 'lax_index'
                if '/sports/wlax' in url_lower:
                    return 'lax_plain'
            else:
                if '/sports/mlax/index' in url_lower or '/sports/mla/index' in url_lower:
                    return 'lax_index'
                if '/sports/mlax' in url_lower:
                    return 'lax_plain'

        # Default to standard Sidearm pattern
        return 'default'


# ============================================================================
# FETCHERS
# ============================================================================

class RequestsFetcher:
    """Fetch pages with requests/cloudscraper (no JS rendering)."""

    def __init__(self, session: Optional[requests.Session] = None):
        if session:
            self.session = session
            self._cloud = False
        elif CLOUDSCRAPER_AVAILABLE:
            self.session = cloudscraper.create_scraper()
            self._cloud = True
            logger.info("RequestsFetcher: using cloudscraper to bypass bot protection")
        else:
            self.session = requests.Session()
            self._cloud = False
            logger.warning("RequestsFetcher: cloudscraper not available, using plain requests (403s likely)")

        # Custom headers are only applied for plain requests. cloudscraper manages
        # its own User-Agent/TLS fingerprint, and overriding them can break it.
        self.headers = {
            'User-Agent': DEFAULT_USER_AGENT,
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.9',
            'DNT': '1',
            'Connection': 'keep-alive',
            'Upgrade-Insecure-Requests': '1',
            'Sec-Fetch-Dest': 'document',
            'Sec-Fetch-Mode': 'navigate',
        }

    def _request_headers(self, referer: Optional[str]) -> Dict[str, str]:
        headers = {} if self._cloud else self.headers.copy()
        if referer:
            headers['Referer'] = referer
            headers['Origin'] = referer
        return headers or None

    def warm(self, domain_base: str) -> None:
        """Visit the base domain to establish cookies/session (best effort)."""
        try:
            self.session.get(domain_base, headers=self._request_headers(None),
                             timeout=10, allow_redirects=True)
            time.sleep(0.5)
        except requests.RequestException as e:
            logger.debug(f"RequestsFetcher warm-up failed for {domain_base}: {e}")

    def fetch(self, url: str, referer: Optional[str] = None,
              wait_selector: Optional[str] = None, wait_ms: Optional[int] = None,
              timeout: int = 30) -> Tuple[int, bytes, str]:
        # wait_selector/wait_ms are accepted for API parity with BrowserFetcher
        response = self.session.get(url, headers=self._request_headers(referer),
                                    timeout=timeout, allow_redirects=True)
        return response.status_code, response.content, str(response.url)

    def fetch_many(self, items, wait_selector=None, wait_ms=None, concurrency=None):
        """Serial fetch (the requests fallback does not parallelize)."""
        results = []
        for item in items:
            url, referer = item if isinstance(item, tuple) else (item, None)
            try:
                results.append(self.fetch(url, referer=referer))
            except requests.RequestException as e:
                logger.warning(f"RequestsFetcher error for {url}: {e}")
                results.append((0, None, url))
        return results

    def close(self) -> None:
        try:
            self.session.close()
        except Exception:
            pass


# Wait for roster-specific content to render. A bare `table` is deliberately
# excluded: it matches stray page tables (nav/footer) in the initial HTML and
# would let the wait return before a Vue/JS roster mounts.
ROSTER_WAIT_SELECTOR = (
    'li.sidearm-roster-player, li.sidearm-roster-list-item, '
    'li.sidearm-list-card-item, .s-person-card, div.roster__item, '
    'li.person__item, table.table--roster, table#players-table__general'
)
PROFILE_WAIT_SELECTOR = (
    '.sidearm-roster-player-bio, table.sidearm-table, '
    '.sidearm-roster-player-field-label, '
    'div.sidearm-roster-player-bio-item'
)


class BrowserFetcher:
    """Fetch pages by rendering them in a real headless Chromium via Playwright.

    One browser + context is launched on a dedicated asyncio loop (running in a
    background thread) and reused for the whole run. Pages are fetched
    concurrently, bounded by a semaphore, so many profile pages can render at
    once. Images/fonts/media are blocked, a short jittered delay plus limited
    retries keep the scraper polite and resilient. The public API is synchronous
    so the rest of the scraper stays simple.
    """

    def __init__(self, headless: bool = True, block_assets: bool = True,
                 min_delay: float = 0.3, max_delay: float = 0.8, retries: int = 2,
                 nav_timeout_ms: int = 30000, content_wait_ms: int = 2500,
                 max_concurrency: int = 6, max_per_host: int = 3,
                 executable_path: Optional[str] = None):
        self.min_delay = min_delay
        self.max_delay = max_delay
        self.retries = retries
        self.nav_timeout_ms = nav_timeout_ms
        self.content_wait_ms = content_wait_ms
        self.max_concurrency = max(1, max_concurrency)
        self.max_per_host = max(1, max_per_host)
        self.pages_fetched = 0
        self._host_sems: Dict[str, "asyncio.Semaphore"] = {}

        # Dedicated event loop on a background thread
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

        self._run(self._async_init(headless, block_assets, executable_path))
        logger.info(f"BrowserFetcher: launched headless Chromium (max_concurrency={self.max_concurrency})")

    # -- event loop plumbing --------------------------------------------------

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def _run(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result()

    async def _async_init(self, headless, block_assets, executable_path) -> None:
        from playwright.async_api import async_playwright, TimeoutError as PWTimeout
        self._PWTimeout = PWTimeout
        self._pw = await async_playwright().start()
        launch_kwargs: Dict[str, Any] = {'headless': headless}
        if executable_path:
            launch_kwargs['executable_path'] = executable_path
        self._browser = await self._pw.chromium.launch(**launch_kwargs)
        self._context = await self._browser.new_context(
            user_agent=DEFAULT_USER_AGENT,
            viewport={'width': 1366, 'height': 900},
        )
        if block_assets:
            await self._context.route('**/*', self._route)

    @staticmethod
    async def _route(route):
        if route.request.resource_type in ('image', 'media', 'font'):
            await route.abort()
        else:
            await route.continue_()

    # -- fetching -------------------------------------------------------------

    def _host_sem(self, url: str) -> "asyncio.Semaphore":
        # Called only from the loop thread, so plain dict access is safe.
        host = urlparse(url).netloc
        sem = self._host_sems.get(host)
        if sem is None:
            sem = asyncio.Semaphore(self.max_per_host)
            self._host_sems[host] = sem
        return sem

    async def _fetch_one(self, sem, url, referer, wait_selector, wait_ms):
        host_sem = self._host_sem(url)
        async with sem, host_sem:
            if self.max_delay > 0:
                await asyncio.sleep(random.uniform(self.min_delay, self.max_delay))

            last_err = None
            for attempt in range(self.retries + 1):
                page = await self._context.new_page()
                try:
                    extra = {'referer': referer} if referer else {}
                    response = await page.goto(url, wait_until='domcontentloaded',
                                               timeout=self.nav_timeout_ms, **extra)
                    status = response.status if response else 200

                    # Best-effort bounded wait for content (never a hard tax)
                    if wait_selector:
                        try:
                            await page.wait_for_selector(wait_selector, timeout=wait_ms)
                        except self._PWTimeout:
                            pass

                    html = await page.content()
                    self.pages_fetched += 1
                    return (status, html, page.url)
                except Exception as e:
                    last_err = e
                    logger.warning(f"BrowserFetcher error ({attempt + 1}/{self.retries + 1}) for {url}: {e}")
                finally:
                    await page.close()

                if attempt < self.retries:
                    await asyncio.sleep(2 ** attempt)  # exponential backoff

            logger.error(f"BrowserFetcher failed for {url}: {last_err}")
            return (0, None, url)

    async def _fetch_many(self, items, wait_selector, wait_ms, concurrency):
        sem = asyncio.Semaphore(concurrency)
        tasks = [self._fetch_one(sem, url, referer, wait_selector, wait_ms)
                 for (url, referer) in items]
        return await asyncio.gather(*tasks)

    def fetch_many(self, items, wait_selector: Optional[str] = None,
                   wait_ms: Optional[int] = None, concurrency: Optional[int] = None):
        """Fetch many URLs concurrently.

        items: list of url strings or (url, referer) tuples.
        Returns a list of ``(status, html|None, final_url)`` aligned to input order.
        Older external callers may ignore the third element.
        """
        norm = [(i if isinstance(i, tuple) else (i, None)) for i in items]
        if not norm:
            return []
        wait_ms = self.content_wait_ms if wait_ms is None else wait_ms
        concurrency = self.max_concurrency if concurrency is None else max(1, concurrency)
        return self._run(self._fetch_many(norm, wait_selector, wait_ms, concurrency))

    def fetch(self, url: str, referer: Optional[str] = None,
              wait_selector: Optional[str] = ROSTER_WAIT_SELECTOR,
              wait_ms: Optional[int] = None) -> Tuple[int, Optional[str]]:
        return self.fetch_many([(url, referer)], wait_selector=wait_selector,
                               wait_ms=wait_ms, concurrency=1)[0]

    def warm(self, domain_base: str) -> None:
        # Navigation establishes cookies naturally; no separate warm-up needed.
        return

    async def _async_close(self) -> None:
        await self._context.close()
        await self._browser.close()
        await self._pw.stop()

    def close(self) -> None:
        try:
            self._run(self._async_close())
        except Exception:
            pass
        try:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout=5)
        except Exception:
            pass


def build_fetcher(mode: str = 'auto', **browser_kwargs):
    """
    Construct a fetcher.

    mode:
        'browser'  - require Playwright browser rendering
        'requests' - use requests/cloudscraper only
        'auto'     - use the browser if Playwright is importable, else requests

    browser_kwargs are forwarded to BrowserFetcher (e.g. max_concurrency,
    min_delay, max_delay) and ignored by the requests fetcher.
    """
    if mode == 'requests':
        return RequestsFetcher()

    if mode in ('auto', 'browser'):
        try:
            return BrowserFetcher(**browser_kwargs)
        except Exception as e:
            if mode == 'browser':
                raise
            logger.warning(f"Falling back to requests fetcher (browser unavailable: {e})")
            return RequestsFetcher()

    logger.warning(f"Unknown fetch mode '{mode}', using auto")
    return build_fetcher('auto', **browser_kwargs)


# ============================================================================
# STANDARD SCRAPER
# ============================================================================

class StandardScraper:
    """Shared roster scraper: concurrent candidates, season verification, parsing.

    The per-layout extractors below are carried over from the original
    per-sport scripts; they remain the proven detection/parse logic and share
    the FieldExtractors normalization utilities.
    """

    # Profile fields that roster pages frequently omit. Previous school is
    # intentionally included: it remains blank when the official profile does
    # not list one, but a profile fetch is the only authoritative way to find
    # it for transfers.
    PROFILE_FIELDS = ('hometown', 'high_school', 'previous_school')

    def __init__(self, fetcher=None, fetch_mode: str = 'auto', profiles_mode: str = 'missing',
                 scrape_profiles: Optional[bool] = None, concurrency: int = 6,
                 per_host: int = 3, delay_min: float = 0.3, delay_max: float = 0.8):
        """Initialize scraper

        Args:
            fetcher: Optional pre-built fetcher (BrowserFetcher/RequestsFetcher)
            fetch_mode: 'auto' | 'browser' | 'requests' (used if fetcher is None)
            profiles_mode: 'missing' (fetch a profile when a target detail is
                missing), 'always', or 'never'
            scrape_profiles: Back-compat shim; True -> 'always', False -> 'never'
            concurrency: max concurrent page loads (global)
            per_host: max concurrent page loads per site
        """
        if scrape_profiles is not None:
            profiles_mode = 'always' if scrape_profiles else 'never'
        self.profiles_mode = profiles_mode

        if fetcher is not None:
            self.fetcher = fetcher
        else:
            self.fetcher = build_fetcher(
                fetch_mode, max_concurrency=concurrency, max_per_host=per_host,
                min_delay=delay_min, max_delay=delay_max,
            )

        # Plain HTTP session kept for the best-effort bio enhancement paths
        # (Kentucky's WMT rosters and Sidearm position backfill from bio pages).
        self.session = requests.Session()
        self.headers = {'User-Agent': DEFAULT_USER_AGENT}

    def close(self) -> None:
        if self.fetcher:
            self.fetcher.close()
        try:
            self.session.close()
        except Exception:
            pass

    @classmethod
    def _needs_profile(cls, player: Player) -> bool:
        """A player needs a profile fetch if any target detail is still empty."""
        return any(not getattr(player, f, '') for f in cls.PROFILE_FIELDS)

    @staticmethod
    def _referer_for(url: str) -> Optional[str]:
        return url.split('/sports')[0] if '/sports' in url else None

    def scrape_team(self, team_id: int, team_name: str, base_url: str, season: str,
                    division: str = "", school_id: int = 0) -> TeamResult:
        """Scrape a single team (roster + best-effort enhancements + enrichment)."""
        result = self.scrape_rosters(
            [{'ncaa_id': team_id, 'team': team_name, 'url': base_url,
              'school_id': school_id}], season, division
        )[0]
        if result.status == 'ok':
            self.enrich_profiles(result.players)
        return result

    def scrape_rosters(self, teams: List[Dict], season: str, division: str = "",
                       sport: str = 'wlax') -> List[TeamResult]:
        """Fetch roster candidates concurrently and return one result per team.

        A 404, empty/unsupported page, or wrong-season page advances to the next
        known URL form. Bare current-roster URLs are accepted only with positive
        page-season evidence.
        """
        entries = []
        for team in teams:
            fmt = TeamConfig.get_url_format(team.get('school_id', 0), team['url'], sport)
            format_url = URLBuilder.build_roster_url(team['url'], season, fmt)
            base = URLBuilder._strip_index(team['url'])
            resolved_url = team.get('roster_url', '')
            season_year = int(season)
            academic_prev = f'{season_year - 1}-{season_year % 100:02d}'
            if URLBuilder.season_completed(season):
                # Completed season: only season-specific URL forms, any site's
                # configured (current-season-oriented) shape goes last so the
                # verified page can never shadow the historical roster.
                candidates = [
                    base + f'/roster/{season}',
                    base + f'/roster/{academic_prev}',
                    base + f'/roster/season/{season}',
                    base + f'/roster/season/{academic_prev}',
                    base + f'/{academic_prev}/roster',
                ]
                if resolved_url and resolved_url not in candidates:
                    candidates.append(resolved_url)
                candidates.append(format_url)
            elif resolved_url:
                candidates = [resolved_url]
            else:
                candidates = [
                    format_url,
                    URLBuilder.season_range_url(base, season),
                    base + f'/roster/season/{season}',
                    base + f'/roster/{season}',
                    base + '/roster',
                    base + '/roster.aspx',
                ]
            # Preserve order while avoiding duplicate URLs from custom inputs.
            candidates = list(dict.fromkeys(url for url in candidates if url))
            requested_url = candidates[0]
            entries.append({
                'team': team,
                'requested_url': requested_url,
                'candidates': candidates,
                'candidate_index': 0,
                'result': None,
            })

        pending = list(range(len(entries)))
        while pending:
            items = []
            for index in pending:
                entry = entries[index]
                source_url = entry['candidates'][entry['candidate_index']]
                team = entry['team']
                items.append((source_url, self._referer_for(team['url']) or team['url']))
            logger.info(f"Fetching {len(items)} roster page(s)")
            fetched = self.fetcher.fetch_many(items, wait_selector=ROSTER_WAIT_SELECTOR)
            next_pending = []
            for index, fetched in zip(pending, fetched):
                entry = entries[index]
                team = entry['team']
                requested_url = entry['candidates'][entry['candidate_index']]
                status, html = fetched[0], fetched[1]
                final_url = fetched[2] if len(fetched) > 2 else requested_url
                result = self._parse_roster_result(
                    team, season, team.get('division', division), status, html,
                    entry['requested_url'], final_url,
                )
                # A trailing 404 from a synthetic URL must not hide a more
                # informative earlier outcome, such as an unparsed real page.
                if entry['result'] is None or not (
                    result.status == 'http_error' and result.detail == 'HTTP 404'
                ):
                    entry['result'] = result
                retryable = result.status in {
                    'empty', 'unsupported', 'season_mismatch', 'season_unverified'
                } or (result.status == 'http_error' and result.detail == 'HTTP 404')
                if retryable and entry['candidate_index'] + 1 < len(entry['candidates']):
                    entry['candidate_index'] += 1
                    next_pending.append(index)
            pending = next_pending

        return [entry['result'] for entry in entries]

    @staticmethod
    def _detect_platform(html) -> str:
        if html.select_one('td[data-field="number"], th[data-field="first_name: :last_name"]'):
            return 'prestosports'
        if html.select_one(
            'li.sidearm-roster-player, [class*="sidearm-roster"], '
            '[class*="roster-list"], [class*="roster-card"], .s-person-card, '
            'div.roster__item, li.person__item, div.mod-roster, .table--roster'
        ):
            return 'sidearm'
        if html.find('table'):
            return 'table'
        return 'unknown'

    def _parse_roster_result(self, team: Dict, season: str, division: str,
                             status: int, html: Optional[str], requested_url: str = '',
                             source_url: str = '') -> TeamResult:
        team_name = team['team']
        provenance = {
            'fetched_at': utc_now(),
            'requested_url': requested_url,
            'source_url': source_url,
        }
        if status != 200 or not html:
            logger.warning(f"Failed to retrieve {team_name} - Status: {status}")
            return TeamResult(
                players=[], status='http_error', detail=f"HTTP {status}", **provenance
            )

        soup = BeautifulSoup(html, 'html.parser')
        verification = SeasonVerifier.classify(soup, season, spring=True)
        path = urlparse(source_url).path.rstrip('/')
        season_year = int(season)
        academic_prev = f'{season_year - 1}-{season_year % 100:02d}'
        # Spring sports qualify a URL by the season year or the prior academic
        # range (:2024-25" for season 2025); a ":2025-26" path is season 2026.
        season_qualified = (
            path.endswith(f'/roster/{season}')
            or path.endswith(f'/roster/season/{season}')
            or f'/{academic_prev}/' in path
            or bool(re.search(rf'[?&](?:season|year)={season}(?:&|$)', source_url))
        )
        provenance['season_verification'] = verification
        if verification == 'mismatch':
            logger.warning(f"Season mismatch for {team_name}: {source_url}")
            return TeamResult(
                players=[], status='season_mismatch',
                detail=f'page does not identify the {season} season', **provenance
            )
        if verification == 'unknown' and not season_qualified:
            logger.warning(f"Season unverified for {team_name}: {source_url}")
            return TeamResult(
                players=[], status='season_unverified',
                detail=f'current-roster URL has no positive {season} season evidence',
                **provenance,
            )
        if verification == 'unknown':
            provenance['season_verification'] = 'url_only'

        players = self._extract_players(
            soup, team['ncaa_id'], team_name, season, division, source_url or team['url']
        )
        # Staff/coaches share player markup on several layouts and carry
        # /staff/ or /roster/coaches/ profile pages; none of them are players.
        players = [
            p for p in players
            if not any(part in (p.url or '') for part in ('/staff/', '/coaches/'))
        ]
        platform = self._detect_platform(soup)
        if platform == 'unknown':
            platform = team.get('platform') or 'unknown'
        provenance['platform'] = platform

        if players:
            # Best-effort enhancements carried over from the original scrapers:
            # Kentucky's WMT roster needs bio pages for hometown/class detail,
            # and Sidearm roster lists may omit positions entirely.
            if team.get('school_id') == 334:  # Kentucky
                logger.info(f"Enhancing Kentucky players with bio page data...")
                try:
                    players = self._enhance_kentucky_player_data(players)
                except Exception as e:
                    logger.warning(f"Kentucky enhancement failed for {team_name}: {e}")
            missing_positions = sum(1 for p in players if not p.position and p.url)
            if missing_positions and len(players) > 0:
                if missing_positions / len(players) > 0.2:
                    try:
                        players = self._enhance_sidearm_positions_from_bios(players, team_name)
                    except Exception as e:
                        logger.warning(f"Position enhancement failed for {team_name}: {e}")
            # Some layouts keep hometown and high school in one cell; split the
            # combination, never overwriting fields other spans already filled.
            for player in players:
                # An empty "Hometown / School" cell leaves only its separator
                if (player.hometown or '').strip() == '/':
                    player.hometown = ''
                # ... and an empty "Height / Weight" cell leaves "- /"
                if player.height and not re.search(r'\d', player.height):
                    player.height = ''
                if player.high_school or '/' not in (player.hometown or ''):
                    continue
                parts = FieldExtractors.parse_hometown_school(player.hometown)
                if not parts['hometown']:
                    continue
                player.hometown = parts['hometown']
                if parts['high_school'] and not player.high_school:
                    player.high_school = parts['high_school']
                if parts['previous_school'] and not player.previous_school:
                    player.previous_school = parts['previous_school']

        if not players:
            supported_empty = platform in {'sidearm', 'table'}
            result_status = 'empty' if supported_empty else 'unsupported'
            detail = 'no players parsed' if supported_empty else f'no supported roster markup found for {platform}'
            logger.warning(f"{team_name}: {detail}")
            return TeamResult(players=[], status=result_status, detail=detail, **provenance)

        logger.info(f"OK {team_name}: Found {len(players)} players")
        return TeamResult(players=players, status='ok', **provenance)

    def enrich_profiles(self, players: List[Player]) -> None:
        """
        Concurrently fetch profile pages for the given players (in place),
        subject to profiles_mode. Fetches are bounded by the fetcher's global
        and per-host concurrency caps.
        """
        if self.profiles_mode == 'never':
            return

        targets = [p for p in players if p.url and
                   (self.profiles_mode == 'always' or self._needs_profile(p))]
        if not targets:
            return

        logger.info(f"Enriching {len(targets)} player profile(s)")
        items = [(p.url, self._referer_for(p.url)) for p in targets]
        results = self.fetcher.fetch_many(items, wait_selector=PROFILE_WAIT_SELECTOR)

        for player, fetched in zip(targets, results):
            status, html = fetched[0], fetched[1]
            if status == 200 and html:
                try:
                    parse_player_profile(BeautifulSoup(html, 'html.parser'), player)
                except Exception as e:
                    logger.warning(f"Error parsing profile for {player.name}: {e}")
            else:
                logger.warning(f"Failed to fetch profile for {player.name}: {status}")

    def _extract_players(self, html, team_id: int, team_name: str, season: str, division: str, base_url: str) -> List[Player]:
        """
        Extract players from Sidearm Sports HTML

        Args:
            html: BeautifulSoup parsed HTML
            team_id: NCAA team ID
            team_name: Team name
            season: Season string
            division: Division
            base_url: Base URL for constructing profile URLs

        Returns:
            List of Player objects
        """
        players = []

        # Find all player list items (Sidearm pattern)
        roster_items = html.find_all('li', class_='sidearm-roster-player')

        # Also check for alternate Sidearm format used by some schools (e.g., Bradley)
        if not roster_items:
            roster_items = html.find_all('li', class_='sidearm-roster-list-item')
            if roster_items:
                logger.info(f"Found {len(roster_items)} players using sidearm-roster-list-item format for {team_name}")
                # Use the alternate extraction method
                return self._extract_players_from_list_items(html, team_id, team_name, season, division, base_url)

        # Check for sidearm-list-card-item format (used by Elmira and similar)
        if not roster_items:
            card_items = html.find_all('li', class_='sidearm-list-card-item')
            if card_items:
                logger.info(f"Found {len(card_items)} players using sidearm-list-card-item format for {team_name}")
                return self._extract_players_from_card_items(html, team_id, team_name, season, division, base_url)

        if not roster_items:
            logger.warning(f"No roster items found for {team_name} (expected class='sidearm-roster-player')")

            # Check if this is a data-field table (Bridgeport style with data-field-label attributes)
            data_field_table = html.find('table', attrs={'class': lambda x: x and 'table' in x})
            if data_field_table and data_field_table.find('th', attrs={'data-field-label': True}):
                logger.info(f"Detected data-field table format for {team_name}, using data-field parser")
                return self._extract_players_from_data_field_table(html, team_id, team_name, season, division, base_url)

            # Check if this is a mod-roster div (Emory & Henry style) with generic table
            mod_roster = html.find('div', class_='mod-roster')
            if mod_roster:
                roster_table = mod_roster.find('table')
                if roster_table:
                    logger.info(f"Detected mod-roster format for {team_name}, using generic table parser")
                    return self._extract_players_from_generic_roster_table(html, team_id, team_name, season, division, base_url)

            # Check if this is a Kentucky-style table (players-table__general) - has all data
            kentucky_table = html.find('table', id='players-table__general')
            if kentucky_table:
                logger.info(f"Detected Kentucky-style data table for {team_name}, using DataTables parser")
                return self._extract_players_from_kentucky_table(html, team_id, team_name, season, division, base_url)

            # Check if this is a PrestoSports site (data-label attributes)
            presto_cells = html.find_all('td', attrs={'data-label': True})
            if presto_cells:
                logger.info(f"Detected PrestoSports format for {team_name}, using data-label parser")
                return self._extract_players_from_presto_table(html, team_id, team_name, season, division, base_url)

            # Check if this is a Sidearm card-based layout (s-person-card)
            person_cards = html.find_all('div', class_='s-person-card')
            if person_cards:
                logger.info(f"Detected Sidearm card-based layout for {team_name}, using s-person-card parser")
                return self._extract_players_from_cards(html, team_id, team_name, season, division, base_url)

            # Check if this is a generic card-based layout (player-card)
            generic_cards = html.find_all('div', class_='player-card')
            if generic_cards:
                logger.info(f"Detected generic card-based layout for {team_name}, using player-card parser")
                return self._extract_players_from_generic_cards(html, team_id, team_name, season, division, base_url)

            # Check if this is a WMT Digital roster (roster__item)
            wmt_items = html.find_all('div', class_='roster__item')
            if wmt_items:
                logger.info(f"Detected WMT Digital format for {team_name}, using roster__item parser")
                return self._extract_players_from_wmt(html, team_id, team_name, season, division, base_url)

            # Check if this is a custom WordPress roster (person__item)
            wordpress_items = html.find_all('li', class_='person__item')
            if wordpress_items:
                logger.info(f"Detected custom WordPress roster format for {team_name}, using person__item parser")
                return self._extract_players_from_wordpress_roster(html, team_id, team_name, season, division, base_url)

            # Modern Sidearm list/card layouts (ported from the field-hockey
            # scraper): the newer templates that ship bare roster-card markup,
            # e.g. Virginia's archive pages.
            for extractor in (self._extract_card_items, self._extract_list_items,
                              self._extract_player_list_items, self._extract_list_card_items,
                              self._extract_person_cards, self._extract_roster_cards):
                players = extractor(html, team_id, team_name, season, division, base_url)
                if players:
                    return players

            # Check for table--roster class (UCF and similar)
            roster_table = html.find('table', class_='table--roster')
            if roster_table:
                logger.info(f"Detected table--roster format for {team_name}")
                return self._extract_players_from_table(html, team_id, team_name, season, division, base_url)

            # Try Sidearm table-based roster format (s-table-body__row)
            logger.info(f"Attempting to parse Sidearm table-based roster for {team_name}")
            return self._extract_players_from_table(html, team_id, team_name, season, division, base_url)

        # Extract base domain for URLs
        extracted = tldextract.extract(base_url)
        domain = f"{extracted.domain}.{extracted.suffix}"
        if extracted.subdomain:
            domain = f"{extracted.subdomain}.{domain}"

        for item in roster_items:
            try:
                # Jersey number
                jersey_elem = item.find('span', class_='sidearm-roster-player-jersey-number')
                jersey = FieldExtractors.clean_text(jersey_elem.get_text()) if jersey_elem else ''

                # Name and URL - check both h3 and h2 (some schools use h2, e.g., Yale)
                name_elem = item.find('h3') or item.find('h2')
                if name_elem:
                    name_link = name_elem.find('a', href=True)
                    if name_link:
                        name = FieldExtractors.clean_text(name_link.get_text())
                        # Build absolute URL
                        href = name_link['href']
                        if href.startswith('http'):
                            profile_url = href
                        else:
                            profile_url = f"https://{domain}{href}" if href.startswith('/') else f"https://{domain}/{href}"
                    else:
                        name = FieldExtractors.clean_text(name_elem.get_text())
                        profile_url = ''
                else:
                    logger.warning(f"No name found for player in {team_name}")
                    continue

                # Position
                pos_elem = item.find('span', class_='sidearm-roster-player-position-long-short')
                if not pos_elem:
                    # Alternative: position in text-bold span within sidearm-roster-player-position div
                    pos_div = item.find('div', class_='sidearm-roster-player-position')
                    if pos_div:
                        pos_elem = pos_div.find('span', class_='text-bold')

                # Extract position text
                if pos_elem:
                    position = FieldExtractors.extract_position(pos_elem.get_text())
                else:
                    # Fallback: look for any span with position-related class name
                    position = ''
                    all_spans = item.find_all('span')
                    for span in all_spans:
                        span_class = ' '.join(span.get('class', [])).lower()
                        if 'position' in span_class or 'pos' in span_class:
                            position = FieldExtractors.extract_position(span.get_text())
                            if position:  # Found valid position
                                break

                    # If still no position, look for any div with position-related class
                    if not position:
                        all_divs = item.find_all('div')
                        for div in all_divs:
                            div_class = ' '.join(div.get('class', [])).lower()
                            if 'position' in div_class or 'pos' in div_class:
                                position = FieldExtractors.extract_position(div.get_text())
                                if position:  # Found valid position
                                    break

                # Height
                height_elem = item.find('span', class_='sidearm-roster-player-height')
                height = FieldExtractors.extract_height(height_elem.get_text()) if height_elem else ''

                # Academic year
                year_elem = item.find('span', class_='sidearm-roster-player-academic-year')
                year = FieldExtractors.normalize_academic_year(year_elem.get_text()) if year_elem else ''

                # Major (lacrosse-specific)
                major_elem = item.find('span', class_='sidearm-roster-player-major')
                major = FieldExtractors.clean_text(major_elem.get_text()) if major_elem else ''

                # Hometown (check standard field, then custom2)
                hometown_elem = item.find('span', class_='sidearm-roster-player-hometown')
                if not hometown_elem:
                    hometown_elem = item.find('span', class_='sidearm-roster-player-custom2')
                hometown = FieldExtractors.clean_text(hometown_elem.get_text()) if hometown_elem else ''

                # High school (check standard field, then custom3)
                hs_elem = item.find('span', class_='sidearm-roster-player-highschool')
                if not hs_elem:
                    hs_elem = item.find('span', class_='sidearm-roster-player-custom3')
                high_school = FieldExtractors.clean_text(hs_elem.get_text()) if hs_elem else ''

                # Previous school (check standard field, then custom1)
                prev_elem = item.find('span', class_='sidearm-roster-player-previous-school')
                if not prev_elem:
                    prev_elem = item.find('span', class_='sidearm-roster-player-custom1')
                previous_school = FieldExtractors.clean_text(prev_elem.get_text()) if prev_elem else ''

                # Create Player object
                player = Player(
                    team_id=team_id,
                    team=team_name,
                    season=season,
                    division=division,
                    name=name,
                    jersey=jersey,
                    position=position,
                    height=height,
                    year=year,
                    major=major,
                    hometown=hometown,
                    high_school=high_school,
                    previous_school=previous_school,
                    url=profile_url
                )

                players.append(player)

            except Exception as e:
                logger.warning(f"Error parsing player in {team_name}: {e}")
                continue

        return players

    def _extract_players_from_kentucky_table(self, html, team_id: int, team_name: str, season: str, division: str, base_url: str) -> List[Player]:
        """
        Extract players from Kentucky's DataTables table (players-table__general)

        This table contains the full columns (Number, Name, Position, Height, Class, Hometown, Previous School, High school)
        and is rendered when requesting the table/list view. We look specifically for the table with id 'players-table__general'.
        """
        players = []

        # Look for known players table IDs used by WMT/WordPress (players-table, players-table__general)
        table = html.find('table', id=re.compile(r'^players-table'))
        if not table:
            logger.warning(f"Kentucky-style players table not found for {team_name}")
            return []

        # Header mapping
        header_map = {}
        thead = table.find('thead')
        headers = thead.find_all('th') if thead else table.find_all('th')
        for i, th in enumerate(headers):
            htext = th.get_text().strip().lower()
            if re.search(r'\bno\b|#|number', htext):
                header_map['jersey'] = i
            elif 'name' in htext:
                header_map['name'] = i
            elif 'position' in htext or 'pos' in htext:
                header_map['position'] = i
            elif 'height' in htext or 'ht' in htext:
                header_map['height'] = i
            elif 'class' in htext or 'yr' in htext or 'year' in htext:
                header_map['year'] = i
            elif 'hometown' in htext or 'home' in htext:
                header_map['hometown'] = i
            elif 'high' in htext and 'school' in htext:
                header_map['high_school'] = i
            elif 'previous' in htext:
                header_map['previous_school'] = i

        # Rows are typically in tbody
        tbody = table.find('tbody')
        rows = tbody.find_all('tr') if tbody else table.find_all('tr')[1:]

        # Extract base domain for URLs
        extracted = tldextract.extract(base_url)
        domain = f"{extracted.domain}.{extracted.suffix}"
        if extracted.subdomain:
            domain = f"{extracted.subdomain}.{domain}"

        for row in rows:
            try:
                cells = row.find_all(['td', 'th'])
                if not cells or len(cells) < 2:
                    continue

                # Name and profile URL
                name = ''
                profile_url = ''
                if 'name' in header_map and header_map['name'] < len(cells):
                    name_cell = cells[header_map['name']]
                    link = name_cell.find('a', href=True)
                    if link:
                        name = FieldExtractors.clean_text(link.get_text())
                        href = link['href']
                        if href.startswith('http'):
                            profile_url = href
                        else:
                            profile_url = f"https://{domain}{href}" if href.startswith('/') else f"https://{domain}/{href}"
                    else:
                        name = FieldExtractors.clean_text(name_cell.get_text())

                if not name:
                    continue

                # Jersey
                jersey = ''
                if 'jersey' in header_map and header_map['jersey'] < len(cells):
                    jersey = FieldExtractors.clean_text(cells[header_map['jersey']].get_text())

                # Position
                position = ''
                if 'position' in header_map and header_map['position'] < len(cells):
                    position = FieldExtractors.extract_position(cells[header_map['position']].get_text())

                # Height
                height = ''
                if 'height' in header_map and header_map['height'] < len(cells):
                    height = FieldExtractors.extract_height(cells[header_map['height']].get_text())

                # Year/Class
                year = ''
                if 'year' in header_map and header_map['year'] < len(cells):
                    year = FieldExtractors.normalize_academic_year(cells[header_map['year']].get_text().strip())

                # Hometown
                hometown = ''
                if 'hometown' in header_map and header_map['hometown'] < len(cells):
                    hometown = FieldExtractors.clean_text(cells[header_map['hometown']].get_text())

                # High school
                high_school = ''
                if 'high_school' in header_map and header_map['high_school'] < len(cells):
                    hs_cell = cells[header_map['high_school']]
                    for label_span in hs_cell.find_all('span', class_='label'):
                        label_span.decompose()
                    high_school = FieldExtractors.clean_text(hs_cell.get_text())

                # Previous school
                previous_school = ''
                if 'previous_school' in header_map and header_map['previous_school'] < len(cells):
                    prev_cell = cells[header_map['previous_school']]
                    for label_span in prev_cell.find_all('span', class_='label'):
                        label_span.decompose()
                    previous_school = FieldExtractors.clean_text(prev_cell.get_text())

                player = Player(
                    team_id=team_id,
                    team=team_name,
                    season=season,
                    division=division,
                    name=name,
                    jersey=jersey,
                    position=position,
                    height=height,
                    year=year,
                    major='',
                    hometown=hometown,
                    high_school=high_school,
                    previous_school=previous_school,
                    url=profile_url
                )

                players.append(player)

            except Exception as e:
                logger.warning(f"Error parsing Kentucky table row for {team_name}: {e}")
                continue

        return players
    def _extract_players_from_generic_roster_table(self, html, team_id: int, team_name: str, season: str, division: str, base_url: str) -> List[Player]:
        """
        Extract players from generic mod-roster HTML table format

        Used by schools like Emory & Henry that have a simple HTML table inside
        a <div class="mod-roster"> container. The table has a header row with buttons
        containing column names (sort buttons with aria-labels).

        Args:
            html: BeautifulSoup parsed HTML
            team_id: NCAA team ID
            team_name: Team name
            season: Season string
            division: Division
            base_url: Base URL for constructing profile URLs

        Returns:
            List of Player objects
        """
        players = []

        # Find the mod-roster div and its table
        mod_roster = html.find('div', class_='mod-roster')
        if not mod_roster:
            logger.warning(f"No mod-roster div found for {team_name}")
            return []

        table = mod_roster.find('table')
        if not table:
            logger.warning(f"No table found in mod-roster for {team_name}")
            return []

        # Extract headers from the header row
        thead = table.find('thead')
        if not thead:
            logger.warning(f"No thead found in mod-roster table for {team_name}")
            return []

        header_row = thead.find('tr')
        if not header_row:
            logger.warning(f"No header row found in mod-roster table for {team_name}")
            return []

        headers = header_row.find_all('th')
        if not headers:
            logger.warning(f"No th headers found in mod-roster table for {team_name}")
            return []

        # Build header mapping by looking at button aria-labels or button text
        header_map = {}
        for i, header in enumerate(headers):
            # Try to get aria-label from button inside th
            button = header.find('button')
            if button:
                aria_label = button.get('aria-label', '').lower()
                button_text = button.get_text().strip().lower()
                text_to_check = aria_label if aria_label else button_text
            else:
                text_to_check = header.get_text().strip().lower()

            # Map to fields
            if 'number' in text_to_check or 'no.' in text_to_check or 'no:' in text_to_check:
                header_map['jersey'] = i
            elif 'name' in text_to_check or 'last_name' in text_to_check:
                header_map['name'] = i
            elif 'position' in text_to_check or 'pos.' in text_to_check or 'pos:' in text_to_check:
                header_map['position'] = i
            elif re.search(r'year|class|\b(?:yr|cl)[.:]', text_to_check):
                header_map['year'] = i
            elif 'height' in text_to_check or 'ht.' in text_to_check or 'ht:' in text_to_check:
                header_map['height'] = i
            elif 'weight' in text_to_check or 'wt.' in text_to_check or 'wt:' in text_to_check:
                header_map['weight'] = i
            elif 'hometown' in text_to_check or 'home' in text_to_check or 'hometown/previous' in text_to_check:
                header_map['hometown'] = i
            elif 'high school' in text_to_check or 'high_school' in text_to_check:
                header_map['high_school'] = i
            elif 'previous' in text_to_check or 'last school' in text_to_check:
                header_map['previous_school'] = i

        logger.info(f"mod-roster headers for {team_name}: {header_map}")

        # Extract base domain for URLs
        extracted = tldextract.extract(base_url)
        domain = f"{extracted.domain}.{extracted.suffix}"
        if extracted.subdomain:
            domain = f"{extracted.subdomain}.{domain}"

        # Extract rows from tbody
        tbody = table.find('tbody')
        if not tbody:
            logger.warning(f"No tbody found in mod-roster table for {team_name}")
            return []

        rows = tbody.find_all('tr')
        logger.info(f"Found {len(rows)} rows in mod-roster table for {team_name}")

        for row in rows:
            try:
                cells = row.find_all(['td', 'th'])
                if not cells or len(cells) < 2:
                    continue

                # Extract Name (with URL) - name is typically in a th with class="name"
                name = ''
                profile_url = ''
                if 'name' in header_map and header_map['name'] < len(cells):
                    name_cell = cells[header_map['name']]
                    name_link = name_cell.find('a', href=True)
                    if name_link:
                        name = FieldExtractors.clean_text(name_link.get_text())
                        href = name_link['href']
                        if href.startswith('http'):
                            profile_url = href
                        else:
                            profile_url = f"https://{domain}{href}" if href.startswith('/') else f"https://{domain}/{href}"

                if not name or name.lower() == 'null':
                    continue

                # Extract Jersey
                jersey = ''
                if 'jersey' in header_map and header_map['jersey'] < len(cells):
                    jersey_cell = cells[header_map['jersey']]
                    # Remove label spans if they exist
                    for label_span in jersey_cell.find_all('span', class_='label'):
                        label_span.decompose()
                    jersey = FieldExtractors.clean_text(jersey_cell.get_text())

                # Extract Position
                position = ''
                if 'position' in header_map and header_map['position'] < len(cells):
                    pos_cell = cells[header_map['position']]
                    # Remove label spans if they exist
                    for label_span in pos_cell.find_all('span', class_='label'):
                        label_span.decompose()
                    position = FieldExtractors.extract_position(pos_cell.get_text())

                # Extract Height
                height = ''
                if 'height' in header_map and header_map['height'] < len(cells):
                    height_cell = cells[header_map['height']]
                    # Remove label spans if they exist
                    for label_span in height_cell.find_all('span', class_='label'):
                        label_span.decompose()
                    height = FieldExtractors.extract_height(height_cell.get_text())

                # Extract Year/Class
                year = ''
                if 'year' in header_map and header_map['year'] < len(cells):
                    year_cell = cells[header_map['year']]
                    # Remove label spans if they exist
                    for label_span in year_cell.find_all('span', class_='label'):
                        label_span.decompose()
                    year = FieldExtractors.normalize_academic_year(year_cell.get_text())

                # Extract Hometown / High School
                hometown = ''
                high_school = ''
                if 'hometown' in header_map and header_map['hometown'] < len(cells):
                    hometown_cell = cells[header_map['hometown']]
                    # Remove label spans if they exist
                    for label_span in hometown_cell.find_all('span', class_='label'):
                        label_span.decompose()
                    hometown_hs = FieldExtractors.clean_text(hometown_cell.get_text())
                    if ' / ' in hometown_hs:
                        hometown, high_school = hometown_hs.split(' / ', 1)
                    else:
                        hometown = hometown_hs

                # Schools listed in their own columns
                schools = {'high_school': high_school, 'previous_school': ''}
                for field_name in schools:
                    if field_name in header_map and header_map[field_name] < len(cells):
                        school_cell = cells[header_map[field_name]]
                        for label_span in school_cell.find_all('span', class_='label'):
                            label_span.decompose()
                        schools[field_name] = (FieldExtractors.clean_text(school_cell.get_text())
                                               or schools[field_name])

                # Create Player object
                player = Player(
                    team_id=team_id,
                    team=team_name,
                    season=season,
                    division=division,
                    name=name,
                    jersey=jersey,
                    position=position,
                    height=height,
                    year=year,
                    major='',
                    hometown=hometown,
                    high_school=schools['high_school'],
                    previous_school=schools['previous_school'],
                    url=profile_url
                )

                players.append(player)

            except Exception as e:
                logger.warning(f"Error parsing mod-roster row for {team_name}: {e}")
                continue

        return players

    def _extract_players_from_data_field_table(self, html, team_id: int, team_name: str, season: str, division: str, base_url: str) -> List[Player]:
        """
        Extract players from data-field table format

        Used by schools like Bridgeport that use data-field-label and data-field attributes
        on th and td elements. Headers have data-field-label attributes, and data cells
        have data-field attributes with field names like "number", "first_name:last_name", etc.

        Args:
            html: BeautifulSoup parsed HTML
            team_id: NCAA team ID
            team_name: Team name
            season: Season string
            division: Division
            base_url: Base URL for constructing profile URLs

        Returns:
            List of Player objects
        """
        players = []

        # Find any table with data-field-label headers
        table = None
        for t in html.find_all('table'):
            if t.find('th', attrs={'data-field-label': True}):
                table = t
                break

        if not table:
            logger.warning(f"No data-field table found for {team_name}")
            return []

        # Extract headers using data-field-label
        headers = table.find_all('th', attrs={'data-field-label': True})
        if not headers:
            logger.warning(f"No data-field headers found for {team_name}")
            return []

        # Build header mapping
        header_map = {}
        for i, header in enumerate(headers):
            label = header.get('data-field-label', '').strip().lower()
            if 'no.' in label or 'number' in label or label == '#':
                header_map['jersey'] = i
            elif 'name' in label:
                header_map['name'] = i
            elif 'pos' in label:
                header_map['position'] = i
            elif 'cl.' in label or 'class' in label or 'year' in label or 'yr' in label:
                header_map['year'] = i
            elif 'ht.' in label or 'height' in label:
                header_map['height'] = i
            elif 'wt.' in label or 'weight' in label:
                header_map['weight'] = i
            elif 'hometown' in label or 'home' in label:
                header_map['hometown'] = i
            elif 'high' in label and 'school' in label:
                header_map['high_school'] = i
            elif 'previous' in label and ('college' in label or 'school' in label):
                header_map['previous_school'] = i
            elif label.startswith('major'):
                header_map['major'] = i

        logger.info(f"data-field headers for {team_name}: {header_map}")

        # Extract base domain for URLs
        extracted = tldextract.extract(base_url)
        domain = f"{extracted.domain}.{extracted.suffix}"
        if extracted.subdomain:
            domain = f"{extracted.subdomain}.{domain}"

        # Extract rows from tbody
        tbody = table.find('tbody')
        if not tbody:
            logger.warning(f"No tbody found in data-field table for {team_name}")
            return []

        rows = tbody.find_all('tr')
        logger.info(f"Found {len(rows)} rows in data-field table for {team_name}")

        for row in rows:
            try:
                cells = row.find_all(['td', 'th'])
                if not cells or len(cells) < 2:
                    continue

                # Extract Name (with URL)
                name = ''
                profile_url = ''
                if 'name' in header_map and header_map['name'] < len(cells):
                    name_cell = cells[header_map['name']]
                    # Look for links - there may be multiple (image link, name link, etc.)
                    # We want the link with actual name text content
                    name_link = None
                    for link in name_cell.find_all('a', href=True):
                        link_text = link.get_text().strip()
                        # Skip image links and other empty links
                        if len(link_text) > 2:  # Name should be more than 2 chars
                            name_link = link
                            break
                    
                    if name_link:
                        name_text = name_link.get_text()
                        # Handle multi-line names with whitespace
                        name = FieldExtractors.clean_text(name_text)
                        href = name_link['href']
                        if href.startswith('http'):
                            profile_url = href
                        else:
                            profile_url = f"https://{domain}{href}" if href.startswith('/') else f"https://{domain}/{href}"
                    else:
                        # Fallback to cell text if no link found
                        name = FieldExtractors.clean_text(name_cell.get_text())

                if not name or name.lower() == 'null':
                    continue

                # Extract Jersey
                jersey = ''
                if 'jersey' in header_map and header_map['jersey'] < len(cells):
                    jersey_cell = cells[header_map['jersey']]
                    # Remove label spans if they exist
                    for label_span in jersey_cell.find_all('span', class_='label'):
                        label_span.decompose()
                    jersey = FieldExtractors.clean_text(jersey_cell.get_text())

                # Extract Position
                position = ''
                if 'position' in header_map and header_map['position'] < len(cells):
                    pos_cell = cells[header_map['position']]
                    # Remove label spans if they exist
                    for label_span in pos_cell.find_all('span', class_='label'):
                        label_span.decompose()
                    position = FieldExtractors.extract_position(pos_cell.get_text())

                # Extract Height
                height = ''
                if 'height' in header_map and header_map['height'] < len(cells):
                    height_cell = cells[header_map['height']]
                    # Remove label spans if they exist
                    for label_span in height_cell.find_all('span', class_='label'):
                        label_span.decompose()
                    height = FieldExtractors.extract_height(height_cell.get_text())

                # Extract Year/Class
                year = ''
                if 'year' in header_map and header_map['year'] < len(cells):
                    year_cell = cells[header_map['year']]
                    # Remove label spans if they exist
                    for label_span in year_cell.find_all('span', class_='label'):
                        label_span.decompose()
                    year = FieldExtractors.normalize_academic_year(year_cell.get_text())

                # Extract Hometown / High School
                hometown = ''
                high_school = ''
                if 'hometown' in header_map and header_map['hometown'] < len(cells):
                    hometown_cell = cells[header_map['hometown']]
                    # Remove label spans if they exist
                    for label_span in hometown_cell.find_all('span', class_='label'):
                        label_span.decompose()
                    hometown_hs = FieldExtractors.clean_text(hometown_cell.get_text())
                    if ' / ' in hometown_hs:
                        hometown, high_school = hometown_hs.split(' / ', 1)
                    else:
                        hometown = hometown_hs

                # Extract High School (if in separate column)
                if not high_school and 'high_school' in header_map and header_map['high_school'] < len(cells):
                    hs_cell = cells[header_map['high_school']]
                    # Remove label spans if they exist
                    for label_span in hs_cell.find_all('span', class_='label'):
                        label_span.decompose()
                    high_school = FieldExtractors.clean_text(hs_cell.get_text())

                # Extract Previous School
                previous_school = ''
                if 'previous_school' in header_map and header_map['previous_school'] < len(cells):
                    prev_cell = cells[header_map['previous_school']]
                    # Remove label spans if they exist
                    for label_span in prev_cell.find_all('span', class_='label'):
                        label_span.decompose()
                    previous_school = FieldExtractors.clean_text(prev_cell.get_text())

                major = ''
                if 'major' in header_map and header_map['major'] < len(cells):
                    major_cell = cells[header_map['major']]
                    for label_span in major_cell.find_all('span', class_='label'):
                        label_span.decompose()
                    major = FieldExtractors.clean_text(major_cell.get_text())

                # Create Player object
                player = Player(
                    team_id=team_id,
                    team=team_name,
                    season=season,
                    division=division,
                    name=name,
                    jersey=jersey,
                    position=position,
                    height=height,
                    year=year,
                    major=major,
                    hometown=hometown,
                    high_school=high_school,
                    previous_school=previous_school,
                    url=profile_url
                )

                players.append(player)

            except Exception as e:
                logger.warning(f"Error parsing data-field row for {team_name}: {e}")
                continue

        return players

    def _extract_players_from_list_items(self, html, team_id: int, team_name: str, season: str, division: str, base_url: str) -> List[Player]:
        """
        Extract players from Sidearm list-item format (used by Bradley and similar schools)

        This format uses <li class="sidearm-roster-list-item"> with nested divs containing player data

        Args:
            html: BeautifulSoup parsed HTML
            team_id: NCAA team ID
            team_name: Team name
            season: Season string
            division: Division
            base_url: Base URL for constructing profile URLs

        Returns:
            List of Player objects
        """
        players = []

        # Find all roster list items
        roster_items = html.find_all('li', class_='sidearm-roster-list-item')

        # Extract base domain for URLs
        extracted = tldextract.extract(base_url)
        domain = f"{extracted.domain}.{extracted.suffix}"
        if extracted.subdomain:
            domain = f"{extracted.subdomain}.{domain}"

        for item in roster_items:
            try:
                # Find the link element which contains most of the data
                link_elem = item.find('div', class_='sidearm-roster-list-item-link')
                if not link_elem:
                    continue

                # Jersey number - in photo div, inside a span
                jersey = ''
                photo_number = item.find('div', class_='sidearm-roster-list-item-photo-number')
                if photo_number:
                    number_span = photo_number.find('span')
                    if number_span:
                        jersey = FieldExtractors.clean_text(number_span.get_text())
                    else:
                        jersey = FieldExtractors.clean_text(photo_number.get_text())

                # Name and URL - in name div
                name = ''
                profile_url = ''
                name_elem = item.find('div', class_='sidearm-roster-list-item-name')
                if name_elem:
                    name_link = name_elem.find('a', href=True)
                    if name_link:
                        name = FieldExtractors.clean_text(name_link.get_text())
                        href = name_link['href']
                        if href.startswith('http'):
                            profile_url = href
                        else:
                            profile_url = f"https://{domain}{href}" if href.startswith('/') else f"https://{domain}/{href}"
                    else:
                        # Sometimes name is just in the div without a link
                        name = FieldExtractors.clean_text(name_elem.get_text())

                if not name:
                    logger.warning(f"No name found for player in {team_name}")
                    continue

                # Position and other metadata - use specific classes
                position = ''
                year = ''
                height = ''
                hometown = ''
                high_school = ''
                previous_school = ''

                # Position
                pos_elem = item.find('span', class_='sidearm-roster-list-item-position')
                if pos_elem:
                    position = FieldExtractors.extract_position(pos_elem.get_text())

                # Fallback: look for any span with position-related class name
                if not position:
                    all_spans = item.find_all('span')
                    for span in all_spans:
                        span_class = ' '.join(span.get('class', [])).lower()
                        if 'position' in span_class or 'pos' in span_class:
                            position = FieldExtractors.extract_position(span.get_text())
                            if position:  # Found valid position
                                break

                # If still no position, look for any div with position-related class
                if not position:
                    all_divs = item.find_all('div')
                    for div in all_divs:
                        div_class = ' '.join(div.get('class', [])).lower()
                        if 'position' in div_class or 'pos' in div_class:
                            position = FieldExtractors.extract_position(div.get_text())
                            if position:  # Found valid position
                                break

                # Year/Class
                year_elem = item.find('span', class_='sidearm-roster-list-item-year')
                if year_elem:
                    year = FieldExtractors.normalize_academic_year(year_elem.get_text())

                # Height
                height_elem = item.find('span', class_='sidearm-roster-list-item-height')
                if height_elem:
                    height = FieldExtractors.extract_height(height_elem.get_text())

                # Hometown
                hometown_elem = item.find('div', class_='sidearm-roster-list-item-hometown')
                if hometown_elem:
                    hometown = FieldExtractors.clean_text(hometown_elem.get_text())

                # High school and Previous school
                # Can be in sidearm-roster-list-item-highschool span
                hs_elem = item.find('span', class_='sidearm-roster-list-item-highschool')
                if hs_elem:
                    hs_text = FieldExtractors.clean_text(hs_elem.get_text())
                    # Parse format like "Northern Guilford High School (USC Upstate)" or "(SIUE)"
                    if '(' in hs_text and ')' in hs_text:
                        # Split by parentheses
                        main_part = hs_text[:hs_text.index('(')].strip()
                        paren_part = hs_text[hs_text.index('(') + 1:hs_text.index(')')].strip()
                        
                        # Check if paren part looks like a college/university
                        college_indicators = ['University', 'College', 'State', 'Tech', 'Institute', 'Univ', 'U.', 'SC', 'NJIT', 'SIUE', 'DME', 'DePaul', 'Evansville', 'Bonaventure']
                        if any(indicator.lower() in paren_part.lower() for indicator in college_indicators):
                            # Paren part is previous school, main part is high school
                            if main_part:
                                high_school = main_part
                            previous_school = paren_part
                        else:
                            # Main part is high school, paren part is additional info (ignore)
                            high_school = main_part if main_part else paren_part
                    else:
                        high_school = hs_text

                # Check for explicit previous-school span (some sites have this)
                prev_elem = item.find('span', class_='sidearm-roster-list-item-previous-school')
                if prev_elem:
                    prev_text = FieldExtractors.clean_text(prev_elem.get_text())
                    if prev_text:
                        previous_school = prev_text

                # Create Player object
                player = Player(
                    team_id=team_id,
                    team=team_name,
                    season=season,
                    division=division,
                    name=name,
                    jersey=jersey,
                    position=position,
                    height=height,
                    year=year,
                    major='',  # Not typically available in list-item format
                    hometown=hometown,
                    high_school=high_school,
                    previous_school=previous_school,
                    url=profile_url
                )

                players.append(player)

            except Exception as e:
                logger.warning(f"Error parsing list-item in {team_name}: {e}")
                continue

        return players

    def _extract_players_from_card_items(self, html, team_id: int, team_name: str, season: str, division: str, base_url: str) -> List[Player]:
        """
        Extract players from sidearm-list-card-item format (used by Elmira and similar schools)

        This format uses <li class="sidearm-list-card-item"> with player data in card structure

        Args:
            html: BeautifulSoup parsed HTML
            team_id: NCAA team ID
            team_name: Team name
            season: Season string
            division: Division
            base_url: Base URL for constructing profile URLs

        Returns:
            List of Player objects
        """
        players = []

        # Find all card items
        card_items = html.find_all('li', class_='sidearm-list-card-item')

        # Extract base domain for URLs
        extracted = tldextract.extract(base_url)
        domain = f"{extracted.domain}.{extracted.suffix}"
        if extracted.subdomain:
            domain = f"{extracted.subdomain}.{domain}"

        for item in card_items:
            try:
                # Jersey number - in sidearm-roster-player-jersey span
                jersey = ''
                jersey_elem = item.find('span', class_='sidearm-roster-player-jersey')
                if jersey_elem:
                    jersey_span = jersey_elem.find('span')
                    if jersey_span:
                        jersey = FieldExtractors.extract_jersey_number(jersey_span.get_text())

                # Name and URL - in sidearm-roster-player-name link
                name = ''
                profile_url = ''
                name_elem = item.find('a', class_='sidearm-roster-player-name')
                if name_elem:
                    name = FieldExtractors.clean_text(name_elem.get_text())
                    if name_elem.get('href'):
                        href = name_elem['href']
                        if href.startswith('http'):
                            profile_url = href
                        else:
                            profile_url = f"https://{domain}{href}" if href.startswith('/') else f"https://{domain}/{href}"

                if not name:
                    continue

                # Position - in sidearm-roster-player-position-short div
                position = ''
                pos_elem = item.find('div', class_='sidearm-roster-player-position-short')
                if pos_elem:
                    position = FieldExtractors.extract_position(pos_elem.get_text())

                # Height, weight, year - often in combined div
                height = ''
                year = ''
                major = ''
                hwyr_elem = item.find('div', class_='sidearm-roster-details-height-weight-year-custom')
                year_elem = hwyr_elem and hwyr_elem.find(class_='sidearm-roster-player-academic-year')
                if year_elem:
                    # Labeled values: the div's text would append the major to
                    # the class ("5'7\" Jr. Biology").
                    year = FieldExtractors.normalize_academic_year(
                        FieldExtractors.clean_text(year_elem.get_text()))
                    height_elem = hwyr_elem.find(class_='sidearm-roster-player-height')
                    if height_elem:
                        height = FieldExtractors.extract_height(height_elem.get_text())
                    major_elem = hwyr_elem.find(class_=['sidearm-roster-player-major',
                                                        'sidearm-roster-player-player-major'])
                    if major_elem:
                        major = FieldExtractors.clean_text(major_elem.get_text())
                elif hwyr_elem:
                    text = hwyr_elem.get_text()
                    height = FieldExtractors.extract_height(text)
                    year = FieldExtractors.normalize_academic_year(text)

                # Hometown and schools - in combined div
                hometown = ''
                high_school = ''
                previous_school = ''
                hs_elem = item.find('div', class_='sidearm-roster-details-hometown-schools')
                labeled = [
                    hs_elem.find(class_=f'sidearm-roster-player-{name}') if hs_elem else None
                    for name in ('hometown', 'highschool', 'previous-school')
                ]
                if any(labeled):
                    # Each value has its own element; the div's text would run
                    # them together ("Prosper, Texas Prosper").
                    hometown, high_school, previous_school = (
                        FieldExtractors.clean_text(element.get_text()) if element else ''
                        for element in labeled
                    )
                elif hs_elem:
                    text = FieldExtractors.clean_text(hs_elem.get_text())
                    # Usually format like "City, State / High School"
                    if '/' in text:
                        parts = text.split('/', 1)
                        hometown = parts[0].strip()
                        high_school = parts[1].strip()
                    else:
                        hometown = text

                # Create Player object
                player = Player(
                    team_id=team_id,
                    team=team_name,
                    season=season,
                    division=division,
                    name=name,
                    jersey=jersey,
                    position=position,
                    height=height,
                    year=year,
                    major=major,
                    hometown=hometown,
                    high_school=high_school,
                    previous_school=previous_school,
                    url=profile_url
                )

                players.append(player)

            except Exception as e:
                logger.warning(f"Error parsing card-item in {team_name}: {e}")
                continue

        return players

    def _extract_players_from_table(self, html, team_id: int, team_name: str, season: str, division: str, base_url: str) -> List[Player]:
        """
        Extract players from table-based roster format (header-aware)

        Args:
            html: BeautifulSoup parsed HTML
            team_id: NCAA team ID
            team_name: Team name
            season: Season string
            division: Division
            base_url: Base URL for constructing profile URLs

        Returns:
            List of Player objects
        """
        players = []

        # Find the roster table (not coaching staff or other tables)
        # First, try to find Sidearm-specific rows
        table_rows = html.find_all('tr', class_='s-table-body__row')
        roster_table = None
        is_generic_table = False

        if table_rows:
            # Find the table that contains these rows
            for row in table_rows:
                table = row.find_parent('table')
                if table:
                    roster_table = table
                    break

        # If no Sidearm-specific rows, look for any table with roster-like headers
        if not roster_table:
            all_tables = html.find_all('table')
            for table in all_tables:
                # Check if table has header row with roster-like column names
                # First look in thead, then fall back to first row
                header_row = table.find('thead')
                if header_row:
                    header_row = header_row.find('tr')
                else:
                    header_row = table.find('tr')
                
                if header_row:
                    header_cells = header_row.find_all(['th', 'td'])
                    header_text = ' '.join([cell.get_text().strip().lower() for cell in header_cells])
                    # Look for roster-like headers (handle abbreviations like 'pos.' for 'position')
                    has_name = 'name' in header_text
                    has_position = 'position' in header_text or 'pos' in header_text
                    if has_name and has_position:
                        roster_table = table
                        is_generic_table = True
                        logger.info(f"Found generic roster table for {team_name}")
                        break

        if not roster_table:
            logger.warning(f"Could not find roster table for {team_name}")
            return []

        # Find table headers - different logic for Sidearm vs generic tables
        headers = []
        if is_generic_table:
            # For generic tables, get headers from thead if available, otherwise first row
            thead = roster_table.find('thead')
            if thead:
                first_row = thead.find('tr')
            else:
                first_row = roster_table.find('tr')
            
            if first_row:
                headers = first_row.find_all(['th', 'td'])
            if not headers:
                logger.warning(f"No table headers found in generic roster table for {team_name}")
                return []
        else:
            # For Sidearm tables, look for specific header class
            headers = roster_table.find_all('th', class_='s-table-header__column')
            if not headers:
                logger.warning(f"No table headers found in roster table for {team_name}")
                return []

        # Create header mapping (normalize header text)
        header_map = {}
        for i, header in enumerate(headers):
            header_text = header.get_text().strip().lower()
            # Map various header names to our fields
            if 'name' in header_text and 'first' not in header_text:
                header_map['name'] = i
            elif re.search(r'\bno\b|#|jersey|num', header_text):  # not "Major (Minor)"
                header_map['jersey'] = i
            elif 'pos' in header_text:
                header_map['position'] = i
            elif 'ht' in header_text or 'height' in header_text:
                header_map['height'] = i
            elif 'yr' in header_text or 'year' in header_text or 'class' in header_text or 'cl.' in header_text:
                header_map['year'] = i
            elif 'hometown' in header_text or 'home' in header_text:
                header_map['hometown'] = i
            elif 'high school' in header_text or 'highschool' in header_text:
                header_map['high_school'] = i
            elif 'previous' in header_text:
                header_map['previous_school'] = i

        logger.info(f"Table headers for {team_name}: {header_map}")

        # Filter table rows to only those in the roster table
        if is_generic_table:
            # For generic tables, get all rows from tbody if it exists, otherwise all rows except first
            tbody = roster_table.find('tbody')
            if tbody:
                table_rows = tbody.find_all('tr')
            else:
                all_rows = roster_table.find_all('tr')
                table_rows = all_rows[1:] if len(all_rows) > 1 else []
        else:
            # For Sidearm tables, look for specific row class
            table_rows = roster_table.find_all('tr', class_='s-table-body__row')
        logger.info(f"Found {len(table_rows)} table rows in roster table for {team_name}")

        # Extract base domain for URLs
        extracted = tldextract.extract(base_url)
        domain = f"{extracted.domain}.{extracted.suffix}"
        if extracted.subdomain:
            domain = f"{extracted.subdomain}.{domain}"

        for row in table_rows:
            try:
                # Get all cells (including both td and th for generic tables)
                all_cells = row.find_all(['td', 'th'])

                # Filter out hidden cells used for responsive design (d-md-none, d-none, etc.)
                # These create duplicate cells that break column index mapping
                cells = []
                for cell in all_cells:
                    cell_classes = cell.get('class', [])
                    # Skip cells that are hidden on desktop (d-md-none) or always hidden (d-none)
                    if 'd-md-none' in cell_classes:
                        continue
                    cells.append(cell)

                if len(cells) < 3:  # Need at least some basic data
                    continue

                # Extract Name (with URL)
                name = ''
                profile_url = ''
                if 'name' in header_map:
                    name_cell = cells[header_map['name']]
                    name_link = name_cell.find('a', href=True)
                    if name_link:
                        name = FieldExtractors.clean_text(name_link.get_text())
                        href = name_link['href']
                        if href.startswith('http'):
                            profile_url = href
                        else:
                            profile_url = f"https://{domain}{href}" if href.startswith('/') else f"https://{domain}/{href}"
                    else:
                        name = FieldExtractors.clean_text(name_cell.get_text())

                if not name or name.lower() == 'null':
                    continue

                # Extract Jersey
                jersey = ''
                if 'jersey' in header_map:
                    jersey_cell = cells[header_map['jersey']]
                    # Remove label spans if they exist
                    for label_span in jersey_cell.find_all('span', class_='label'):
                        label_span.decompose()
                    jersey = FieldExtractors.clean_text(jersey_cell.get_text())

                # Extract Position
                position = ''
                if 'position' in header_map:
                    pos_cell = cells[header_map['position']]
                    # Remove label spans if they exist
                    for label_span in pos_cell.find_all('span', class_='label'):
                        label_span.decompose()
                    position = FieldExtractors.extract_position(pos_cell.get_text())

                # Extract Height
                height = ''
                if 'height' in header_map:
                    height_cell = cells[header_map['height']]
                    # Remove label spans if they exist
                    for label_span in height_cell.find_all('span', class_='label'):
                        label_span.decompose()
                    height = FieldExtractors.extract_height(height_cell.get_text())

                # Extract Year/Class
                year = ''
                if 'year' in header_map:
                    year_cell = cells[header_map['year']]
                    # Remove label spans if they exist
                    for label_span in year_cell.find_all('span', class_='label'):
                        label_span.decompose()
                    year = FieldExtractors.normalize_academic_year(year_cell.get_text())

                # Extract Hometown / High School
                hometown = ''
                high_school = ''
                if 'hometown' in header_map:
                    hometown_cell = cells[header_map['hometown']]
                    # Remove label spans if they exist
                    for label_span in hometown_cell.find_all('span', class_='label'):
                        label_span.decompose()
                    hometown_hs = FieldExtractors.clean_text(hometown_cell.get_text())
                    if ' / ' in hometown_hs:
                        hometown, high_school = hometown_hs.split(' / ', 1)
                    else:
                        hometown = hometown_hs

                # If high_school has its own column, use that instead
                if 'high_school' in header_map:
                    hs_cell = cells[header_map['high_school']]
                    for label_span in hs_cell.find_all('span', class_='label'):
                        label_span.decompose()
                    high_school = FieldExtractors.clean_text(hs_cell.get_text())

                # Extract Previous School
                previous_school = ''
                if 'previous_school' in header_map:
                    prev_cell = cells[header_map['previous_school']]
                    for label_span in prev_cell.find_all('span', class_='label'):
                        label_span.decompose()
                    previous_school = FieldExtractors.clean_text(prev_cell.get_text())

                # Create Player object
                player = Player(
                    team_id=team_id,
                    team=team_name,
                    season=season,
                    division=division,
                    name=name,
                    jersey=jersey,
                    position=position,
                    height=height,
                    year=year,
                    major='',  # Not available in table format
                    hometown=hometown,
                    high_school=high_school,
                    previous_school=previous_school,
                    url=profile_url
                )

                players.append(player)

            except Exception as e:
                logger.warning(f"Error parsing table row in {team_name}: {e}")
                continue

        return players

    def _extract_players_from_presto_table(self, html, team_id: int, team_name: str, season: str, division: str, base_url: str) -> List[Player]:
        """
        Extract players from PrestoSports data-label table format

        PrestoSports uses <td data-label="..."> attributes instead of Sidearm's structure.
        Example: <td data-label="No.">5</td>

        Args:
            html: BeautifulSoup parsed HTML
            team_id: NCAA team ID
            team_name: Team name
            season: Season string
            division: Division
            base_url: Base URL for constructing profile URLs

        Returns:
            List of Player objects
        """
        players = []

        # Find all table rows (each row is a player)
        rows = html.find_all('tr')

        for row in rows:
            try:
                # Look for cells with data-label attributes
                cells_with_labels = row.find_all('td', attrs={'data-label': True})

                if not cells_with_labels or len(cells_with_labels) < 3:
                    continue  # Skip header rows or empty rows

                # Extract data by data-label attribute
                data = {}
                for cell in cells_with_labels:
                    label = cell.get('data-label', '').strip().lower()
                    # Get text content, excluding label spans
                    # Look for nested label span and exclude it
                    label_spans = cell.find_all('span', class_='label')
                    if label_spans:
                        # Get all text except from label spans
                        cell_copy = str(cell)
                        from bs4 import BeautifulSoup
                        cell_soup = BeautifulSoup(cell_copy, 'html.parser')
                        for span in cell_soup.find_all('span', class_='label'):
                            span.decompose()
                        value = FieldExtractors.clean_text(cell_soup.get_text())
                    else:
                        value = FieldExtractors.clean_text(cell.get_text())
                    data[label] = value

                # Also check for name in <th> with data-label
                name_header = row.find('th', attrs={'data-label': True})
                if name_header:
                    label = name_header.get('data-label', '').strip().lower()
                    # Get first non-empty anchor tag for name (skip image links)
                    all_links = name_header.find_all('a')
                    name_found = False
                    for link in all_links:
                        link_text = FieldExtractors.clean_text(link.get_text())
                        if link_text:  # Skip empty links (e.g., image links)
                            data[label] = link_text
                            name_found = True
                            break
                    if not name_found:
                        data[label] = FieldExtractors.clean_text(name_header.get_text())

                # Map data-label values to player fields
                name = data.get('name', '')
                jersey = data.get('no.', data.get('no', data.get('#', '')))
                position = FieldExtractors.extract_position(
                    data.get('pos.', data.get('pos', data.get('position', ''))))
                height = FieldExtractors.extract_height(data.get('ht.', data.get('ht', data.get('height', ''))))
                year = FieldExtractors.normalize_academic_year(data.get('cl.', data.get('class', data.get('year', ''))))

                # Hometown/High School might be combined
                hometown_raw = data.get('hometown/last school', data.get('hometown', data.get('hometown/high school', '')))
                high_school = data.get('high school', data.get('last school', ''))
                hometown = ''

                # If combined field, try to split
                if hometown_raw and '/' in hometown_raw:
                    parts = hometown_raw.split('/')
                    hometown = parts[0].strip()
                    if not high_school:
                        high_school = parts[1].strip() if len(parts) > 1 else ''
                else:
                    hometown = hometown_raw

                # Previous school
                previous_school = data.get('previous school', data.get('last school', ''))

                # Skip if no name
                if not name:
                    continue

                # Extract profile URL from name link
                profile_url = ''
                name_link = None
                if name_header:
                    name_link = name_header.find('a')
                else:
                    # Search in cells for name link
                    for cell in cells_with_labels:
                        if data.get(cell.get('data-label', '').strip().lower()) == name:
                            name_link = cell.find('a')
                            if name_link:
                                break

                if name_link and name_link.get('href'):
                    href = name_link.get('href')
                    if href.startswith('http'):
                        profile_url = href
                    else:
                        profile_url = URLBuilder.extract_base_url(base_url) + href

                # Create Player object
                player = Player(
                    team_id=team_id,
                    team=team_name,
                    season=season,
                    division=division,
                    name=name,
                    jersey=jersey,
                    position=position,
                    height=height,
                    year=year,
                    major='',  # Not typically available in PrestoSports
                    hometown=hometown,
                    high_school=high_school,
                    previous_school=previous_school,
                    url=profile_url
                )

                players.append(player)

            except Exception as e:
                logger.warning(f"Error parsing PrestoSports row in {team_name}: {e}")
                continue

        return players

    def _extract_players_from_cards(self, html, team_id: int, team_name: str, season: str, division: str, base_url: str) -> List[Player]:
        """
        Extract players from Sidearm card-based layout (s-person-card divs)

        Used by some Sidearm sites like Davidson that display rosters as cards
        instead of lists or tables.

        Args:
            html: BeautifulSoup parsed HTML
            team_id: NCAA team ID
            team_name: Team name
            season: Season string
            division: Division
            base_url: Base URL for constructing profile URLs

        Returns:
            List of Player objects
        """
        players = []

        # Find all person cards
        cards = html.find_all('div', class_='s-person-card')

        for card in cards:
            try:
                # Extract name
                name_elem = card.find('div', class_='s-person-details__personal-single-line')
                name = FieldExtractors.clean_text(name_elem.get_text()) if name_elem else ''

                # Extract jersey from thumbnail text (e.g., "Jersey Number 0")
                jersey = ''
                thumbnail = card.find('div', class_='s-person-details__thumbnail')
                if thumbnail:
                    thumbnail_text = thumbnail.get_text()
                    if 'Jersey Number' in thumbnail_text:
                        jersey = thumbnail_text.replace('Jersey Number', '').strip()

                # Extract bio stats (position, year, height, weight)
                bio_stats = card.find_all('span', class_='s-person-details__bio-stats-item')
                position = ''
                year = ''
                height = ''

                for stat in bio_stats:
                    stat_text = stat.get_text().strip()
                    if stat_text.startswith('Position'):
                        position = FieldExtractors.extract_position(stat_text.replace('Position', '').strip())
                    elif stat_text.startswith('Academic Year'):
                        year = FieldExtractors.normalize_academic_year(stat_text.replace('Academic Year', '').strip())
                    elif stat_text.startswith('Height'):
                        height = FieldExtractors.extract_height(stat_text.replace('Height', '').strip())

                # Extract location info (hometown, high school)
                hometown = ''
                high_school = ''
                location_items = card.find_all('span', class_='s-person-card__content__person__location-item')
                for item in location_items:
                    item_text = item.get_text().strip()
                    if item_text.startswith('Hometown'):
                        hometown = item_text.replace('Hometown', '').strip()
                    elif item_text.startswith('Last School'):
                        high_school = item_text.replace('Last School', '').strip()

                # Extract profile URL
                profile_url = ''
                cta_link = card.find('a', href=True)
                if cta_link:
                    href = cta_link['href']
                    if href.startswith('http'):
                        profile_url = href
                    else:
                        extracted = tldextract.extract(base_url)
                        domain = f"{extracted.domain}.{extracted.suffix}"
                        if extracted.subdomain:
                            domain = f"{extracted.subdomain}.{domain}"
                        profile_url = f"https://{domain}{href}" if href.startswith('/') else f"https://{domain}/{href}"

                # Skip if no name or no jersey (staff members typically don't have jersey numbers)
                if not name or not jersey:
                    continue

                # Create Player object
                player = Player(
                    team_id=team_id,
                    team=team_name,
                    season=season,
                    division=division,
                    name=name,
                    jersey=jersey,
                    position=position,
                    height=height,
                    year=year,
                    major='',  # Not available in card format
                    hometown=hometown,
                    high_school=high_school,
                    previous_school='',  # Not available in card format
                    url=profile_url
                )

                players.append(player)

            except Exception as e:
                logger.warning(f"Error parsing card in {team_name}: {e}")
                continue

        return players

    def _extract_players_from_generic_cards(self, html, team_id: int, team_name: str, season: str, division: str, base_url: str) -> List[Player]:
        """
        Extract players from generic card-based layout (player-card divs)

        Used by schools like Goucher and Carlow that use a simple card structure with
        <div class="player-card"> containing player information

        Args:
            html: BeautifulSoup parsed HTML
            team_id: NCAA team ID
            team_name: Team name
            season: Season string
            division: Division
            base_url: Base URL for constructing profile URLs

        Returns:
            List of Player objects
        """
        players = []

        # Find all player cards - look for exact class 'player-card' to avoid matching wrapper/footer
        cards = html.find_all('div', class_=lambda x: 'player-card' in x.split() if x else False)

        # Extract base domain for URLs
        extracted = tldextract.extract(base_url)
        domain = f"{extracted.domain}.{extracted.suffix}"
        if extracted.subdomain:
            domain = f"{extracted.subdomain}.{domain}"

        for card in cards:
            try:
                # Find link first (needed for both name and URL)
                name_link = card.find('a', href=True)

                # Extract name - check for firstname/lastname structure first
                name = ''
                firstname_elem = card.find('span', class_='firstname')
                lastname_elem = card.find('span', class_='lastname')
                if firstname_elem and lastname_elem:
                    firstname = FieldExtractors.clean_text(firstname_elem.get_text())
                    lastname = FieldExtractors.clean_text(lastname_elem.get_text())
                    name = f"{firstname} {lastname}"

                # Fallback: look for name in link
                if not name and name_link:
                    name_span = name_link.find('span', class_='name')
                    if name_span:
                        name = FieldExtractors.clean_text(name_span.get_text())
                    else:
                        name = FieldExtractors.clean_text(name_link.get_text())

                # Final fallback: any header element
                if not name:
                    for tag in ['h2', 'h3', 'h4']:
                        name_elem = card.find(tag)
                        if name_elem:
                            name = FieldExtractors.clean_text(name_elem.get_text())
                            if name and len(name) > 3:  # Basic validation
                                break

                if not name:
                    continue

                # Extract jersey number - look for specific classes and patterns
                jersey = ''
                # Try 'number' class first (Goucher uses this)
                number_elem = card.find('span', class_='number')
                if number_elem:
                    jersey = FieldExtractors.extract_jersey_number(number_elem.get_text())
                else:
                    # Try generic jersey class
                    jersey_elem = card.find(class_=lambda x: x and 'jersey' in x.lower() if x else False)
                    if jersey_elem:
                        jersey = FieldExtractors.extract_jersey_number(jersey_elem.get_text())
                    else:
                        # Look for any number in the card
                        card_text = card.get_text()
                        jersey = FieldExtractors.extract_jersey_number(card_text)

                # Check for bio-attr-short structure (Carlow uses this)
                # Contains 3 spans in order: position, year, height
                bio_attr = card.find('div', class_='bio-attr-short')
                position = ''
                year = ''
                height = ''

                if bio_attr:
                    spans = bio_attr.find_all('span', class_='text-muted')
                    if len(spans) >= 1:
                        position = FieldExtractors.extract_position(spans[0].get_text())
                    if len(spans) >= 2:
                        year = FieldExtractors.normalize_academic_year(spans[1].get_text())
                    if len(spans) >= 3:
                        height = FieldExtractors.extract_height(spans[2].get_text())

                # If bio-attr-short didn't provide data, try individual element extraction
                if not position:
                    pos_elem = card.find(class_=lambda x: x and 'position' in x.lower() if x else False)
                    if pos_elem:
                        position = FieldExtractors.extract_position(pos_elem.get_text())
                    else:
                        # Try to find position in text
                        card_text = card.get_text()
                        position = FieldExtractors.extract_position(card_text)

                if not year:
                    year_elem = card.find(class_=lambda x: x and ('year' in x.lower() or 'class' in x.lower()) if x else False)
                    if year_elem:
                        year = FieldExtractors.normalize_academic_year(year_elem.get_text())
                    else:
                        # Try to find year in text
                        card_text = card.get_text()
                        year = FieldExtractors.normalize_academic_year(card_text)

                if not height:
                    height_elem = card.find(class_=lambda x: x and 'height' in x.lower() if x else False)
                    if height_elem:
                        height = FieldExtractors.extract_height(height_elem.get_text())
                    else:
                        # Try to find height in text
                        card_text = card.get_text()
                        height = FieldExtractors.extract_height(card_text)

                # Extract hometown and high school from bio-data section (Goucher uses this)
                hometown = ''
                high_school = ''
                previous_school = ''

                bio_data = card.find('div', class_='bio-data')
                if bio_data:
                    # Parse list items with labels
                    list_items = bio_data.find_all('li')
                    for item in list_items:
                        item_text = item.get_text()
                        if 'Hometown:' in item_text:
                            # Remove the label and get the value
                            label_span = item.find('span', class_='fw-bold')
                            if label_span:
                                label_span.decompose()
                            hometown = FieldExtractors.clean_text(item.get_text())
                        elif 'Highschool:' in item_text or 'High School:' in item_text:
                            label_span = item.find('span', class_='fw-bold')
                            if label_span:
                                label_span.decompose()
                            high_school = FieldExtractors.clean_text(item.get_text())
                        elif 'Previous School:' in item_text or 'Prior School:' in item_text:
                            label_span = item.find('span', class_='fw-bold')
                            if label_span:
                                label_span.decompose()
                            previous_school = FieldExtractors.clean_text(item.get_text())

                # Fallback: try class-based search if bio-data didn't work
                if not hometown:
                    hometown_elem = card.find(class_=lambda x: x and 'hometown' in x.lower() if x else False)
                    if hometown_elem:
                        hometown = FieldExtractors.clean_text(hometown_elem.get_text())

                if not high_school:
                    hs_elem = card.find(class_=lambda x: x and 'school' in x.lower() if x else False)
                    if hs_elem:
                        high_school = FieldExtractors.clean_text(hs_elem.get_text())

                # Extract profile URL
                profile_url = ''
                if name_link:
                    href = name_link['href']
                    if href.startswith('http'):
                        profile_url = href
                    else:
                        profile_url = f"https://{domain}{href}" if href.startswith('/') else f"https://{domain}/{href}"

                # Create Player object
                player = Player(
                    team_id=team_id,
                    team=team_name,
                    season=season,
                    division=division,
                    name=name,
                    jersey=jersey,
                    position=position,
                    height=height,
                    year=year,
                    major='',
                    hometown=hometown,
                    high_school=high_school,
                    previous_school=previous_school,
                    url=profile_url
                )

                players.append(player)

            except Exception as e:
                logger.warning(f"Error parsing generic card in {team_name}: {e}")
                continue

        return players

    def _extract_players_from_wmt(self, html, team_id: int, team_name: str, season: str, division: str, base_url: str) -> List[Player]:
        """
        Extract players from WMT Digital roster format (roster__item divs)

        Used by schools like Virginia that use WMT Digital platform with
        <div class="roster__item"> structure and schema.org itemprops

        Args:
            html: BeautifulSoup parsed HTML
            team_id: NCAA team ID
            team_name: Team name
            season: Season string
            division: Division
            base_url: Base URL for constructing profile URLs

        Returns:
            List of Player objects
        """
        players = []

        # Find all roster items
        roster_items = html.find_all('div', class_='roster__item')

        for item in roster_items:
            try:
                # Name - in itemprop="name" span with content attribute
                name = ''
                name_elem = item.find('span', itemprop='name')
                if name_elem and name_elem.get('content'):
                    name = name_elem['content'].strip()

                if not name:
                    continue

                # Jersey number - try two formats:
                # Virginia: in roster__image div > span
                # Kentucky: in roster-item__inner > span.roster-item__number
                jersey = ''
                
                # Try Virginia format first
                image_div = item.find('div', class_='roster__image')
                if image_div:
                    jersey_span = image_div.find('span')
                    if jersey_span:
                        jersey = jersey_span.get_text().strip()
                
                # Try Kentucky format if not found
                if not jersey:
                    number_span = item.find('span', class_='roster-item__number')
                    if number_span:
                        jersey = number_span.get_text().strip()

                # Profile URL - in roster__image div > a (Virginia) or main item > a (Kentucky)
                profile_url = ''
                if image_div:
                    link = image_div.find('a', href=True)
                    if link:
                        href = link['href']
                        if href.startswith('http'):
                            profile_url = href
                        else:
                            # Extract base domain
                            extracted = tldextract.extract(base_url)
                            domain = f"{extracted.domain}.{extracted.suffix}"
                            if extracted.subdomain:
                                domain = f"{extracted.subdomain}.{domain}"
                            profile_url = f"https://{domain}{href}" if href.startswith('/') else f"https://{domain}/{href}"
                
                # Try Kentucky format if not found
                if not profile_url:
                    link = item.find('a', href=True)
                    if link:
                        href = link['href']
                        if href.startswith('http'):
                            profile_url = href
                        else:
                            # Extract base domain
                            extracted = tldextract.extract(base_url)
                            domain = f"{extracted.domain}.{extracted.suffix}"
                            if extracted.subdomain:
                                domain = f"{extracted.subdomain}.{domain}"
                            profile_url = f"https://{domain}{href}" if href.startswith('/') else f"https://{domain}/{href}"

                # Other details are in roster__title and roster__description divs (Virginia)
                # OR in roster-item__info paragraph (Kentucky)
                # Title typically has position
                position = ''
                year = ''
                title_div = item.find('div', class_='roster__title')
                if title_div:
                    title_text = title_div.get_text()
                    position = FieldExtractors.extract_position(title_text)

                # Try Kentucky format first (simpler)
                height = ''
                hometown = ''
                high_school = ''
                previous_school = ''
                
                # Kentucky format: <p class="roster-item__info">
                info_p = item.find('p', class_='roster-item__info')
                if info_p:
                    info_text = info_p.get_text(strip=True)
                    # Format: "Goalkeeper - 6'4" 185 lbs" or similar
                    # Extract position and dimensions
                    if '-' in info_text:
                        parts = info_text.split('-')
                        if not position and len(parts) > 0:
                            position = FieldExtractors.extract_position(parts[0].strip())
                        if len(parts) > 1:
                            # Parse dimensions: "6'4" 185 lbs" or "6'4" 185"
                            dims = parts[1].strip()
                            height = FieldExtractors.extract_height(dims)
                else:
                    # Virginia format: Description div has <p> tags
                    description_div = item.find('div', class_='roster__description')
                    if description_div:
                        p_tags = description_div.find_all('p')
                        
                        # First <p>: height / weight / year
                        if len(p_tags) > 0:
                            first_p = p_tags[0].get_text(strip=True)
                            # Split by / to get components
                            parts = [p.strip() for p in first_p.split('/')]
                            if len(parts) >= 1:
                                # First part should be height
                                height = FieldExtractors.extract_height(parts[0])
                            # Weight is parts[1], we skip it
                            if len(parts) >= 3:
                                # Third part is year
                                year_candidate = FieldExtractors.normalize_academic_year(parts[2])
                                if year_candidate:
                                    year = year_candidate
                        
                        # Second <p>: hometown / high school or club / previous school
                        if len(p_tags) > 1:
                            second_p = p_tags[1].get_text(strip=True)
                            # Remove social media links
                            second_p = re.sub(r'@\w+.*$', '', second_p).strip()
                            # Split by /
                            location_parts = [p.strip() for p in second_p.split('/') if p.strip()]
                            
                            if len(location_parts) >= 1:
                                hometown = location_parts[0]
                            if len(location_parts) >= 2:
                                # Could be high school or club
                                high_school = location_parts[1]
                            if len(location_parts) >= 3:
                                # Previous school/college
                                previous_school = location_parts[2]

                # Create Player object
                player = Player(
                    team_id=team_id,
                    team=team_name,
                    season=season,
                    division=division,
                    name=name,
                    jersey=jersey,
                    position=position,
                    height=height,
                    year=year,
                    major='',  # Not available in WMT format
                    hometown=hometown,
                    high_school=high_school,
                    previous_school=previous_school,
                    url=profile_url
                )

                players.append(player)

            except Exception as e:
                logger.warning(f"Error parsing WMT roster item in {team_name}: {e}")
                continue

        return players

    def _enhance_kentucky_player_data(self, players: List[Player]) -> List[Player]:
        """
        Enhance Kentucky player data by fetching individual bio pages
        
        Kentucky's roster page doesn't include hometown, high school, class, or URLs.
        This method fetches those details from individual player bio pages.
        
        Args:
            players: List of Player objects to enhance
            
        Returns:
            Enhanced list of Player objects with additional data
        """
        if not players or len(players) == 0:
            return players
        
        # Check if this is Kentucky based on first player's URL pattern
        if not players[0].url or 'ukathletics.com' not in players[0].url:
            return players
        
        enhanced_players = []
        
        for player in players:
            try:
                if not player.url:
                    enhanced_players.append(player)
                    continue
                
                # Fetch individual bio page
                response = requests.get(player.url, timeout=10)
                if response.status_code != 200:
                    enhanced_players.append(player)
                    continue
                
                bio_html = BeautifulSoup(response.text, 'html.parser')
                
                # Extract player info from bio page
                # Looking for: <span class="player-info__label">Hometown</span>
                #              <span class="player-info__value">...</span>
                
                info_list = bio_html.find('ul', class_='player-info__list')
                if info_list:
                    items = info_list.find_all('li')
                    for item in items:
                        label_span = item.find('span', class_='player-info__label')
                        value_span = item.find('span', class_='player-info__value')
                        
                        if label_span and value_span:
                            label = label_span.get_text().strip().lower()
                            value = value_span.get_text().strip()
                            
                            if 'hometown' in label:
                                player.hometown = value
                            elif 'high school' in label:
                                player.high_school = value
                            elif 'class' in label:
                                player.year = FieldExtractors.normalize_academic_year(value)
                
                enhanced_players.append(player)
                
            except Exception as e:
                logger.debug(f"Could not enhance Kentucky player {player.name}: {e}")
                enhanced_players.append(player)
        
        return enhanced_players

    def _enhance_sidearm_positions_from_bios(self, players: List[Player], team_name: str) -> List[Player]:
        """
        Enhance Sidearm player data by fetching positions from individual bio pages

        Some Sidearm sites (e.g., Babson, Brandeis, Bentley) don't include position data
        on the roster list page, but do have it on individual player bio pages.

        Args:
            players: List of Player objects to enhance
            team_name: Team name for logging

        Returns:
            Enhanced list of Player objects with position data from bio pages
        """
        if not players or len(players) == 0:
            return players

        enhanced_players = []
        missing_count = sum(1 for p in players if not p.position)

        if missing_count == 0:
            return players  # No need to enhance if all players have positions

        logger.info(f"Enhancing {missing_count} players with bio page position data for {team_name}...")

        for player in players:
            try:
                # Skip if player already has position or no URL
                if player.position or not player.url:
                    enhanced_players.append(player)
                    continue

                # Fetch individual bio page
                response = self.session.get(player.url, headers=self.headers, timeout=10)
                if response.status_code != 200:
                    enhanced_players.append(player)
                    continue

                bio_html = BeautifulSoup(response.text, 'html.parser')

                # Extract position from bio page
                # Looking for: <span class="sidearm-roster-player-field-label">Position</span>
                #              <span>M</span> (or other position value)
                # Often wrapped in a div structure

                # Find all field labels
                labels = bio_html.find_all('span', class_='sidearm-roster-player-field-label')
                for label in labels:
                    label_text = label.get_text().strip().lower()
                    if 'position' in label_text:
                        # Get the parent div, then find the value span
                        parent = label.find_parent('div')
                        if parent:
                            # Find span that is NOT the label span
                            spans = parent.find_all('span')
                            for span in spans:
                                if 'sidearm-roster-player-field-label' not in span.get('class', []):
                                    position_text = span.get_text().strip()
                                    player.position = FieldExtractors.extract_position(position_text)
                                    if player.position:
                                        logger.debug(f"Found position {player.position} for {player.name}")
                                    break
                        if player.position:
                            break

                enhanced_players.append(player)

            except Exception as e:
                logger.debug(f"Could not enhance player {player.name}: {e}")
                enhanced_players.append(player)

        enhanced_count = sum(1 for p in enhanced_players if p.position) - (len(players) - missing_count)
        logger.info(f"Enhanced {enhanced_count} of {missing_count} missing positions from bio pages")

        return enhanced_players

    def _extract_players_from_wordpress_roster(self, html, team_id: int, team_name: str, season: str, division: str, base_url: str) -> List[Player]:
        """
        Extract players from custom WordPress roster format (person__item divs)

        Used by schools like Clemson that use WordPress with custom CSS classes
        <li class="person__item"> structure containing person__image, person__info, person__meta divs

        Args:
            html: BeautifulSoup parsed HTML
            team_id: NCAA team ID
            team_name: Team name
            season: Season string
            division: Division
            base_url: Base URL for constructing profile URLs

        Returns:
            List of Player objects
        """
        players = []

        # Find all roster items
        roster_items = html.find_all('li', class_='person__item')

        # Extract base domain for URLs
        extracted = tldextract.extract(base_url)
        domain = f"{extracted.domain}.{extracted.suffix}"
        if extracted.subdomain:
            domain = f"{extracted.subdomain}.{domain}"

        for item in roster_items:
            try:
                # Jersey number - in span.person__number > span, text like "#0" or "#1"
                # NOTE: Players have jersey numbers, coaches don't - use this to filter
                jersey = ''
                jersey_span = item.find('span', class_='person__number')
                if jersey_span:
                    jersey_text = jersey_span.get_text().strip()
                    # Extract just the number from "#0" or "#1"
                    jersey = re.sub(r'[^\d]', '', jersey_text)
                else:
                    # Skip if no jersey number (likely a coach)
                    continue

                # Name - in a.custom-value with data-custom-value attribute
                name = ''
                name_elem = item.find('a', class_='custom-value')
                if name_elem and name_elem.get('data-custom-value'):
                    name = name_elem['data-custom-value'].strip()

                if not name:
                    continue

                # Profile URL - in a.custom-value[href]
                profile_url = ''
                if name_elem and name_elem.get('href'):
                    href = name_elem['href']
                    if href.startswith('http'):
                        profile_url = href
                    else:
                        profile_url = f"https://{domain}{href}" if href.startswith('/') else f"https://{domain}/{href}"

                # Height and weight - in div.person__subtitle with two span.person__value
                height = ''
                weight = ''
                subtitle_div = item.find('div', class_='person__subtitle')
                if subtitle_div:
                    value_spans = subtitle_div.find_all('span', class_='person__value')
                    if len(value_spans) > 0:
                        height = FieldExtractors.extract_height(value_spans[0].get_text().strip())
                    if len(value_spans) > 1:
                        weight = value_spans[1].get_text().strip()

                # Extract metadata from person__meta divs with meta__row structure
                position = ''
                year = ''
                hometown = ''
                major = ''
                
                meta_div = item.find('div', class_='person__meta')
                if meta_div:
                    meta_rows = meta_div.find_all('div', class_='meta__row')
                    
                    for row in meta_rows:
                        name_elem = row.find('div', class_='meta__name')
                        value_elem = row.find('div', class_='meta__value')
                        
                        if name_elem and value_elem:
                            field_name = name_elem.get_text().strip().lower().rstrip(':')
                            field_value = value_elem.get_text().strip()
                            
                            # Remove any links from field_value (e.g., Instagram, Twitter links)
                            links = value_elem.find_all('a')
                            if links:
                                # Just get the text content, skipping link text
                                field_value = value_elem.get_text().strip()
                                # For social links, extract just the handle
                                if '@' in field_value:
                                    field_value = field_value  # Keep as is for display
                                else:
                                    # Remove "Opens in a new window" type text
                                    field_value = re.sub(r'\s*Opens in a new window.*$', '', field_value)
                            
                            if field_name == 'position':
                                position = FieldExtractors.extract_position(field_value)
                            elif field_name == 'year':
                                year = FieldExtractors.normalize_academic_year(field_value)
                            elif field_name == 'hometown':
                                hometown = field_value
                            elif field_name == 'major':
                                major = field_value

                # Create Player object
                player = Player(
                    team_id=team_id,
                    team=team_name,
                    season=season,
                    division=division,
                    name=name,
                    jersey=jersey,
                    position=position,
                    height=height,
                    year=year,
                    major=major,
                    hometown=hometown,
                    url=profile_url
                )

                players.append(player)

            except Exception as e:
                logger.warning(f"Error parsing WordPress roster item in {team_name}: {e}")
                continue

        return players


    # Classic Sidearm templates name each bio field in its CSS class. Values are
    # often repeated for mobile/desktop, so only the first nonblank one is used.
    _CLASSIC_FIELDS = (
        ('sidearm-roster-player-academic-year', 'Class'),
        ('sidearm-roster-player-height', 'Height'),
        ('sidearm-roster-player-hometown', 'Hometown'),
        ('sidearm-roster-player-highschool', 'High School'),
        ('sidearm-roster-player-previous-school', 'Previous School'),
        ('sidearm-roster-player-major', 'Major'),
        ('sidearm-roster-player-player-major', 'Major'),
    )

    @classmethod
    def _apply_classic_fields(cls, player: Player, item) -> None:
        """Fill still-empty fields from class-named classic Sidearm elements."""
        for css_class, label in cls._CLASSIC_FIELDS:
            for element in item.find_all(class_=css_class):
                value = FieldExtractors.clean_text(element.get_text())
                if value:
                    FieldExtractors.apply_bio_field(player, label, value)
                    break
        if not player.position:
            wrapper = item.find(class_='sidearm-roster-player-position')
            element = item.find(class_='sidearm-roster-player-position-short') or wrapper and (
                wrapper.find(class_='sidearm-roster-player-position-long-short')
                or wrapper.find(class_='text-bold')
            )
            if element:
                parts = [FieldExtractors.extract_position(part)
                         for part in FieldExtractors.clean_text(element.get_text()).split('/')]
                player.position = '/'.join(dict.fromkeys(part for part in parts if part))

    @staticmethod
    def _absolute_url(base_url: str, href: str) -> str:
        """Resolve a possibly-relative href against the roster page URL.

        Uses urljoin so the scheme/host/port are preserved correctly (more
        robust than reconstructing the host by hand).
        """
        if not href:
            return ''
        return urljoin(base_url if base_url.endswith('/') else base_url + '/', href)

    def _extract_list_items(self, html, team_id, team_name, season, division, base_url):
        """Extract players from the modern Sidearm list layout.

        Player is ``li.roster-list-item``; the name/profile link is
        ``a.roster-list-item__title`` and each bio field is a
        ``roster-player-list-profile-field`` element whose ``--modifier`` class
        (e.g. ``--class-level``, ``--position``, ``--hometown``) names the field.
        """
        players = []
        for item in html.find_all('li', class_='roster-list-item'):
            try:
                jersey_elem = item.find(class_='roster-list-item__jersey-number')
                jersey = FieldExtractors.extract_jersey_number(
                    FieldExtractors.clean_text(jersey_elem.get_text())) if jersey_elem else ''
                # Coaches/staff share this markup but carry no jersey number.
                if not jersey:
                    continue

                name_link = item.find('a', class_='roster-list-item__title', href=True)
                if not name_link:
                    continue
                name = FieldExtractors.clean_text(name_link.get_text())
                profile_url = self._absolute_url(base_url, name_link['href'])

                player = Player(team_id=team_id, team=team_name, season=season,
                                division=division, name=name, jersey=jersey, url=profile_url)

                for fld in item.find_all(class_='roster-player-list-profile-field'):
                    modifier = next((c.split('--', 1)[1] for c in (fld.get('class') or [])
                                     if '--' in c), '')
                    if modifier:
                        FieldExtractors.apply_bio_field(player, modifier.replace('-', ' '),
                                                        fld.get_text())
                players.append(player)
            except Exception as e:
                logger.warning(f"Error parsing list item in {team_name}: {e}")
        return players

    def _extract_list_card_items(self, html, team_id, team_name, season, division, base_url):
        """Extract players from Sidearm's ``li.sidearm-list-card-item`` template."""
        players = []
        for item in html.find_all('li', class_='sidearm-list-card-item'):
            link = item.find('a', class_='sidearm-roster-player-name', href=True)
            jersey_elem = item.find(class_='sidearm-roster-player-jersey')
            jersey = FieldExtractors.extract_jersey_number(
                FieldExtractors.clean_text(jersey_elem.get_text())) if jersey_elem else ''
            # Coaches/staff share this markup but carry no jersey number.
            if not link or not jersey:
                continue
            player = Player(
                team_id=team_id, team=team_name, season=season, division=division,
                name=FieldExtractors.clean_text(link.get_text(' ')), jersey=jersey,
                url=self._absolute_url(base_url, link['href']),
            )
            self._apply_classic_fields(player, item)
            players.append(player)
        return players

    def _extract_player_list_items(self, html, team_id, team_name, season, division, base_url):
        """Extract players from the newest Sidearm list layout.

        Player is ``li.player-list-item``; name/profile link is
        ``a.player-list-item__title-link``, jersey is
        ``.player-list-item__jersey-number``, position is
        ``.player-list-item__position``, and each remaining bio field is a
        ``span.profile-field-content`` (title/value) pair. Seen on gopsusports
        and other sites' season rosters (``/roster/season/<year>``).
        """
        players = []
        for item in html.find_all('li', class_='player-list-item'):
            try:
                jersey_elem = item.find(class_='player-list-item__jersey-number')
                jersey = FieldExtractors.extract_jersey_number(
                    FieldExtractors.clean_text(jersey_elem.get_text())) if jersey_elem else ''
                # Coaches/staff share this markup but carry no jersey number.
                if not jersey:
                    continue

                name_link = (item.find('a', class_='player-list-item__title-link', href=True)
                             or item.find('a', class_='player-list-item__title', href=True))
                if not name_link:
                    continue
                name = FieldExtractors.clean_text(name_link.get_text())
                profile_url = self._absolute_url(base_url, name_link['href'])

                player = Player(team_id=team_id, team=team_name, season=season,
                                division=division, name=name, jersey=jersey, url=profile_url)

                pos_elem = item.find(class_='player-list-item__position')
                if pos_elem:
                    raw_pos = FieldExtractors.clean_text(pos_elem.get_text())
                    player.position = raw_pos if '/' in raw_pos else \
                        (FieldExtractors.extract_position(raw_pos) or raw_pos)

                for field_el in item.find_all(class_='profile-field-content'):
                    label_el = field_el.find(class_='profile-field-content__title')
                    value_el = field_el.find(class_='profile-field-content__value')
                    if label_el and value_el:
                        FieldExtractors.apply_bio_field(player, label_el.get_text(),
                                                        value_el.get_text())
                players.append(player)
            except Exception as e:
                logger.warning(f"Error parsing player list item in {team_name}: {e}")
        return players

    def _extract_card_items(self, html, team_id, team_name, season, division, base_url):
        """Extract players from the modern Sidearm card layout.

        Player is ``.roster-card-item``; name is ``a.roster-card-item__title-link``,
        position (which may be multi-position, e.g. ``M/F``) is
        ``.roster-card-item__position``, and remaining bio fields are
        ``span.profile-field-content`` (title/value) pairs.
        """
        players = []
        for item in html.find_all(class_='roster-card-item'):
            try:
                # Name/profile link: sites use either __title-link or the
                # __title--link modifier on the title anchor.
                name_link = (item.find('a', class_='roster-card-item__title-link', href=True)
                             or item.find('a', class_='roster-card-item__title--link', href=True)
                             or item.find('a', class_='roster-card-item__title', href=True))
                if not name_link:
                    continue
                name = FieldExtractors.clean_text(name_link.get_text())
                profile_url = self._absolute_url(base_url, name_link['href'])
                # Staff/coaches sit in the same card markup with their own
                # /staff/ or /coaches/ profile pages; those are not players.
                if '/staff/' in profile_url or '/coaches/' in profile_url:
                    continue

                # Jersey lives under one of several class names across variants.
                jersey_elem = item.find(class_=['roster-card-item__jersey-number',
                                                'roster-card-jersey-number',
                                                'roster-card-item__number'])
                jersey = FieldExtractors.extract_jersey_number(
                    FieldExtractors.clean_text(jersey_elem.get_text())) if jersey_elem else ''
                # Coaches/staff share this markup but carry no jersey number.
                if not jersey:
                    continue

                player = Player(team_id=team_id, team=team_name, season=season,
                                division=division, name=name, jersey=jersey, url=profile_url)

                pos_elem = item.find(class_='roster-card-item__position')
                if pos_elem:
                    raw_pos = FieldExtractors.clean_text(pos_elem.get_text())
                    # Preserve multi-position codes (e.g. "D/M"); normalize a
                    # single full-word/abbrev position (e.g. "Back" -> "D").
                    player.position = raw_pos if '/' in raw_pos else \
                        (FieldExtractors.extract_position(raw_pos) or raw_pos)

                # Field markup A: span.profile-field-content (title/value pairs).
                for field_el in item.find_all(class_='profile-field-content'):
                    label_el = field_el.find(class_='profile-field-content__title')
                    value_el = field_el.find(class_='profile-field-content__value')
                    if label_el and value_el:
                        FieldExtractors.apply_bio_field(player, label_el.get_text(),
                                                        value_el.get_text())

                # Field markup B: div.roster-player-card-profile-field, where a
                # field is either labeled (__label + __value) or a run of
                # unlabeled, order-independent __value spans (height, class).
                for field_el in item.find_all(class_='roster-player-card-profile-field'):
                    label_el = field_el.find(class_='roster-player-card-profile-field__label')
                    values = field_el.find_all(class_='roster-player-card-profile-field__value')
                    if label_el:
                        for v in values:
                            FieldExtractors.apply_bio_field(player, label_el.get_text(), v.get_text())
                    else:
                        for v in values:
                            self._apply_unlabeled_value(player, v.get_text())

                # Field markup C: div.roster-card-component__profile-box holding
                # bare, unlabeled <strong>/<span> values (position, class, then
                # hometown, high school) in document order.
                for box in item.find_all(class_='roster-card-component__profile-box'):
                    for v in box.find_all(['strong', 'span']):
                        self._apply_unlabeled_value(player, v.get_text())
                players.append(player)
            except Exception as e:
                logger.warning(f"Error parsing card item in {team_name}: {e}")
        return players

    def _extract_roster_cards(self, html, team_id, team_name, season, division, base_url):
        """Extract players from WMT's ``.roster-card`` and ``.roster-table-bio``.

        Arizona St., Cincinnati and Clemson use cards; Notre Dame uses a table
        whose expandable rows each hold a labeled ``.roster-table-bio``. Only
        entries linking to a ``/player/`` profile are players.
        """
        players = []
        seen = set()
        for item in html.find_all(class_=['roster-card', 'roster-table-bio']):
            try:
                name_link = item.find('a', class_=['roster-card__title-link',
                                                   'roster-table-bio__title-link'], href=True)
                if not name_link or '/player/' not in name_link['href']:
                    continue
                profile_url = self._absolute_url(base_url, name_link['href'])
                if profile_url in seen:
                    continue
                seen.add(profile_url)

                jersey_elem = item.find(class_=['roster-card__jersey-number',
                                                'roster-table-bio__number'])
                jersey = FieldExtractors.extract_jersey_number(
                    FieldExtractors.clean_text(jersey_elem.get_text())) if jersey_elem else ''
                player = Player(team_id=team_id, team=team_name, season=season, division=division,
                                name=FieldExtractors.clean_text(name_link.get_text()),
                                jersey=jersey, url=profile_url)

                pos_elem = item.find(class_=['roster-card__position', 'roster-table-bio__position'])
                if pos_elem:
                    parts = [FieldExtractors.extract_position(part)
                             for part in FieldExtractors.clean_text(pos_elem.get_text()).split('/')]
                    player.position = '/'.join(dict.fromkeys(part for part in parts if part))

                hometown_elem = item.find(class_='roster-card__hometown')
                if hometown_elem:
                    player.hometown = FieldExtractors.clean_text(hometown_elem.get_text())

                for field_el in item.find_all(class_='profile-fields-item'):
                    label_el = field_el.find(class_='profile-fields-item__label')
                    value_el = field_el.find(class_='profile-fields-item__value')
                    if label_el and value_el:
                        FieldExtractors.apply_bio_field(player, label_el.get_text(),
                                                        value_el.get_text())
                for value_el in item.find_all(class_=['roster-player-card-profile-field__value',
                                                      'roster-players-cards-item__info-item']):
                    if 'roster-player-card-profile-field__value--position' in value_el['class']:
                        continue
                    self._apply_unlabeled_value(player, value_el.get_text())
                players.append(player)
            except Exception as e:
                logger.warning(f"Error parsing roster card in {team_name}: {e}")
        return players

    @staticmethod
    def _apply_unlabeled_value(player: Player, value: str) -> None:
        """Classify an unlabeled, order-dependent roster value by its content.

        Card layouts that omit field labels render values (height, class,
        position, hometown, high school) as bare spans. Each is classified by
        shape and written only to a still-empty field.
        """
        value = FieldExtractors.clean_text(value)
        if not value:
            return
        # Height, e.g. 5'5" / 1.72m
        if not player.height and FieldExtractors.extract_height(value):
            player.height = FieldExtractors.extract_height(value)
            return
        # Academic year, e.g. "Junior", "4th Year"
        if not player.year and FieldExtractors.looks_like_year(value):
            player.year = FieldExtractors.normalize_academic_year(value)
            return
        # Position: a short, comma-free code/word (e.g. "Defender", "D/M")
        if not player.position and ',' not in value and len(value) <= 20:
            pos = FieldExtractors.extract_position(value)
            if pos:
                player.position = value if '/' in value else pos
                return
        # Hometown: "City, State" style (contains a comma)
        if not player.hometown and ',' in value:
            hometown, hs = FieldExtractors.extract_hometown_parts(value)
            if hometown:
                player.hometown = hometown
            if hs and not player.high_school:
                player.high_school = hs
            return
        # High school: a leftover value that follows a hometown in the same group
        if not player.high_school and player.hometown:
            player.high_school = value

    def _extract_person_cards(self, html, team_id, team_name, season, division, base_url):
        """Extract players from the Sidearm ``s-person-card`` design-system layout.

        Only cards inside ``.c-rosterpage__players`` are players (coaches and
        support staff use the same card elsewhere on the page). Each bio field is
        an element with an inner ``.sr-only`` label followed by the value text.
        """
        container = html.find(class_='c-rosterpage__players') or html
        players = []
        seen = set()
        for item in container.find_all(class_='s-person-card'):
            try:
                name_link = item.find('a', href=True)
                heading = item.find('h3')
                if not (name_link and heading):
                    continue
                name = FieldExtractors.clean_text(heading.get_text())
                profile_url = self._absolute_url(base_url, name_link['href'])
                if profile_url in seen:
                    continue
                seen.add(profile_url)

                # This card design is shared by players and staff (coaches,
                # support). Players carry a jersey-number stamp; staff do not, so
                # a missing jersey number is the signal to skip a non-player card.
                stamp = item.find(class_='s-stamp__text')
                jersey = FieldExtractors.extract_jersey_number(
                    FieldExtractors.clean_text(self._text_without_sr_only(stamp))) if stamp else ''
                if not jersey:
                    continue

                player = Player(team_id=team_id, team=team_name, season=season,
                                division=division, name=name, jersey=jersey, url=profile_url)

                # Each bio field is a leaf element carrying its own .sr-only
                # label; several such leaves may share a container (hometown,
                # last school, major), so read the label from each leaf. Labels
                # apply_bio_field does not recognize (jersey, social links) are
                # ignored, so a blanket sweep of sr-only labels is safe.
                for label_el in item.find_all(class_='sr-only'):
                    leaf = label_el.parent
                    if leaf is None:
                        continue
                    value = self._text_without_sr_only(leaf)
                    FieldExtractors.apply_bio_field(player, label_el.get_text(), value)
                players.append(player)
            except Exception as e:
                logger.warning(f"Error parsing person card in {team_name}: {e}")
        return players

    @staticmethod
    def _text_without_sr_only(element) -> str:
        """Return an element's text with any nested ``.sr-only`` labels removed."""
        clone = BeautifulSoup(str(element), 'html.parser')
        for sr in clone.find_all(class_='sr-only'):
            sr.decompose()
        return FieldExtractors.clean_text(clone.get_text())

    @staticmethod
    def _row_is_header(row) -> bool:
        """A row is a header if it has <th> cells and no <td> cells."""
        return bool(row.find('th')) and not row.find('td')


# ============================================================================
# ROSTER MANAGER
# ============================================================================

class RosterManager:
    """Manages batch scraping of rosters with per-team caching and publishing."""

    def __init__(self, season: str = DEFAULT_SEASON, sport: str = 'wlax',
                 output_dir: str = None, profiles_mode: str = 'missing',
                 fetch_mode: str = 'auto', concurrency: int = 6, per_host: int = 3,
                 delay_min: float = 0.3, delay_max: float = 0.8):
        self.season = normalize_season(season)
        self.sport = sport
        self.config = SPORT_CONFIGS[sport]
        self.output_dir = Path(output_dir) if output_dir else (REPO_ROOT / 'data' / 'raw')
        self.concurrency = max(1, concurrency)
        set_position_mode(self.config['position_mode'])
        self.scraper = StandardScraper(
            fetch_mode=fetch_mode, profiles_mode=profiles_mode,
            concurrency=concurrency, per_host=per_host,
            delay_min=delay_min, delay_max=delay_max,
        )

        # Error tracking
        self.zero_player_teams = []
        self.failed_teams = []
        self.successful_teams = []

    def load_teams(self, csv_path: str, exclusions_csv: str | None = None) -> List[Dict]:
        """Load and validate the season's expected teams."""
        teams = load_team_manifest(
            csv_path, require_division=True, season=self.season,
            exclusions_csv=exclusions_csv,
        )
        logger.info(f"Loaded {len(teams)} teams")
        return teams

    def _cache_file(self, team_id: int) -> Path:
        # Sport-prefixed so men's and women's caches can share one directory.
        return self.output_dir / 'teams' / f'{self.sport}_{team_id}_{self.season}.json'

    def _load_cache(self, team: Dict) -> Optional[Dict]:
        """Return only a settled cache whose identity and schema still match."""
        cache_file = self._cache_file(team['ncaa_id'])
        if not cache_file.exists():
            return None
        try:
            with open(cache_file, encoding='utf-8') as handle:
                cached = json.load(handle)
        except Exception as error:
            logger.warning(f"  Cache read failed for {team['team']}, re-scraping: {error}")
            return None
        players = cached.get('players')
        identity_matches = (
            cached.get('ncaa_id') == team['ncaa_id']
            and cached.get('team') == team['team']
            and (cached.get('url') or '').rstrip('/') == team['url'].rstrip('/')
            and (cached.get('school_id') or None) == team.get('school_id')
            and str(cached.get('season')) == self.season
            and cached.get('division', '') == team.get('division', '')
            and cached.get('schema_version') == CACHE_SCHEMA_VERSION
            and isinstance(players, list)
            and cached.get('player_count') == len(players)
        )
        if identity_matches and cached.get('status') in ('ok', 'empty'):
            return cached
        logger.info(f"  Retrying stale, invalid, or failed cache for {team['team']}")
        return None

    def _write_cache(self, team: Dict, result: "TeamResult", player_dicts: List[Dict]) -> None:
        try:
            atomic_json_dump(self._cache_file(team['ncaa_id']), {
                'schema_version': CACHE_SCHEMA_VERSION,
                'sport': self.sport,
                'season': self.season,
                'division': team.get('division', ''),
                'fetched_at': result.fetched_at or utc_now(),
                'requested_url': result.requested_url,
                'source_url': result.source_url,
                'roster_url': team.get('roster_url', ''),
                'fetcher': self.scraper.fetcher.__class__.__name__,
                'season_verification': result.season_verification,
                'platform': result.platform,
                'team': team['team'],
                'ncaa_id': team['ncaa_id'],
                'school_id': team.get('school_id'),
                'url': team['url'],
                'status': result.status,
                'detail': result.detail,
                'player_count': len(player_dicts),
                'players': player_dicts,
            })
        except Exception as error:
            logger.warning(f"  Failed to write cache for {team['team']}: {error}")

    def _player_from_dict(self, player_dict: Dict) -> Player:
        return Player(
            team_id=player_dict.get('ncaa_id'),
            team=player_dict.get('team', ''),
            season=player_dict.get('season', ''),
            division=player_dict.get('division', ''),
            name=player_dict.get('name', ''),
            jersey=player_dict.get('jersey', ''),
            position=player_dict.get('position', ''),
            height=player_dict.get('height', ''),
            year=player_dict.get('class', ''),
            major=player_dict.get('major', ''),
            hometown=player_dict.get('hometown', ''),
            high_school=player_dict.get('high_school', ''),
            previous_school=player_dict.get('previous_school', ''),
            url=player_dict.get('url', ''),
        )

    def _reconcile_cached_players(self, team: Dict, cached: Dict) -> List[Dict]:
        """Apply the requested profile policy to cached players as well.

        A previously scraped cache may predate a profile-heavy run or a sparse
        refresh, so cache reuse must not bypass the selected profile mode.
        """
        original = cached.get('players', [])
        if not original or self.scraper.profiles_mode == 'never':
            return original
        players = [self._player_from_dict(player) for player in original]
        self.scraper.enrich_profiles(players)
        updated = [player.to_dict() for player in players]
        if updated == original:
            return original
        logger.info("  Updated %s player detail(s) from profile mode %s",
                    sum(a != b for a, b in zip(updated, original)),
                    self.scraper.profiles_mode)
        cached['players'] = updated
        cached['player_count'] = len(updated)
        atomic_json_dump(self._cache_file(team['ncaa_id']), cached)
        return updated

    def scrape_teams(self, teams: List[Dict], max_teams: Optional[int] = None,
                     refresh: bool = False) -> List[Dict]:
        """
        Scrape rosters for multiple teams, caching each team's result to disk so
        an interrupted run can resume without re-scraping completed teams.

        Returns a list of player dicts (CSV/JSON-ready).
        """
        all_player_dicts: List[Dict] = []
        teams_to_scrape = teams[:max_teams] if max_teams else teams

        (self.output_dir / 'teams').mkdir(parents=True, exist_ok=True)

        logger.info(f"Starting scrape of {len(teams_to_scrape)} teams "
                    f"(concurrency={self.concurrency})")
        logger.info("=" * 80)

        # Process teams in batches; roster pages and profiles within a batch are
        # fetched concurrently (bounded by the fetcher's global/per-host caps).
        for start in range(0, len(teams_to_scrape), self.concurrency):
            batch = teams_to_scrape[start:start + self.concurrency]

            # Serve settled teams straight from cache; scrape the rest.
            pending: List[Dict] = []
            for offset, team in enumerate(batch, start=start + 1):
                logger.info(f"[{offset}/{len(teams_to_scrape)}] {team['team']}")
                cached = self._load_cache(team) if not refresh else None
                if cached is not None:
                    status = cached.get('status', 'empty')
                    logger.info(f"  (cached) status={status} players={cached.get('player_count', 0)}")
                    player_dicts = self._reconcile_cached_players(team, cached)
                    self._record(team, status, player_dicts, cached.get('detail', ''))
                    all_player_dicts.extend(player_dicts)
                else:
                    pending.append(team)

            if not pending:
                continue

            results = self.scraper.scrape_rosters(pending, self.season, sport=self.sport)

            # Enrich profiles for the whole batch in one concurrent pass
            batch_players = [p for r in results for p in r.players]
            self.scraper.enrich_profiles(batch_players)

            for team, result in zip(pending, results):
                player_dicts = [p.to_dict() for p in result.players]
                self._write_cache(team, result, player_dicts)
                self._record(team, result.status, player_dicts, result.detail)
                all_player_dicts.extend(player_dicts)

        logger.info("=" * 80)
        logger.info("Scraping complete:")
        logger.info(f"  Successful: {len(self.successful_teams)} teams, {len(all_player_dicts)} players")
        logger.info(f"  Zero players: {len(self.zero_player_teams)} teams")
        logger.info(f"  Failed: {len(self.failed_teams)} teams")

        return all_player_dicts

    def _record(self, team: Dict, status: str, player_dicts: List[Dict], detail: str) -> None:
        """Categorize a team's outcome into the correct report bucket."""
        team_name = team['team']
        team_id = team['ncaa_id']
        team_url = team['url']

        if status == 'ok' and player_dicts:
            self.successful_teams.append({
                'team': team_name, 'ncaa_id': team_id, 'player_count': len(player_dicts),
            })
        elif status != 'empty':
            logger.warning(f"  FAILED: {detail}")
            self.failed_teams.append({
                'team': team_name, 'ncaa_id': team_id, 'url': team_url,
                'status': status, 'error': detail,
            })
        else:
            logger.warning("  Zero players found")
            self.zero_player_teams.append({
                'team': team_name, 'ncaa_id': team_id, 'url': team_url,
            })

    def publish_season(self, teams: List[Dict],
                       exceptions: Optional[Dict[int, Dict[str, str]]] = None,
                       allow_partial: bool = False):
        """Publish derived outputs from the complete manifest's caches."""
        snapshot = load_snapshot(self.output_dir, self.season, teams, self.sport)
        coverage = publish_snapshot(
            self.output_dir, snapshot, self.sport,
            exceptions=exceptions, allow_partial=allow_partial,
        )
        logger.info(
            "Published %s players from %s/%s teams (%s)",
            len(snapshot.players), coverage['successful_teams'],
            len(teams), coverage['publication_status'],
        )
        return coverage

    def close(self):
        self.scraper.close()


# ============================================================================
# MAIN
# ============================================================================

def build_parser(sport: str) -> argparse.ArgumentParser:
    config = SPORT_CONFIGS[sport]
    parser = argparse.ArgumentParser(
        description=f'NCAA {config["label"]} Roster Scraper',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Scrape all teams (browser rendering by default)
  uv run src/<script>.py --season 2025

  # Scrape first 5 teams (testing)
  uv run src/<script>.py --limit 5 --season 2025

  # Scrape specific team
  uv run src/<script>.py --team 593878 --season 2025

  # Force plain HTTP instead of a browser
  uv run src/<script>.py --fetch requests --season 2025

  # Faster: skip profile pages entirely (roster list only)
  uv run src/<script>.py --profiles never --season 2025
        """
    )

    parser.add_argument('--season', default=DEFAULT_SEASON,
                        help=f'Season year (default: {DEFAULT_SEASON})')
    parser.add_argument('--division', choices=['I', 'II', 'III'],
                        help='Division: selects the default teams CSV (and is '
                             'used to filter an all-divisions manifest)')
    parser.add_argument('--team', type=int, help='Scrape specific team by NCAA ID')
    parser.add_argument('--limit', type=int, help='Limit number of teams to scrape (for testing)')
    parser.add_argument('--teams-csv',
                        help='Path to the teams manifest CSV (a comma-separated list '
                             'is allowed for multi-division publication). Defaults: '
                             'women\'s teams/{season}_{division}_teams_with_urls.csv; '
                             'men\'s teams/{season}_{division}_mens_with_urls.csv, else '
                             'teams/{season}_all_mens_lacrosse_with_urls.csv')
    parser.add_argument('--output-dir', default=str(REPO_ROOT / 'data' / 'raw'),
                        help='Output directory (default: <repo>/data/raw)')
    parser.add_argument('--fetch', choices=['auto', 'browser', 'requests'], default='auto',
                        help='Fetch strategy: auto (browser if available), browser, or requests')
    parser.add_argument('--refresh', action='store_true',
                        help='Ignore cached per-team results and re-scrape')
    parser.add_argument('--profiles', choices=['missing', 'always', 'never'], default='missing',
                        help="When to fetch player profile pages: 'missing' (only when the "
                             "roster omits a target detail; default), 'always', or 'never' (fastest)")
    parser.add_argument('--concurrency', type=int, default=6,
                        help='Max concurrent page loads, global (default: 6)')
    parser.add_argument('--per-host', type=int, default=3,
                        help='Max concurrent page loads per site (default: 3)')
    parser.add_argument('--coverage-exceptions',
                        help='Committed CSV of reviewed coverage exceptions for partial publication')
    parser.add_argument('--manifest-exclusions',
                        help='Committed CSV of reviewed manifest exclusions (e.g. duplicate '
                             'NCAA listings), columns org_id/reason')
    parser.add_argument('--allow-partial', action='store_true',
                        help='Publish a reviewed partial season instead of refusing incomplete coverage')
    parser.add_argument('--delay-min', type=float, default=0.3,
                        help='Minimum jittered delay before each fetch, seconds (default: 0.3)')
    parser.add_argument('--delay-max', type=float, default=0.8,
                        help='Maximum jittered delay before each fetch, seconds (default: 0.8)')
    return parser


def run(sport: str, args: argparse.Namespace) -> None:
    """Run one scraping session for a sport."""
    config = SPORT_CONFIGS[sport]
    start_time = time.time()
    teams_csv = args.teams_csv or default_teams_csv(sport, args.season, args.division)
    logger.info(f"{config['label']} | season {args.season} | teams CSV: {teams_csv}")

    manager = RosterManager(season=args.season, sport=sport, output_dir=args.output_dir,
                            profiles_mode=args.profiles, fetch_mode=args.fetch,
                            concurrency=args.concurrency, per_host=args.per_host,
                            delay_min=args.delay_min, delay_max=args.delay_max)

    player_dicts: List[Dict] = []
    try:
        all_teams = manager.load_teams(teams_csv, exclusions_csv=args.manifest_exclusions)
        teams = all_teams

        if args.team:
            teams = [t for t in teams if t['ncaa_id'] == args.team]
            if not teams:
                logger.error(f"Team {args.team} not found in {teams_csv}")
                return
            logger.info(f"Scraping specific team: {teams[0]['team']}")

        # An explicitly selected division filters an all-divisions manifest
        # (the men's fallback file); a per-division CSV needs no filtering.
        if args.division and teams:
            found = {team.get('division', '') for team in teams}
            if found - {args.division}:
                teams = [t for t in teams if t['division'] == args.division]
                logger.info(f"Filtered to division {args.division}: {len(teams)} teams")

        if not teams:
            logger.error("No teams to scrape")
            return

        player_dicts = manager.scrape_teams(teams, max_teams=args.limit, refresh=args.refresh)

        try:
            manager.publish_season(
                all_teams,
                exceptions=load_exceptions(args.coverage_exceptions, season=args.season),
                allow_partial=args.allow_partial,
            )
        except PublicationError as error:
            logger.warning("Season outputs not published: %s", error)
    finally:
        manager.close()

    # Summary
    print("\n" + "=" * 80)
    print("SCRAPING SUMMARY")
    print("=" * 80)
    print(f"Sport: {config['label']}")
    print(f"Season: {args.season}")
    print(f"Teams attempted: {len(teams) if not args.limit else min(len(teams), args.limit)}")
    print(f"Successful: {len(manager.successful_teams)} teams")
    print(f"Total players: {len(player_dicts)}")
    print(f"Zero players: {len(manager.zero_player_teams)} teams")
    print(f"Failed: {len(manager.failed_teams)} teams")
    print(f"Pages fetched: {getattr(manager.scraper.fetcher, 'pages_fetched', 'n/a')}")
    print(f"Elapsed: {time.time() - start_time:.1f}s")
    print("=" * 80)


def main(sport: str = 'wlax') -> None:
    if sport not in SPORT_CONFIGS:
        raise SystemExit(f"Unknown sport {sport!r}")
    args = build_parser(sport).parse_args()
    run(sport, args)
