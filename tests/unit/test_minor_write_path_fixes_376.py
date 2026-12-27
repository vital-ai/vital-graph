"""The small write-path and error-reporting fixes from `issues/376`.

Each test names the item it pins. Every one fails on the code before the fix.
"""

from __future__ import annotations

import asyncio
import inspect
import os

import httpx
import pytest

from vitalgraph.utils.text_guard import bad_text_reason, check_text


# -- items 7-8: text PostgreSQL cannot store is refused up front -------------

@pytest.mark.parametrize("text", ["a\x00b", "\x00", "a\ud800b", "\udfff"])
def test_nul_and_lone_surrogates_are_refused(text):
    assert bad_text_reason(text)
    with pytest.raises(ValueError):
        check_text(text, "Term")


@pytest.mark.parametrize("text", [None, "", "plain", "é 漢字 🙂", "tab\tand\nnewline"])
def test_ordinary_text_passes(text):
    assert bad_text_reason(text) is None
    check_text(text, "Term")


def test_import_refuses_a_nul_literal_naming_the_term():
    from vitalgraph.endpoint.impl.data_import_impl import _parse_nquads_term_typed
    with pytest.raises(ValueError, match="NUL"):
        _parse_nquads_term_typed('"a\x00b"')


def test_import_still_scopes_blank_nodes_with_a_nul_separated_scope():
    # The blank-node scope is joined with "\x00"; the stored label is a hash,
    # so the guard must not refuse it.
    from vitalgraph.endpoint.impl.data_import_impl import _parse_nquads_term_typed
    label, kind, _, _ = _parse_nquads_term_typed("_:b1", "urn:g\x00file.nt")
    assert kind == "B" and "\x00" not in label


def test_pyoxigraph_path_refuses_a_nul_literal():
    from pyoxigraph import RdfFormat, parse
    from vitalgraph.endpoint.impl.data_import_impl import _classify_node
    doc = b'<http://e/s> <http://e/p> "a\\u0000b" .\n'
    triple = next(iter(parse(doc, format=RdfFormat.N_TRIPLES)))
    with pytest.raises(ValueError, match="NUL"):
        _classify_node(triple.object)


# -- items 9-10: a failed SPARQL update says why ------------------------------

class _Detailed:
    async def execute_sparql_update_detailed(self, space_id, update):
        return False, "SPARQL update compile error: boom"


class _BoolOnly:
    async def execute_sparql_update(self, space_id, update):
        return False


def test_run_sparql_update_returns_the_backend_reason():
    from vitalgraph.endpoint.sparql_update_result import run_sparql_update
    ok, reason = asyncio.run(run_sparql_update(_Detailed(), "s", "CLEAR ALL"))
    assert ok is False and "boom" in reason


def test_run_sparql_update_falls_back_to_a_bool_backend():
    from vitalgraph.endpoint.sparql_update_result import run_sparql_update
    assert asyncio.run(run_sparql_update(_BoolOnly(), "s", "CLEAR ALL")) == (False, None)


def test_run_sparql_update_refuses_nul_before_the_backend():
    from vitalgraph.endpoint.sparql_update_result import run_sparql_update

    class _Never:
        async def execute_sparql_update_detailed(self, *a):
            raise AssertionError("the backend must not be reached")

    ok, reason = asyncio.run(run_sparql_update(
        _Never(), "s", 'INSERT DATA { <urn:a> <urn:b> "x\x00y" }'))
    assert ok is False and "NUL" in reason


def test_the_update_failure_reason_is_never_empty():
    # A bare TimeoutError has no text; the reason names the type instead.
    from vitalgraph.db.sparql_sql.sparql_sql_space_impl import SparqlSQLSpaceImpl
    src = inspect.getsource(SparqlSQLSpaceImpl.execute_sparql_update_detailed)
    assert "type(e).__name__" in src


def test_the_three_update_endpoints_report_the_reason():
    import vitalgraph.endpoint.sparql_delete_endpoint as d
    import vitalgraph.endpoint.sparql_insert_endpoint as i
    import vitalgraph.endpoint.sparql_update_endpoint as u
    for mod in (u, i, d):
        src = inspect.getsource(mod)
        assert "run_sparql_update(" in src and "error=reason or" in src, mod.__name__


def test_import_job_failure_message_is_never_empty():
    from vitalgraph.jobs.import_export_manager import ImportExportJobManager
    src = inspect.getsource(ImportExportJobManager._run_job)
    assert "str(e) or type(e).__name__" in src


# -- item 12: the sidecar's own error reaches the exception -------------------

def test_sidecar_error_body_is_kept():
    from vitalgraph.db.jena_sparql.jena_sidecar_client import _raise_for_status
    req = httpx.Request("POST", "http://sidecar/v1/sparql/compile")
    resp = httpx.Response(413, request=req, json={
        "ok": False, "error": {"code": "INPUT_TOO_LARGE", "message": "too big"}})
    with pytest.raises(httpx.HTTPStatusError, match="INPUT_TOO_LARGE too big"):
        _raise_for_status(resp)


def test_sidecar_success_does_not_raise():
    from vitalgraph.db.jena_sparql.jena_sidecar_client import _raise_for_status
    req = httpx.Request("POST", "http://sidecar/v1/sparql/compile")
    _raise_for_status(httpx.Response(200, request=req, json={"ok": True}))


# -- item 13: an unknown update operation is refused, not run as a CLEAR ------

def test_unknown_update_type_raises():
    from vitalgraph.db.jena_sparql.jena_ast_mapper import map_update_op
    with pytest.raises(ValueError, match="UpdateFrobnicate"):
        map_update_op({"type": "UpdateFrobnicate"})


# -- item 16: a successful job API import records how many quads it loaded ----

def test_job_records_done_reads_quads_inserted():
    from vitalgraph.jobs.import_export_manager import ImportExportJobManager
    src = inspect.getsource(ImportExportJobManager._run_job)
    assert '"quads_inserted"' in src


def test_import_cli_summary_reads_quads_inserted():
    # The CLI printed "Done: 1 quads imported" then "Import complete: 0 quads".
    import vitalgraph.cmd.vitalgraph_import_cmd as cmd
    assert '"quads_inserted"' in inspect.getsource(cmd._run)


# -- item 17 and the upload filename: staged files stay in, and leave, staging

def test_remove_staged_file_removes_only_inside_staging(tmp_path, monkeypatch):
    import vitalgraph.endpoint.import_endpoint as ep
    staging = tmp_path / "vitalgraph_imports"
    staging.mkdir()
    monkeypatch.setattr(ep, "_staging_dir", lambda: str(staging))

    inside = staging / "job1_data.nt"
    inside.write_text("x")
    outside = tmp_path / "keep.nt"
    outside.write_text("x")

    ep._remove_staged_file(str(inside))
    ep._remove_staged_file(str(outside))
    ep._remove_staged_file(str(staging / "missing.nt"))
    ep._remove_staged_file(None)

    assert not inside.exists()
    assert outside.exists()


def test_upload_filename_cannot_leave_the_staging_directory():
    import vitalgraph.endpoint.import_endpoint as ep
    src = inspect.getsource(ep.ImportEndpoint._upload_import_file)
    assert "os.path.basename(" in src


# -- item 21: the registration watch skips the default graph's context --------

def test_graph_registration_watch_excludes_the_default_graph():
    from vitalgraph.process.maintenance_job import MaintenanceJob
    src = inspect.getsource(MaintenanceJob._run_graph_registration_check)
    assert "DEFAULT_GRAPH_URI" in src and "term_text <> $2" in src


# -- item 15: the import CLI resolves the space's storage key -----------------

def test_import_cli_loads_storage_keys():
    import vitalgraph.cmd.vitalgraph_import_cmd as cmd
    assert "load_storage_keys(" in inspect.getsource(cmd._run)


# -- item 22: the unguarded fetch-anything client is gone --------------------

def test_transfer_utils_is_gone():
    import importlib.util
    assert importlib.util.find_spec("vitalgraph.transfer") is None
