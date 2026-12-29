"""TextGuardMiddleware — issues/379.

`issues/376` refused NUL and lone-surrogate text on the triples endpoint,
SPARQL and import only. Every other route handed it to asyncpg and answered
HTTP 500; the first seen was a registry lookup with `value=…%00`. The guard
answers every route with the 422 FastAPI gives a malformed parameter, and
must leave every other request exactly as it was, body included.
"""

from __future__ import annotations

import json

import pytest
from fastapi import FastAPI, Form, Request
from starlette.testclient import TestClient

from vitalgraph.api.request_bounds import RequestBoundsMiddleware
from vitalgraph.api.text_guard_middleware import TextGuardMiddleware, find_bad_text

REACHED = []


def _app(with_bounds: bool = False) -> FastAPI:
    app = FastAPI()
    app.add_middleware(TextGuardMiddleware)
    if with_bounds:
        app.add_middleware(RequestBoundsMiddleware)

    @app.get("/lookup")
    async def lookup(value: str):
        REACHED.append(value)
        return {"value": value}

    @app.get("/item/{item_id}")
    async def item(item_id: str):
        REACHED.append(item_id)
        return {"id": item_id}

    @app.post("/objects")
    async def objects(request: Request):
        body = await request.json()
        REACHED.append(body)
        return {"got": body}

    @app.post("/login")
    async def login(username: str = Form(...)):
        REACHED.append(username)
        return {"user": username}

    @app.post("/upload")
    async def upload(request: Request):
        raw = await request.body()
        REACHED.append(raw)
        return {"n": len(raw)}

    return app


@pytest.fixture(autouse=True)
def _clear():
    REACHED.clear()


def _post_raw_json(c, path, text: str):
    return c.post(path, content=text.encode("utf-8"),
                  headers={"content-type": "application/json"})


class TestRefused:
    def test_the_lookup_that_was_a_500(self):
        with TestClient(_app()) as c:
            r = c.get("/lookup?value=a%40example.com%00")
        assert r.status_code == 422
        d = r.json()["detail"][0]
        assert d["type"] == "invalid_text"
        assert d["loc"] == ["query", "value"]
        assert "NUL" in d["msg"]
        assert REACHED == [], "the route ran"

    def test_a_nul_in_the_path(self):
        with TestClient(_app()) as c:
            r = c.get("/item/ab%00c")
        assert r.status_code == 422
        assert r.json()["detail"][0]["loc"] == ["path"]
        assert REACHED == []

    @pytest.mark.parametrize("text, where", [
        ('{"a": "x\\u0000y"}', ["body", "a"]),
        ('{"a": {"b": ["ok", "x\\u0000"]}}', ["body", "a", "b", 1]),
        ('{"x\\u0000": 1}', ["body", "x\x00"]),
        ('{"a": "\\ud800"}', ["body", "a"]),           # lone high surrogate
        ('{"a": "x\\udfffy"}', ["body", "a"]),         # lone low surrogate
        ('["fine", "\\ud83d"]', ["body", 1]),          # half a pair
    ])
    def test_json_bodies(self, text, where):
        with TestClient(_app()) as c:
            r = _post_raw_json(c, "/objects", text)
        assert r.status_code == 422, r.text
        assert r.json()["detail"][0]["loc"] == where
        assert REACHED == []

    def test_a_form_body(self):
        with TestClient(_app()) as c:
            r = c.post("/login", data={"username": "bob\x00"})
        assert r.status_code == 422
        assert r.json()["detail"][0]["loc"] == ["body", "username"]
        assert REACHED == []

    def test_refused_behind_the_request_bounds_too(self):
        with TestClient(_app(with_bounds=True)) as c:
            r = c.get("/lookup?value=a%00")
            r2 = _post_raw_json(c, "/objects", '{"a": "\\u0000"}')
        assert (r.status_code, r2.status_code) == (422, 422)
        assert REACHED == []


class TestPassedThroughUnchanged:
    def test_ordinary_query_and_path(self):
        with TestClient(_app()) as c:
            r = c.get("/lookup?value=a%40example.com")
            r2 = c.get("/item/abc")
        assert r.json() == {"value": "a@example.com"}
        assert r2.json() == {"id": "abc"}

    @pytest.mark.parametrize("doc", [
        {"a": "plain", "b": [1, 2, {"c": None}]},
        {"emoji": "smile \U0001F600"},                  # a surrogate PAIR when escaped
        {"lit": "the six characters \\u0000"},          # an escaped backslash
        {"cjk": "漢字", "accent": "café"},
    ])
    def test_json_bodies_reach_the_route_intact(self, doc):
        with TestClient(_app()) as c:
            for ensure_ascii in (True, False):
                text = json.dumps(doc, ensure_ascii=ensure_ascii)
                r = _post_raw_json(c, "/objects", text)
                assert r.status_code == 200, r.text
                assert r.json() == {"got": doc}

    def test_with_the_request_bounds_the_body_still_arrives(self):
        with TestClient(_app(with_bounds=True)) as c:
            r = c.post("/objects", json={"a": [1, 2, 3]})
        assert r.json() == {"got": {"a": [1, 2, 3]}}

    def test_malformed_json_is_left_to_the_route(self):
        with TestClient(_app(), raise_server_exceptions=False) as c:
            r = _post_raw_json(c, "/objects", '{"a": "\\u0000"')
        # Not a 422 from the guard: the route's own parsing answers it.
        assert not (r.status_code == 422
                    and r.json().get("detail", [{}])[0].get("type") == "invalid_text")

    def test_other_bodies_are_not_read(self):
        """An upload or N-Triples body passes unbuffered; its route checks it."""
        raw = b"<urn:a> <urn:b> \"x\x00y\" ."
        with TestClient(_app()) as c:
            r = c.post("/upload", content=raw,
                       headers={"content-type": "application/n-triples"})
        assert r.status_code == 200
        assert REACHED == [raw]

    def test_a_form_body_still_arrives(self):
        with TestClient(_app()) as c:
            r = c.post("/login", data={"username": "bob"})
        assert r.json() == {"user": "bob"}


def test_find_bad_text_checks_query_names_as_well():
    scope = {"path": "/x", "query_string": b"a%00=1", "headers": []}
    loc, reason = find_bad_text(scope, None)
    assert loc == ["query", "a\x00"] and "NUL" in reason


def test_the_app_installs_the_guard():
    """Wired in the real app, innermost (added before CORS)."""
    # Read the source, do not import it: the module imports the session
    # middleware, which needs `itsdangerous`, a server-only dependency the
    # unit job (`.[dev]`) does not install.
    import importlib.util
    from pathlib import Path

    spec = importlib.util.find_spec("vitalgraph.impl")
    src = (Path(spec.submodule_search_locations[0]) / "vitalgraphapp_impl.py").read_text()
    guard = src.index("add_middleware(TextGuardMiddleware)")
    assert guard < src.index("CORSMiddleware,")
    assert guard < src.index("add_middleware(RequestBoundsMiddleware)")
