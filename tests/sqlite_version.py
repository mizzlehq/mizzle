"""What the SQLite under test can do. CI also runs the SQLite tests on an old one (3.37)."""

import sqlite3

import pytest

JOINS = sqlite3.sqlite_version_info >= (3, 39)  # RIGHT and FULL JOIN

needs_json_arrow = pytest.mark.skipif(
    sqlite3.sqlite_version_info < (3, 38), reason="a JSON lookup uses ->, which needs SQLite 3.38"
)
