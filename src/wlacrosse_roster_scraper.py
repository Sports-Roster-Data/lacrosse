#!/usr/bin/env python3
"""
NCAA Women's Lacrosse Roster Scraper (thin entry point).

The implementation lives in lacrosse_scraper.py, shared with the men's
script; this wrapper fixes the sport (position normalization, teams CSV
defaults, wlax_* output naming) and hands the parsed CLI over to run().
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lacrosse_scraper import main  # noqa: E402

if __name__ == '__main__':
    main('wlax')
