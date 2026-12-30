"""Shared fixtures for the storage characterization tests (M0).

These tests pin the *current* behaviour of ``storage.database`` and
``storage.repositories`` so the M2 restructure and M3 storage rework can't
change it by accident. Where M3 changes behaviour on purpose, the affected
test says so in its docstring and is updated in the same change.
"""

import sqlite3
from collections.abc import Iterator

import pytest

from sonde.storage.database import initialize_database
from sonde.storage.repositories import Repository


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(":memory:")
    initialize_database(connection)
    yield connection
    connection.close()


@pytest.fixture
def repo(conn: sqlite3.Connection) -> Repository:
    return Repository(conn)
