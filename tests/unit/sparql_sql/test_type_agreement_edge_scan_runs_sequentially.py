"""The type-agreement refresh runs its EDGE statement with the index scans off.

`issues/355`. Production's planner trusts the statement's `LIMIT 1` to stop at the
first disagreeing edge and plans one index probe into `rdf_quad_pkey` per edge. On
a space that agrees nothing stops it: the UW space paid 3.76 M random probes,
~250 s a run, once that index left the prewarm set. With the index scans off,
production plans a parallel hash join of two sequential scans, 4.9 s cold on a
production-shaped copy where the probing plans took 86 s.

The settings are session SETs restored afterwards, like `statement_timeout`: a SET
LOCAL would outlive a savepoint and leak into the caller's transaction. The frame
statement is left to the planner.
"""
# pyright: reportArgumentType=false

from __future__ import annotations

import asyncio

import pytest

from vitalgraph.db.sparql_sql import edge_type_agreement as eta

_DEFAULTS = {"statement_timeout": "1min", "enable_indexscan": "on",
             "enable_bitmapscan": "on", "enable_indexonlyscan": "on"}


class _Conn:
    """Tracks each setting's live value, and what was in force at each scan."""

    def __init__(self, scan_raises=None):
        self.settings = dict(_DEFAULTS)
        self.at_scan = {}                       # kind -> settings at its scan
        self.scan_raises = scan_raises

    async def fetchval(self, sql, *args, timeout=None):
        if sql.startswith("SHOW "):
            return self.settings[sql[5:].strip()]
        if sql.startswith("SELECT count(*)"):
            return 1000
        if "term_text" in sql:
            return "pred-uuid"
        if "LEFT JOIN" in sql:
            kind = "frame" if "frame_type_uuid" in sql else "edge"
            self.at_scan[kind] = dict(self.settings)
            if self.scan_raises:
                raise self.scan_raises
            return None                         # no disagreement: agrees
        return None

    async def execute(self, sql, *args):
        if sql.startswith("SET "):
            name, value = sql[4:].split(" = ", 1)
            self.settings[name.strip()] = value.strip().strip("'")
        return None


@pytest.fixture(autouse=True)
def _token(monkeypatch):
    async def change_token(conn, table, space_id=None):
        return "1:1"
    monkeypatch.setattr(eta, "change_token", change_token)
    eta.clear_cache()
    yield
    eta.clear_cache()


@pytest.mark.asyncio
async def test_the_edge_scan_runs_with_the_index_scans_off():
    conn = _Conn()
    await eta.refresh_type_agreement(conn, "kg", force=True)
    for g in eta._SEQUENTIAL_SETTINGS:
        assert conn.at_scan["edge"][g] == "off", g


@pytest.mark.asyncio
async def test_the_frame_scan_is_left_to_the_planner():
    conn = _Conn()
    await eta.refresh_type_agreement(conn, "kg", force=True)
    for g in eta._SEQUENTIAL_SETTINGS:
        assert conn.at_scan["frame"][g] == "on", g


@pytest.mark.asyncio
async def test_every_setting_is_restored_after_the_refresh():
    conn = _Conn()
    await eta.refresh_type_agreement(conn, "kg", force=True)
    assert conn.settings == _DEFAULTS


@pytest.mark.asyncio
async def test_a_custom_setting_is_restored_to_what_it_was():
    conn = _Conn()
    conn.settings["enable_bitmapscan"] = "off"       # an operator's own choice
    await eta.refresh_type_agreement(conn, "kg", force=True)
    assert conn.settings["enable_bitmapscan"] == "off"
    assert conn.settings["enable_indexscan"] == "on"


@pytest.mark.asyncio
async def test_the_settings_are_restored_when_the_scan_times_out():
    conn = _Conn(scan_raises=asyncio.TimeoutError())
    out = await eta.refresh_type_agreement(conn, "kg", force=True)
    assert conn.at_scan["edge"]["enable_indexscan"] == "off", "the scan did run"
    assert conn.settings == _DEFAULTS
    assert out, "a timeout is reported, not raised"
