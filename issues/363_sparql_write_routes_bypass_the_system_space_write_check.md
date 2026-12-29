# 363 — SPARQL write routes bypass the system-space write check

## Status: FIXED 2026-12-28 (option 2: the check is inside `require_space_write`), unit-tested through the real routers and VERIFIED live on the vg test stack

## Fix (2026-12-28)

`require_space_write` (`vitalgraph/auth/role_dependencies.py`) now calls
`require_system_space_write` first. Every route that checks write access,
the ten SPARQL write routes and both `/triples` write routes included, refuses
a non-admin write to a `PROTECTED_SPACES` space with 403 before any work. The
routes that already called both checks run it twice, harmlessly. No non-admin
write to `sp_kg_types` was legitimate: the kgtypes, kgprototypes and objects
routes already refused one.

Test: `tests/unit/api/test_system_space_write_routes.py` (49 cases). It mounts
the real SPARQL update/insert/delete/graph and triples routers with a fake
login and a mock space manager. For all 12 write routes:
- a wildcard `{'*': 'rw'}` user and a user granted `sp_kg_types: rw` get 403
  on `sp_kg_types`, and the space manager is never touched;
- the wildcard user still reaches the space manager on an ordinary space;
- an admin passes the check on `sp_kg_types`.

With the new call removed, 25 of the 49 fail (every refusal case and the
direct check).

Live: `tests/api/test_system_space_write_api.py` (13 cases), run on the vg
test stack built from the working tree on a scratch EC2 instance
(`scripts/scratch_stack.sh`, `vgtest_core`), inside the app container. A real
`user`-role login granted `sp_kg_types: rw` sends a harmless write (an
`INSERT DATA` into, or a graph operation on, a fresh probe graph) through each
of the 12 write routes: all 403, and the probe graph stays empty, read as
admin. The same login still writes its own space. **13 passed.** Negative
control on the same stack: with the new call removed from the installed module
and the app restarted, 12 of the 13 fail (every refusal case); restored, 13
pass.

A `'*'` grant cannot be stored through the users API (`user_space_access`
references `space`); it arrives only in login claims, so it is covered by the
unit test. A direct grant takes the same `require_space_write` path.

## What

`sp_kg_types` is a system space. Writes to it are meant to be admin-only. The
check that enforces this, `require_system_space_write`, is called by the
kgtypes, kgprototypes and objects routes. No SPARQL write route calls it.

Every SPARQL write route checks `require_space_write` alone. That check passes
for any non-admin user whose space map grants `rw`, including through the `'*'`
wildcard. So a non-admin user with `{'*': 'rw'}` can write to, clear or drop
graphs in `sp_kg_types` through SPARQL. For example
`POST /api/graphs/sparql/update?space_id=sp_kg_types` with `CLEAR ALL`.

The SPARQL routes run whatever update string they are given, so the narrower
route names do not limit the damage. `/sparql/insert` will run `CLEAR ALL`.

## Evidence

All at HEAD.

- `vitalgraph/auth/role_dependencies.py:105-128`: `require_system_space_write`
  raises 403 when `space_id in PROTECTED_SPACES` and the role is not admin.
- `vitalgraph/constants.py:13`: `PROTECTED_SPACES = frozenset({SP_KG_TYPES})`.
- `role_dependencies.py:70`: `get_space_access` resolves
  `spaces.get(space_id) or spaces.get('*')`, so a wildcard `rw` grant covers
  `sp_kg_types`.
- Callers of `require_system_space_write`: `kgtypes_endpoint.py` (8 routes),
  `kgprototypes_endpoint.py` (4), `objects_endpoint.py` (3). No other file.
- The ten SPARQL write routes, each with `require_space_write` only:

  | route | file:line |
  |---|---|
  | `POST /api/graphs/sparql/update` | `sparql_update_endpoint.py:47` |
  | `POST /api/graphs/sparql/update-form` | `sparql_update_endpoint.py:63` |
  | `POST /api/graphs/sparql/insert` | `sparql_insert_endpoint.py:47` |
  | `POST /api/graphs/sparql/insert-form` | `sparql_insert_endpoint.py:64` |
  | `POST /api/graphs/sparql/insert-data` | `sparql_insert_endpoint.py:82` |
  | `POST /api/graphs/sparql/delete` | `sparql_delete_endpoint.py:47` |
  | `POST /api/graphs/sparql/delete-form` | `sparql_delete_endpoint.py:64` |
  | `POST /api/graphs/graph` (CREATE/DROP/CLEAR/COPY/MOVE/ADD) | `sparql_graph_endpoint.py:75` |
  | `PUT /api/graphs/graph` (create) | `sparql_graph_endpoint.py:137` |
  | `DELETE /api/graphs/graph` (drop) | `sparql_graph_endpoint.py:158` |

- The update, insert and delete routes all pass the raw string to
  `execute_sparql_update` (`sparql_update_endpoint.py:108`,
  `sparql_insert_endpoint.py:136`, `sparql_delete_endpoint.py:114`). None checks
  the operation type.
- `_include_space_router` (`vitalgraphapp_impl.py:1210-1219`) adds only
  `resolve_request_space`. There is no router-level guard.

Outside SPARQL, `triples_endpoint.py:85,102` has the same gap. It is not in
scope here, but a fix at the router level would cover it too.

## Why it matters

`sp_kg_types` holds the shared KG type definitions that other spaces read.
A non-admin with a wildcard grant can delete them with one request. The REST
type routes refuse that same user. The protection exists, but it is
per-route, and the SPARQL routes are the widest write surface.

## Options

1. **Add the check to each route.** Call `require_system_space_write` before
   `require_space_write` in all ten routes. Small. Easy to miss on the next new
   route.
2. **Make it part of `require_space_write`.** Writes to a protected space need
   admin, whatever the route. One place, covers every current and future write
   route, including `/triples`. Check first that no legitimate non-admin write
   to `sp_kg_types` goes through a route that does not call the system check
   today.
3. **A router-level dependency** on the write routers. Same coverage as 2 for
   the routers it is attached to, but read and write routes share routers, so
   it needs a method check.

2 is the smallest change that closes the class.

## Tests

- API test, vg test stack: create a non-admin `user` with `spaces={'*': 'rw'}`.
  For each of the ten routes, send a harmless write to `sp_kg_types` (an
  `INSERT DATA` into a probe graph, or a graph op on a probe graph). Expect 403.
  Never use `CLEAR` or `DROP` on a real graph. Clean up as admin.
- The same user writing to an ordinary space still succeeds.
- A unit test over the FastAPI app that lists every non-GET route taking
  `space_id` and asserts the system-space check runs for it, so a new route
  cannot skip it.

## Evidence on the dev stack (2026-12-21)

Not probed live: no write was sent to a system space and no user was created.
Re-read against the code the dev image was built from:

- All ten SPARQL write routes still call `require_space_write` only
  (`sparql_update_endpoint.py:47,63`, `sparql_insert_endpoint.py:47,64,82`,
  `sparql_delete_endpoint.py:47,64`, `sparql_graph_endpoint.py:75,137,158`).
- `require_system_space_write` is called only from `kgtypes_endpoint.py`,
  `kgprototypes_endpoint.py` and `objects_endpoint.py`.
- `_include_space_router` (`vitalgraphapp_impl.py:1210-1219`) adds only
  `resolve_request_space`, which has no system-space check.
- `get_space_access` still resolves `spaces.get(space_id) or spaces.get('*')`.

The claim stands as written. A live test is still needed, done as the Tests
section describes.
