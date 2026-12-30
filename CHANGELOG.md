# Changelog

Notable changes per release. Dates are the release date, not the first commit.

## 0.0.53 — 2026-12-30

14 commits since 0.0.52.

**Large writes, round 2.** The write prefetch now also warms the edge table and
the derived tables the write fills, and the trigram index's merge moved out of
the write. On a 14.4M-quad space, cold, a decision-sized write (8,165 quads)
went from ~11.3 s to ~6.1 s. The part after the prefetch went from ~7.4 s to
~2.2 s.

**Less maintenance load during writes.** The graph-registration check, the
slot-sort gap check and the stats recompute read far less. The term table's
trigram index covers literal values only, 1/70 to 1/120 of its former size
on URI-heavy spaces.

Also: every write route refuses a non-admin write to a system space (`363`); NUL
text is refused with 422 on every route (`379`); prototype reads resolve global
types; `field_weights` on KG type search setup.

The TypeScript client 0.1.10 carries `field_weights`.

**Before deploying, read §Per install: three steps, two of them after the
server, and one check before it.**

### Per install

Run as the role that owns the tables (`vitalgraph_user` on production). Each
step is idempotent and dry-run by default, and takes `--dsn`.

0. **Before the deploy, check which logins write `sp_kg_types`** (`363`). A
   non-admin login, including one with a wildcard `rw` grant, now gets 403 on
   any write to a system space. Make it admin, or move its writes to an admin
   login.
1. `python scripts/migrate_trgm_pending_list_limit.py`, then `--apply`.
   **Either side of the deploy; before is better.** Sets
   `gin_pending_list_limit` (32 MB) on each space's trigram index. It is
   catalog-only, but takes a brief ACCESS EXCLUSIVE lock on the index, so each
   attempt uses a 2 s lock timeout and retries.
2. `python scripts/migrate_drop_redundant_quad_indexes.py`, then `--apply`,
   **after the new server is serving.** Drops `idx_{space}_edge_edge` (`381`),
   which the edge primary key already covers. `DROP INDEX CONCURRENTLY`
   (a plain `DROP INDEX` on a partitioned edge table), with both timeouts
   disabled for the session. An older server would only log the index as
   missing.
3. `python scripts/migrate_trgm_literal_only.py`, then `--apply`, **after the
   new server is serving** (`383`). Rebuilds each trigram index over literal
   terms only:
   - build the new index concurrently, drop the old one concurrently, rename;
     text search keeps an index throughout;
   - restartable after an interruption;
   - an older server against the new index would scan the term table for some
     text queries, hence the order.

**No step** for the write-path changes, the maintenance changes or the fixes.

### Changed — large writes

- **The prefetch warms the edge table's indexes,** using edge rows computed
  from the write's quads. Cold on the 14.4M-quad space: edge sync 1.8 s →
  0.15 s.
- **The derived-table syncs warm their own tables first.** Frame-slot,
  entity-slot-sort and frame-prop-sort run their derivation SELECT, then probe
  every index of the target table in parallel, then insert. Each probe is pinned
  to the index it warms. Cold: the three syncs 3.2 s → 1.4 s.
- **The trigram pending list is merged by maintenance, not by the write that
  fills it.** The index carries a 32 MB pending-list limit and every cycle
  merges the list. This removes a ~1 s merge from four large writes in five.
- **The prop-sort syncs read by the write's subjects,** not a bitmap of the
  space. **The slot-sort walk starts only from nodes that can start it.**
  Together about 0.2 s off a decision write.
- **`idx_{space}_edge_edge` is gone** (`381`): one less index write per edge,
  about 3 MB less WAL per decision write. Every query that used it is served
  by the edge primary key at the same cost.

Settings, all optional (environment variables):

| variable | default | |
|---|---|---|
| `VG_WRITE_PREFETCH_DERIVED` | on | `0` keeps only the quad and term probes |
| `VG_TRGM_PENDING_LIST_LIMIT_KB` | 32768 | the trigram index's pending-list limit; `0` leaves the server default |
| `VG_STATS_RECOMPUTE_MAX_PARALLEL_WORKERS` | 0 | parallel workers for the stats recompute; empty leaves the planner's setting |

### Changed — maintenance

- **The graph-registration check walks the context index,** one descent per
  graph, instead of reading every quad (`382`): cold, 4.5 s → 4 ms on 14.4M
  quads. It falls back to the old query while a bulk import has the index
  dropped.
- **The slot-sort gap check is set-based** (`380`): three index range reads
  joined, instead of two probes per slot. Cold, 83 s → 1.7 s, same counts.
- **The stats recompute runs without parallel workers** by default. Its
  aggregates stream ordered index scans, so parallel workers added only merge
  work. Cold: 61.7 → 50.2 s on 74.5M quads, same reads, one session instead of
  three. It writes its keys in index order, so a parallel plan no longer sorts
  every group twice. A recompute that times out backs off (1 h, doubling to
  24 h) (`351`).
- The analytics type distributions walk the distinct types instead of matching
  every term's text. Same results.

### Changed — behaviour a caller will see

- **Text search over URI text is no longer indexed** (`383`). The trigram
  index covers literal terms only: 296 MB → 2.4 MB on the 14.4M-quad space,
  813 MB → 11 MB on the 74.5M one. A plain `CONTAINS` / `STRSTARTS` /
  `STRENDS` / `REGEX` on a value is unchanged, and faster. On `STR(?x)`, the
  only form that searches a URI's text, it is evaluated over the rows the rest
  of the query produced, so it still finds URI matches. It is refused with an
  error naming STR() when nothing else bounds the pattern and the term table has
  over 1M rows.
- **Every write route refuses a non-admin write to a system space**
  (`sp_kg_types`) with 403 (`363`). The SPARQL update and `/triples` routes
  used to check only that the login could write the space, which a wildcard
  grant passed.
- **NUL bytes and lone surrogates are refused with 422 on every route,** naming
  the location (path, query, JSON or form body), before any route runs (`379`).
  They used to reach PostgreSQL as a 500 on routes 0.0.52 had not covered.
- **Prototype reads resolve types held in `sp_kg_types`' global types graph,**
  for anyone who can read the prototype. Such a slot counts towards `arity`.

### Added

- `field_weights` on `GET` / `POST /api/graphs/kgtypes/search-setup`: `true`
  when the type mappings have FTS field weights, `false` when POST would still
  apply the defaults, `null` when the database lacks the weight column. Python
  and TS clients.

### Fixed

- A REGEX using XPath class escapes (`\p{L}`, `\i`, `\c`) is matched under an
  ICU collation, which no index on the term text serves. It was pushed down as a
  full scan of the term table. It is now pushed with a required literal ANDed in
  front, or not pushed at all (`383`).

## 0.0.52 — 2026-12-27

7 commits since 0.0.51.

**Large writes are faster** (`377`). A 10,000-quad write no longer rebuilds the
space's histograms, skips lookups for subjects it has just created, warms its
index pages before it takes its lock, and the maintenance job waits for it.
Also: **FTS field weights**, **frame form types**, two KG type search mappings
instead of four, and 16 fixes.

The TypeScript client 0.1.9 carries the new search-mapping and KG entity
options.

**Before deploying, read §Per install: two required steps, one of them after
the server.** Upgrading from 0.0.50 straight to 0.0.52 also needs 0.0.51's
step.

### Per install

Run as the role that owns the tables (`vitalgraph_user` on production). Each
step is idempotent and dry-run by default, and takes `--dsn`.

1. `python -m vitalgraph.db.migrations.migrate_fts_field_weights`, then
   `--apply`. **Either side of the deploy.**
   - Adds `weight` to every `{space}_search_mapping_property`, and
     `search_text_weighted` plus the weighted tsv trigger to every FTS table
     (and `entity_registry_fts_entity` if present).
   - Changes no ranking by itself: both columns start NULL and no stored
     tsvector is rewritten.
   - One short transaction per table, bounded by `--lock-timeout` (10 s). A
     table that times out is reported; re-run it.
   - A server running without it indexes unweighted, logs the missing step
     once per table, and picks up the columns within 5 minutes.
2. `python -m vitalgraph.db.migrations.migrate_kgtype_redundant_mappings`, then
   `--apply`, **after the new server is serving**: an older server expects four
   KG type mappings and would recreate them.
   - Removes each space's KGEntityType / KGFrameType `kgtype_default` mappings.
     As older versions created them they indexed what the base mapping does, so
     no search result changes.
   - A mapping an operator customised is removed too, and that space's types
     are re-queued; the dry run says which. **Read it first.**
3. Optional, per space with KG type search (at least `sp_kg_types`):
   `POST /api/graphs/kgtypes/search-setup?space_id=…` applies the default
   weights and **re-indexes every type in the space**. Run it in a quiet
   window. Until then, type search ranks as before.
4. Optional: `scripts/backfill_kg_form_types.py --all --dry-run`, then per
   space. Stamps Assertion or Aspect on frames that have no form type. The dry
   run's `changed` count is the number of frames that move between the Frames
   tabs. Cost not measured at scale: dry-run one large space first.

**No step** for the write-path changes, the fixes or the removals. Before
deploying, check that no config uses `type: oxigraph` (it never worked).

### Changed — large writes (`377`)

- **No histogram rebuild on an ordinary large write.** A write rebuilds value
  histograms only if it grows the space by 50% or more; it used to whenever it
  held 10,000+ quads. A failed rebuild logs its real exception. For a space
  much larger than the write, this phase was most of the write's time.
- **New subjects skip the derived-table lookups,** using which terms the write
  itself inserted; edge rows are built from the write's own quads.
- **Write prefetch.** Before a write of 1,000+ quads takes its transaction and
  lock, parallel read-only probes on their own small pool warm the quad and
  term index pages it will touch. Locally: quad-insert disk reads down 95%,
  insert ~2.1 s → ~0.7 s. Best effort: a timeout or error skips it.
- **Maintenance waits for large writes.** A write of 1,000+ quads holds a
  shared transaction-level advisory lock; the maintenance job waits before each
  step while any is held, for at most 120 s per step, and logs the wait.

Settings, all optional (environment variables):

| variable | default | |
|---|---|---|
| `VG_WRITE_PREFETCH` | on | `0` turns the prefetch off |
| `VG_WRITE_PREFETCH_POOL` | 4 | the prefetch pool's max connections per server process |
| `VG_WRITE_PREFETCH_MIN_QUADS` | 1000 | smallest write that prefetches |
| `VG_WRITE_PREFETCH_TIMEOUT` | 5 | seconds, also the probes' statement and lock timeout |
| `VG_MAINTENANCE_YIELD_MIN_QUADS` | 1000 | smallest write maintenance waits for |
| `VG_MAINTENANCE_YIELD_MAX_S` | 120 | longest wait per step; `0` turns waiting off |
| `VG_MAINTENANCE_YIELD_POLL_S` | 1 | re-check interval |
| `VG_MAINTENANCE_MAX_PARALLEL_WORKERS` | unset | caps parallel workers for maintenance queries |

### Added — FTS field weights

- A search-mapping property can carry a weight `A`-`D` (none = `D`). Rows of a
  mapping that weights anything above `D` store per-weight texts, and the
  trigger builds a weighted tsvector, so `ts_rank_cd` scores a name match above
  a description match.
- The weighted texts carry a fingerprint of `search_text`, so a server that
  updates only `search_text` (an older build, after a rollback) gets a plain
  tsvector rather than a stale weighted one.
- **Defaults:** KG type search weights the type's name and slot type name /
  label A and its description B; the entity registry weights the primary name
  A and aliases B.
- **Unchanged by design:** unweighted indexes (the trigger computes exactly the
  old tsvector) and hybrid search (its lexical arm ranks with equal weights).
- API: `PUT /api/search-mappings/{mapping_id}/properties/{property_id}` sets or
  clears a weight; `weight` on property create and on every property returned;
  config export / apply carry it. Python `add_property(weight=)` /
  `set_property_weight`, TS `setPropertyWeight` / `weight`. UI: a weight
  selector on the search-mapping detail page.

### Added — frame form types

- `GET /api/graphs/kgentities` (list and count) filters on `form_type`
  (`DYNAMIC`, `STRUCTURED` or a URI). Python `form_type=`, TS `form_type`. UI: a
  form-type filter on the KG Entities page.
- `scripts/backfill_kg_form_types.py` (§Per install 4). Frames are Aspect when
  an `Edge_hasEntityKGFrame` or `Edge_hasKGFrame` in their graph points at them,
  else Assertion. It never changes an existing value or touches entities.

### Changed — behaviour a caller will see

- **KG type search uses two `kgtype_default` mappings, base and KGSlotType.**
  `GET /api/graphs/kgtypes/search-setup` reports `mappings_expected: 2`; the
  POST removes the two old mappings from its space and answers `updated`.
- **NUL characters and lone surrogates in text are refused** as
  `invalid_request` with a reason, on REST, SPARQL and import. They were a 500
  or a PostgreSQL error (`376`).
- **SPARQL timeouts and update refusals keep their message**; an unknown update
  type raises (`376`).
- **Upload filenames are reduced to their base name**, so a `../` name stays in
  staging; deleting a job removes its staged upload (`376`).
- Post-commit sync failures log at WARNING; query results no longer log at INFO
  (`376`).
- The docs state that only simple entailment is supported: no RDFS / OWL
  inference, and `SERVICE` is refused (`376`).

### Removed

- The `oxigraph` backend type. It named a package of empty files and failed on
  import; a config naming it now gets "Unsupported backend type".
- The unregistered `/api/vector-mappings` server and client code (search
  mappings replaced it). `migrate_vector_geo_schema` no longer creates the
  retired `{space}_vector_mapping` tables.
- 19 empty stub modules, and the unused `transfer_utils` URL fetcher (`376`).

### Dependencies

- TS client dev tools: `vitest` 4.1.12, `tsup` 9 (`esbuild` 0.28.2). Clears the
  `esbuild`, `tinypool` and `@vitest/mocker` advisories; none ships in the
  client.

### Fixed

- **Space rename, re-key and the storage-key migration refused every space
  created on 0.0.51,** or migrated by `migrate_mapping_key_unique`: the
  `uq_{space}_*_mapping_key` indexes were not mappable. Nothing was changed when
  it refused (`378`).
- Any N-Triples or N-Quads import containing a blank node failed with "too many
  values to unpack" (`359`).
- A full FTS re-populate kept each existing row's old tsvector. It now
  recomputes.
- The import CLI works on storage-keyed spaces; a job import reports its quad
  count; the graph-registration watch ignores `urn:default` (`376`).
- `migrate_mapping_key_unique`'s docstring said order against the deploy did
  not matter; it now says to run it after the new server, as the 0.0.51 notes
  do.

## 0.0.51 — 2026-12-15

22 commits since 0.0.50.

New: **KG prototypes**, which say how a type is composed: ordered frames and
slots, with cardinality and constraints, several per type. They come with a
read / write / search API, Python and TS clients, and UI pages.

Also:
- **KG type search can be set up on any space** in one idempotent call.
  Optionally it includes each type's documentation.
- **`/kgtypes` reads take a `graph_id`**, for example one account's types graph
  in a shared space, with the same scoring.
- **Hybrid type search ranks by the type's name.**
- Search and fuzzy mappings are unique per (index, mapping type, type URI).
- `/objects` writes to `sp_kg_types` need admin.
- Fixes to concurrent `/objects` writes (`357`, `358`) and an entity lock (`173`).

The TypeScript client 0.1.8 carries the same additions.

Guide: `docs/kg_types_and_prototypes.md`. **Before deploying, read §Per install:
it has one required step, after the server.**

### Per install

Run as the role that owns the tables (`vitalgraph_user` on production).

1. `scripts/migrate_mapping_key_unique.py --all`, then `--apply`, **after the
   new server is serving**. It is correct in either order, but with the old
   server still running, the new unique indexes would turn its repeated mapping
   creates into 500s.
   - The dry run lists each space's duplicate search / fuzzy mappings and the
     missing unique indexes.
   - `--apply`, per space in one locked transaction:
     - search duplicates: keeps the lowest mapping id (the only one ever used)
       and moves the others' index associations onto it;
     - fuzzy duplicates: merges the others' properties into the kept mapping;
     - deletes the duplicates;
     - creates `uq_{space}_{search|fuzzy}_mapping_key`.
   - Idempotent. Until it runs, the server still prevents new duplicates (an
     advisory lock); existing ones stay.
2. Optional, per space that stores KG types outside `sp_kg_types` and wants type
   search: `POST /api/graphs/kgtypes/search-setup?space_id=…` (or
   `client.kgtypes.setup_search`). Idempotent; it queues the space's existing
   types for indexing.

### Added — KG prototypes (server, Python and TS clients, UI)

- **Read:** `GET /api/graphs/kgprototypes/entity` and `/frame` (by `uri`,
  `uri_list` or type URI; `include_documentation`), and `GET /kgprototypes`
  (paged). Each view is complete and ordered.
- **Write:** `POST /kgprototypes/entity` and `/frame` replace one prototype and
  write only the difference. Results are `created` / `updated` / `no_op`;
  `invalid_request` lists every problem and writes nothing.
  - Ownership: a frame owns its slots; an entity owns only its frame links;
    types are never written.
- **Delete:** `DELETE /kgprototypes/entity` and `/frame`. Nothing cascades. A
  frame prototype in use is refused unless `force=true`.
- **Search:** `GET /kgprototypes/search` finds prototypes by their type, using
  the space's KG type search. In a space without the type index it answers by
  type name (`mode: "name"`).
- **UI:** a KG Prototypes page (list, search, delete); a detail page with an
  editor (reorder, min / max, add / remove slots or frame links); a panel on KG
  type pages. Type links open the type in the prototype's own space. KG type
  pages honour `/space/:spaceId/kg-types/:id`.
- Requires `vital-ai-haley-kg==0.1.27` (pinned).

### Added — KG type reads in any graph

- `GET /api/graphs/kgtypes` (list, `uri`, `uri_list`), `/kgtypes/search` and
  `/kgtypes/documentation` take an optional `graph_id`, for example one
  account's types graph in a shared space.
  - Search scoped this way scores exactly as the types graph does, including
    the hybrid name term.
  - Without `graph_id`: list and get read the types graph, and search and
    documentation cover the whole space, all unchanged.
  - Python `graph_id=`, TS `graphId` / `options.graph_id`.
- `GET /api/fts-indexes` reports each index's `rank_normalization`, so two
  spaces' index settings can be compared.
- TS client: `kgtypes.getByUris` sent `uris`, which the server ignored (it
  returned a plain list page). It now sends `uri_list`.

### Added — prototype reads

- `include_results=false` on `GET /kgprototypes`, `/kgprototypes/entity` and
  `/kgprototypes/frame` returns the views without the stored quads, about 5×
  smaller. The default is unchanged. The UI list page and the KG type page panel
  use it.
- The prototype fetch forces custom query plans. After five runs the generic
  plan made the slot-edge lookup about 4× slower (`issues/309` pattern). In an
  interleaved A/B, the fetch SQL for a page of 20 frames went from a 41-43 ms
  median to 33-36 ms.

### Added — KG type search on any space

- `POST /api/graphs/kgtypes/search-setup?space_id=` creates what is missing of
  the `kgtype_default` vector index, FTS index and mappings, then queues the
  space's existing types for indexing. Results are `created` or
  `already_exists`.
- `GET` on the same path reports whether the space is ready.
- Clients: Python `kgtypes.setup_search` / `get_search_setup`, TS
  `kgtypes.setupSearch` / `getSearchSetup`.
- **A type's documentation can be part of its search text:**
  `include_documentation=true` on the setup call, off by default.
  - Turning it on adds `hasKGDocumentContent` to the space's kgtype mappings
    and re-queues the types. The result is `updated`.
  - A type is re-indexed when its documentation (a `KGDocument` linked by
    `Edge_hasKGEdge`) is written, edited or deleted, through
    `/kgtypes/documentation` or `/objects`.
  - The bulk populate and reindex paths include it too.

### Changed — behaviour a caller will see

- **`/objects` writes (POST, PUT, DELETE) to `sp_kg_types` require the admin
  role** (403 otherwise), as `/kgtypes` and `/kgprototypes` already did. Before,
  this rested on space grants alone. Other spaces are unaffected.

- **Hybrid type search ranks by the type's name as well.**
  - `/kgtypes/search` and `/kgprototypes/search` with `hybrid` add 0.15 × the
    share of the type name's stems found in the query. The returned score
    includes it.
  - On 24 labelled FrameNet queries, mean reciprocal rank went from 0.61 to
    0.75 ("killing someone" → `Killing`, rank 11 → 1).
  - Vector and full-text modes are unchanged.
- **The KG Types page works in any space** (`/space/:spaceId/kg-types`):
  - space switcher, and the type search state with a set-up button;
  - links, create and Back stay in the space;
  - after a delete while searching, the results refresh (the deleted row stayed
    before).

- **`POST /api/search-mappings` and `POST /api/fuzzy-mappings` return an
  existing mapping with the same (index, mapping type, type URI)** unchanged,
  as `already_exists`, instead of inserting a duplicate. Use `PUT` to change a
  mapping.
- **Adding a property already on a mapping** returns `already_exists` (was an
  error). A fuzzy add-property on a missing mapping returns `not_found` (was a
  500).
- **`/objects` create checks URI conflicts per graph, not per space.** A
  conflict is HTTP 200 `already_exists`. The Python client no longer reports
  `created=True` for it.

### Dependencies

- **Jena sidecar:** `jackson-databind` 2.18.10 → 2.18.11 (two denial-of-service
  advisories). The sidecar does not use the affected features, polymorphic type
  IDs or object-identity forward references, but it is the one flagged
  dependency that runs in production.
- **`frontend/` and `vitalgraph-client-ts/` lockfiles** refreshed within the
  existing ranges (no `package.json` changes):
  - `react-router` 7.18.7, `vite` 6.4.6 / 7.3.8, `vitest` 4.1.12 (frontend);
  - `cross-spawn`, `source-map-js`, `fast-uri`, `handlebars`,
    `brace-expansion`, `minimatch`, `typescript-eslint`.
- **Still open, needing a major version:** `deepmerge-ts` (via
  `flowbite-react`), and the client's `vitest` 3.x chain (`tinypool`,
  `@vitest/mocker`).

### Fixed

- `/objects` update ran its delete outside its own transaction (not atomic).
  Search indexes could lag by up to 10 s after an update (`357`).
- Concurrent `/objects` writes in one space timed out (HTTP 500) on shared new
  terms. A lock timeout is now `store_failed` (`358`).
- `update_entity_subject_only` takes the entity lock and re-checks existence
  under it (`173`).
- `/objects` writes to KG prototype objects take the prototype's lock, the same
  lock the prototype API takes.

## 0.0.50 — 2026-12-10

92 commits since 0.0.49. New in the entity registry: **batch identifier
endpoints and an idempotent identifier add**, so a client reconciling many
external records makes one call per batch instead of two or three per record.
The rest is SPARQL performance and correctness (`293`, `333`, `334`, `340`,
`341`), space create/delete across instances (`342`, `348`), maintenance-job
scheduling (`343`, `344`, `349`, `353`–`356`), FTS for Chinese/Japanese text,
and deployment pins. The TypeScript client 0.1.7 adds the same registry
methods (published after the 0.0.50 tag).

### Per install

Run as the role that owns the tables (`vitalgraph_user` on production).

**Before deploying the server:**

1. `scripts/install_sql_functions.py --apply` — new SQL functions for the `cjk`
   FTS language and its ranking. Until it runs the server refuses a `cjk` index
   and names the script; existing `cjk` indexes keep `ts_rank_cd` (`333`).

**After deploying the server:**

2. `scripts/migrate_edge_endpoint_covering.py` — covering indexes on the edge
   endpoints, built `CONCURRENTLY`; idempotent, skips a partitioned edge table
   (`293`).
3. `scripts/migrate_edge_types_maintained.py --all --apply` — marks every
   existing space's edge types as maintained and sets the database-wide flag
   (exit 1 if any space could not be marked: re-run). Until then spaces keep
   the slower quad checks. **To roll back, run `--disable` BEFORE the rollback
   starts**, while only new tasks serve (`293`).
4. `apps/entity_registry/per_entity_unique_identifiers.py --report`, then
   `--apply` (production: `--db PREFIX --ssl require`). Retracts duplicate
   active identifier rows (an entity holding the same value twice), keeping the
   `is_primary` row else the lowest id, each with a change-log row naming the
   kept one, then builds `ux_identifier_entity_ns_value_active` `CONCURRENTLY`.
   Sets its own `statement_timeout` / `lock_timeout` (`--statement-timeout`,
   `--lock-timeout`, default 0 / 30min); reports the blocking session on a lock
   timeout; a re-run repairs an invalid index. **Only after this release is
   serving.** Not required for correctness (adds are idempotent without it).
5. Optional, read only: `apps/entity_registry/check_same_as.py` lists entities
   with more than one active outgoing same-as link (resolution is undefined for
   them) and same-as links recording an acquisition, with the API calls to
   move each to an `acquired_by` relationship.
6. The new `acquired_by` / `acquirer_of` relationship types are seeded by
   `apps/entity_registry/migrate.py --create-only`; or add them through the
   relationship-type metadata API.

### Added — entity registry (server and Python client)

- **`POST /api/registry/identifiers/lookup-batch`**: who holds each
  `(namespace, value)` pair, up to 1,000 pairs. Optional per entity: its active
  identifiers in given namespaces (`include_identifiers`) and distinct-value
  counts (`include_counts`); with `resolve_merged`, each merged entity's
  same-as chain is classified (`resolved` / `ambiguous` / `cycle` /
  `depth_limit` / `deleted`) and `canonical_entity_id` is set only when
  `resolved`. Holders per pair are capped (`max_entities_per_pair`, default 20,
  max 100; live entities kept first) and each response is bounded (5,000
  matches, 20,000 identifiers): a response answers a prefix of the pairs and
  lists the rest in `unanswered` with `complete: false`; the first pair always
  fits.
- **`POST /api/registry/identifiers/count-batch`**: distinct active values per
  namespace for up to 1,000 entity ids; unknown and deleted ids reported apart.
- **`POST /api/registry/identifiers/add-batch`**: up to 500 independent adds,
  one transaction each, per-item status in request order.
- **`GET /api/registry/capabilities`**: the registry features this server
  implements, its limits and its version. A server older than this answers 404.
- Python client: `lookup_by_identifiers`, `lookup_by_identifiers_all`
  (resubmits `unanswered` until done), `count_identifiers`, `add_identifiers`,
  `get_capabilities`; `IdentifierEnvelope.holder_entity_id`; typed
  `BatchEntity`.
- **TypeScript client 0.1.7** (published after the 0.0.50 tag):
  `entityRegistry.lookupByIdentifiers`, `lookupByIdentifiersAll`,
  `countIdentifiers`, `addIdentifiers`, `getCapabilities` (a 404 from an
  older server is `not_found` with no features) and `addIdentifierWithStatus`
  (keeps `status` and `holder_entity_id`; `addIdentifier` is unchanged);
  `OperationStatus` gains `QUERY_FAILED` and `CONFLICT`. Additive; 0.1.6
  callers are unaffected.
- Statuses: malformed or over-limit requests are `invalid_request` in a 200
  body; a read the database fails is `query_failed`, a write `store_failed`
  (retryable), never an empty-looking success.
- FTS: a **`cjk` index language** for Chinese and Japanese text, ranked by
  rarity-weighted coverage; FTS language changes are validated, including in
  dry runs (`333`).
- Maintenance: the cycle log line carries per-step and per-space timings
  (`353`).

### Changed — behaviour a caller will see

- **Adding an identifier the entity already holds returns `already_exists`**
  with the existing identifier and `holder_entity_id`, instead of `created`
  and a second row. A client counting `created` sees fewer. A declared-unique
  value held by another entity is still `already_exists`, now with
  `identifier: null` and that entity as `holder_entity_id`.
- **`create_entity` and the JSONL import write a value listed twice once.**
- **`/identifiers/lookup` returns holders in `entity_id` order**, previously
  undefined. The order carries no meaning: pick a holder by `type_key` /
  `status`, not by position. It now loads the entities in one batch.
- `acquired_by` is no longer documented as a same-as relationship type: an
  acquisition is a relationship (`acquired_by` / `acquirer_of`), not identity.
  Same-as create behaviour is unchanged.
- An identifier namespace over 255 characters or value over 500 is refused as
  `invalid_request` instead of failing in the database.

### Fixed — SPARQL

- Under `FROM` / `FROM NAMED` a pattern keeps every matching triple, not only
  the first (`334`).
- A `vg:` search inside `GRAPH <g>` reads `g`'s side-table rows (`333`).
- `VALUES` numbers compute, `xsd:integer` of a number truncates, and a cast of
  a string constant no longer fails the query (`340`, `341`).
- Edge-type marks are read only after the migration has run, so a mixed
  rollout or rollback can't return wrong rows (`293`); hop-wise SQL is the same
  in every process.
- Fuzzy: `ORDER BY` a fuzzy score works; any mapping type can be populated;
  the index is the union of enabled mappings (`337`–`339`).
- Type agreement rescans a space only after it has been quiet for 30 minutes,
  and its edge scan uses a hash join instead of millions of index probes
  (`344`, `354`, `355`).

### Fixed — spaces, KG, documents, storage

- A space created on one instance is usable on every other at once; one create
  per id per process; a create that fails partway drops the tables it built;
  a lost create can't delete the winner's rows (`348`).
- A failed space delete is reported as failed and leaves the space whole
  (`342`).
- KG entity create re-checks and writes under the entity lock: two concurrent
  creates no longer both succeed (`336`).
- Segmentation: one vectorization completer per space; stale `vectorizing`
  jobs are swept; a dropped graph takes its job rows (`335`).
- Vector: filtered top-k searches return the k nearest matching rows.
- S3 without configured keys signs with AWS's own credentials (environment,
  then the instance or task role) instead of anonymously.

### Performance

- SPARQL (`293`, `333`): exact sorted-driver pages for a value order; chain
  ends sized and driven by their value filters; hop-wise type checks as hashed
  sets with edge types read off a maintained column; `ORDER BY … LIMIT`
  resolves projected text for the page only; a `vg:` search score is computed
  once per row.
- Prewarm fills its cap by measured access per byte (`346`).
- Conversions run off the event loop; embeddings in batches of 64.
- Maintenance: write-gated diagnostic probes wait a minimum interval per space
  (`349`); the slot-sort shortfall probe runs only when the space changed
  (`343`); the edge drift probe runs under the maintenance budget, with its
  report-only anti-joins on their own 6 h gate (`356`).

### Database and deployment

- Session settings are `SET` after connecting, so they survive a PgBouncer
  pooler, and ride the pool's reset round trip. **Requires asyncpg >= 0.30.**
- PostGIS pinned to 3.7.0 on PostgreSQL 18.4 in the test, planner and CNPG
  images; pins survive PGDG moving on (`347`).
- CI builds the server and sidecar images for linux/arm64 on a release tag.
- Dependencies: `vital-ai-vitalsigns >= 0.1.57`, `asyncpg >= 0.30.0`;
  `alembic` dropped (unused).

## 0.0.49 — 2026-11-01

174 commits since 0.0.48. Stored text with a literal backslash before `n` or `r`
is no longer rewritten (`332`), which is what this release is for: **move
clients and servers to it together**, because the client parses responses and
an old client keeps altering correct stored text. Production builds up to
v0.0.99 already carry most of the server work below; this is the first PyPI
release with it. **Servers: run `migrate_space_storage_key.py` BEFORE deploying, with writers
stopped, then the other per-install migrations below.**

### Fixed — text (client and server)

- **A literal backslash before `n` or `r` survives.** `C:\new` was stored as
  `C:\`, a line break and `ew`, on KG entity create, `add_triples`, and JSONL
  and vital-block import, and a read through the client altered correct stored
  text the same way. LaTeX, regexes and JSON embedded in text were all affected.
  Writes through SPARQL `INSERT DATA` and reads through SPARQL `SELECT` were not.
  **Rows already altered are not repaired**, because a backslash before a real
  line break is also legitimate text and the stored form does not say which is
  which (`issues/332`).
- **The other N-Quads escapes are read**: `\t`, `\b`, `\f`, `\'`, `\uXXXX` and
  `\UXXXXXXXX` stayed as written, so a tab did not survive a JSONL export and
  re-import (`issues/332`).
- **`nquads_text_to_quads` splits lines on CR and LF only.** U+2028, form feed
  and similar characters cut a literal short (`issues/332`).

### Changed — behaviour a caller will see

- **KGQuery `query_mode="direct"` is refused** with `invalid_request`. It read
  predicates no space holds and returned nothing. `query_mode` stays for one
  release, deprecated, and is always `edge` (`issues/298`).
- **Metrics routes require space read access**, as the other space routes do.
- **The JSON slot class URI in the KGQuery model is `KGJSONSlot`**, as the
  ontology has it; it was `KGJsonSlot`.
- **An unbound value sorts lowest**, as SPARQL 15.1 requires: ascending sorts
  put it first and descending last, the reverse of before. The KG list sort
  still puts subjects missing the sort property last, now explicitly
  (`issues/326`).
- **Ordered pages break ties by term uuid**, so a page boundary inside a run of
  equal keys is deterministic (`issues/312`).
- **`ORDER BY` a variable sorts a numeric literal by value**, not by its text
  (`issues/295`), and works on a variable the projection drops (`issues/324`).
- **`SUM`, `AVG` and arithmetic in `BIND` report the promoted datatype** of their
  inputs (`issues/318`, `325`).
- **Documents:** a vector query returns only scored rows,
  `exclude_managed_segments` drops paragraph segments, an explicit
  `search_scope` of `segments` or `summaries` overrides that default, and
  hybrid search scores through either arm (`issues/288`). `PUT` on a document
  replaces and re-segments on a content change.

### Fixed — SPARQL results

A value-correctness pass, each with a test: a `VALUES` row joins a stored term
by the term rather than its text (`316`), and a `VALUES UNDEF` row no longer
unbinds a variable the other side bound (`299`). `SELECT DISTINCT` keeps a
sub-SELECT's `LIMIT` and the query's `ORDER BY` (`323`) and a `BIND`'s IRI
(`317`). `GROUP BY` an expression keeping its input's language groups by it too
(`314`), and `COUNT` over an expression keeps its variables' text (`315`).
Numeric, boolean and date `FILTER`s inside `EXISTS` compare typed values (`311`),
a nested `[NOT] EXISTS` is correlated to the body's row (`319`), and a join on
`MIN`/`MAX` compares terms (`307`). A relative IRI in a `UNION` branch resolves
against the query's `BASE` (`321`). A text filter is declared empty only from an
object-position count (`292`).

### Fixed — server

- **Static files resolve within their root**, and the image runs as a non-root
  user (uid 10001). A deployment that mounts writable paths into the container
  has to grant them to that user.
- **`PUT /objects` takes the entity lock** and deletes what it read under it
  (`issues/174`).
- **One ANALYZE lock connection per process**, not one leaked per request
  (`issues/327`).
- **VitalSigns' 60 s `gc.collect()` thread is stopped**, which removes a
  once-a-minute gen-2 pause (`issues/269`, `278`).
- **A stats recompute and a value-histogram rebuild reach every serving
  process**, and the rebuild is atomic (`issues/300`, `305`).
- **The partition migration carries every trigger across the swap**
  (`issues/303`), and a re-key or rename moves the quad statistics with their
  table (`issues/328`).
- **The fuzzy index load pages by entity**, so an entity's aliases never straddle
  a page (`issues/252`).
- **The sorted and filtered frame listing reaches its fast path** (`issues/322`).

### Added — server

- **Storage keys.** A space's tables are named by a short generated key
  (`vgs_<key>_…`) rather than the user-facing space id. Ids and keys are
  disjoint: creating or renaming a space to a key-shaped id is refused.
- **Index sync queue.** A statement trigger on `rdf_quad` queues every write's
  subjects in the write's own transaction, drained by bounded consumers that
  hold no connection across the embedding call (`issues/291`, `294`).
- **A generator-owned join cardinality model** with per-predicate fan-out
  statistics, and slot groups emitted as materialized CTEs where a graph link
  would fan out (`issues/293`, `330`). On a production underwriting space one
  latest-per-deal query went from 1,517 ms to 184 ms.
- **The qtree planner and the `vg_planner` PostgreSQL 18.4 extension**, with a
  sampling cardinality oracle and stored pattern verdicts. **Off by default**
  (`VG_PLANNER_EXTENSION`), and only available on a PostgreSQL built with the
  extension; the planner stack and an EKS + CloudNativePG profile are in the
  repository. The default path needs neither.
- **`declare_unique_identifiers.py` takes `TYPE:NAMESPACE` pairs** per database
  rather than a list in code (`issues/227`).

### Operations

All of these are per install, idempotent, and skip what is already done. Run
them as the tables' owner, not as a database master role. Most are a dry run
unless given `--apply`; check each script's `--help`.

- **`scripts/migrate_space_storage_key.py`, BEFORE the deploy:** space creation
  now writes `space.storage_key`, so the column has to exist first. It adds the
  column and re-keys every space still named by id. **Run with writers stopped**,
  then restart the service so every instance loads the keys. It refuses while
  any space id has a key's shape or starts with `vgs_`.
- **`scripts/migrate_index_sync_queue.py`:** the queue and its trigger. Order
  against the deploy does not matter.
- **`scripts/install_write_log.py`:** the write log and `pattern_verdict`.
- **`scripts/migrate_pred_stats_object_count.py`:** adds `object_count` to
  `rdf_pred_stats`. NULL means not yet counted, and the generator falls back.
- **`scripts/migrate_term_uri_limit.py`:** the URI length constraint. A space
  holding a longer URI is reported for a decision; new writes are still checked.
- **Check before deploying** that no space holds `vg-direct:` predicates
  (`issues/298`).
- **Packaging:** no dependency changes.

## 0.0.48 — 2026-10-19

40 commits since 0.0.47. Production builds v0.0.86–v0.0.90 already carry the
write-path and maintenance work (`268`–`277`); this is the first PyPI release
with it. New here: long values stop failing writes (`283`), KG document upload
from the Python client, a vectorize opt-out and segmentation on create
(`284`–`286`), and frame-write structure checks (`279`). **Run
`scripts/migrate_sort_value_key.py --apply` BEFORE deploying the server and
`--drop-old --apply` after it.** **The frame-write refusals (`279`) apply from
this release, with no log-only phase.**

### Changed — behaviour a caller will see (server)

- **KG documents are synced on write.** The document endpoint's auto-sync
  looked for a backend attribute that does not exist, so no document create,
  update or delete was ever vectorized, FTS-, geo- or fuzzy-indexed, and
  deletes left rows behind. A space with a `kgdocument` mapping now indexes new
  documents (`issues/285`).
- **Vectorization can be turned off**, per document type with the segmentation
  config's `auto_vectorize`, or per request with `vectorize=true|false` on
  `POST /kgdocuments`, the upload and `POST /kgdocuments/segment`. The decision
  is stored on the document as `hasKGIndexStatusURI` and carried to its
  segments (`issues/285`).
- **A typed document whose type has an enabled segmentation config is
  segmented on create and upload.** The worker uses the config's method, sizes
  and overlap (`issues/286`). A create followed by an explicit
  `segment_document` leaves one `cancelled` job.
- **`POST /kgdocuments/segment` requires space write access** (`issues/285`).
- **Frame writes are refused when they would leave an edge or slot pointing at
  nothing**: both frame routes in every mode, and whole-entity update. The
  answer is `invalid_request` (`issues/279`).
- **`OPTIONAL { { P FILTER F } }` scopes F to the inner group**, as SPARQL 1.1
  requires. A stored `xsd:boolean` keeps its lexical form. A zero-length path
  from a constant returns the constant. `GRAPH ?g` evaluates per graph where
  `?g` matters (`issues/280`).
- **Text sorts tie on the first 256 characters**: two values identical for that
  long are ordered by the tie-break (`issues/283`).

### Fixed — server

- **A value over ~2.7 KB failed the write that carried it**, in every space and
  for every slot type: the sort tables btree-indexed the whole text. They now
  index a bounded `value_key` (`issues/283`).
- **An upload with no `store_original` dropped the original** on FastAPI 0.147
  (`issues/281`).
- **Untyped documents were embedded as entities. Re-segmenting orphaned the old
  segments' vectors. One vector index whose provider could not be built aborted
  the whole sync** (`issues/285`).
- **Markdown segmentation dropped the short tail of an oversized section**
  (`issues/287`).
- **Auto-sync deleted type-description vectors** a reindex wrote (`issues/282`).
- **After a database failover each task stopped hearing the other** and served
  stale cached reads; the listener now reconnects and resyncs (`issues/276`).
- **Write path** (`issues/271`, `273`, `274`): set-based inserts, upserts write
  only changed subjects, derived-table syncs probe by the write rather than the
  space, and graph registration runs on the write's own connection.
- **Maintenance** (`issues/268`, `270`, `272`, `275`, `277`): drift and
  shortfall counts share one snapshot; timed-out probes back off;
  ANALYZE/VACUUM are gated by table size; an invalid index counts as missing;
  the analytics timeout applies.

### Added — server

- An opt-in heap census (`VG_HEAP_CENSUS_INTERVAL_S`, default off) that logs
  what the gen-2 collection scans (`issues/278`).
- An opt-in single-runner prewarm job (`issues/271`).

### Client

- **`kgdocuments.upload_kgdocument(space_id, graph_id, file, ...)`** uploads a
  path or bytes. The server converts it to Markdown and keeps the original in
  object storage. Options: `store_original`, `headline`, `source_url`,
  `document_type`, `vectorize` (`issues/284`).
- **`vectorize=`** on `create_kgdocuments` and `segment_document`
  (`issues/285`).
- **`setup_document_segments_mapping` creates a `kgdocument_segment` mapping**;
  it created one no segment matched (`issues/285`).
- **TypeScript client 0.1.6** (published after the 0.0.48 tag): `upload()`
  takes `documentType` and `vectorize`, `create()` takes `{ vectorize }`, and
  `segment()` accepts `vectorize` (`issues/284`, `issues/285`).

### Operations

- **Sort-table migration, two phases:** `scripts/migrate_sort_value_key.py
  --all --apply` BEFORE the deploy (adds the generated column, which rewrites
  three derived tables per space, and builds the new indexes beside the old),
  then `--all --drop-old --apply` once every instance runs this release. Long
  values keep failing until the second phase. Run as the tables' owner. Dry run
  by default (`issues/283`).
- **Index migration** from the write-path work:
  `scripts/migrate_drop_redundant_quad_indexes.py` drops `quad_pred`,
  `quad_ctx` and `quad_sp` (`issues/270`, `271`).
- **Packaging: `pyoxigraph==0.5.12` is pinned in the base dependencies**, so a
  client install with another pyoxigraph version conflicts.
  `fastapi[standard]==0.147.0` is pinned in `server` and `dev`. Upgrades of
  both arrive as Dependabot PRs (`issues/280`, `281`).

## 0.0.47 — 2026-10-11

17 commits since 0.0.46, 10 of them code, build or test changes. One maintenance runner instead of two,
count endpoints served from the derived table, the fuzzy index's placeholder and
location fixes with a faster rebuild, and a batch of correctness fixes. **Run the
registry migration BEFORE deploying the server, and the full fuzzy rebuild
straight after it.** Move `count_kgentities` callers to this client with the
deploy (below).

### Changed — behaviour a caller will see (server)

- **`/kgentities/count` and the batch count** are served from `entity_prop_sort`
  when filtered by type, status or dates (85k matches: ~1.0 s → 25-80 ms). A
  failed count is **HTTP 200 `status=query_failed`** (was HTTP 500, as the listing
  already answered). In a batch, a failed label carries `error` and the batch is
  `partial` (or `query_failed` if every label failed); it was `count: 0` and
  `found` (`issues/228`).
- **KGType create/delete whose existence lookup fails answers `store_failed`.**
  A delete used to answer "No KGTypes found" (success) and delete nothing
  (`issues/261`).
- **`find_similar` never returns a `company-<digits>` placeholder**, and a
  placeholder query returns `[]` (was ten confident wrong matches). An entity
  with a placeholder name and a real alias stays findable by the alias
  (`issues/249`).
- **Location no longer decides which names are candidates**; it breaks ties
  between equal scores. Scores, match levels and `min_score` are unchanged;
  `score_detail` gains `geo_agreement` (0-3) (`issues/248`).
- **Fuzzy candidates read every band in one statement.** The early stop that
  missed real matches on common-word names is gone: on a 1.04M-entity registry,
  0 of 600 typo targets missed (was 3), one statement per stage instead of up to
  seven round trips (`issues/254`).
- **A SPARQL UPDATE binding one new term on many rows** no longer fails on a
  duplicate key; terms it mints are inserted in `term_uuid` order, like every
  other writer (`issues/152`).

### Added — server

- Registry entity/alias requests accept optional `is_placeholder_name` (omit:
  the server decides from the known formats); responses carry it. CLI
  `create-entity`, `update-entity`, `add-alias` accept `--placeholder`.
- Failed logins log why (`invalid_credentials`, `bootstrap_retired`,
  `bootstrap_unavailable`, `user_not_found`); `auth.bootstrap.used` is DEBUG.

### Fixed — server

- **Maintenance ran on every instance.** One instance now holds the
  `db_maintenance` lock and runs each cycle; the others stand by. `metrics_rollup`
  and `space_analytics` are single-runner too (`issues/264`).
- The stats recompute no longer `TRUNCATE`s `rdf_stats` under planner reads
  (`issues/264`); the planner's pair-stats reads are all fenced at 100 ms
  (`issues/255`), and value-stats freshness runs only for a query's range
  predicates (boot warm-up 7.7 s → ms).
- The `frame_slot` sweep deleted valid value-slot rows; a residue gap below the
  backfill threshold now self-heals after 3 cycles (`issues/265`, `issues/263`).
- A backfill nudge forced a full unmarked cycle per write; nudges now coalesce to
  one forced cycle per 30 s window, scoped to the space written
  (`BACKFILL_NUDGE_MIN_INTERVAL_S`) (`issues/266`).
- A bulk import restores its indexes even when cancelled; maintenance warns about
  a space missing schema indexes (`issues/156`). A transaction-path connection
  leak is fixed (`issues/231`).

### Client

- **Python `count_kgentities` raises `VitalGraphClientError` on a failed count**
  instead of returning `0`. An older client against the new server reads a failed
  count as zero, because the server now answers HTTP 200 `query_failed`.
  `batch_count_kgentities` returns labels carrying `error`; it raises only if
  every label failed.
- **TypeScript client 0.1.5: `kgentities.batchCount`** sends the body the server
  expects; it was rejected with HTTP 422 against every server version.

### Operations

- **Migration first:** `apps/entity_registry/migrate.py --migrate-only` adds
  `is_placeholder_name` to `entity` and `entity_alias` (with a one-time backfill).
  Without it every entity create fails on the new code.
- **Full fuzzy rebuild after the deploy:** every band changes (`248`, `249`).
  `apps/fuzzy_index/migrate_fuzzy_redis_to_pg.py --rebuild` now drops the band
  tables' indexes for the load and recreates them (DDL saved first, restored even
  on failure; `--no-bulk` for the old path): 15 min for a 1.04M-entity registry
  where row-by-row maintenance ran for hours. Fuzzy matching is empty while it
  runs. `VACUUM (ANALYZE)` the band and hash tables afterwards.
- Packaging: the FastAPI floor is `>=0.143.0` in the `server` and `dev` extras;
  the dev extra installs the fuzzy index's imports. Base and `client`
  dependencies are unchanged.

## 0.0.46 — 2026-10-04

4 commits since 0.0.45 (same day), one of them code. Frame `create` and entity-
frame `update` now mean what they say, with no switch (`issues/256`). **Server
only — the client is unchanged from 0.0.45**; upgrading the package changes
nothing for a caller until the server is deployed.

### Changed — behaviour a caller will see (server)

- **Frame `create` refuses anything that already exists**, on both
  `/kgentities/kgframes` and `/kgframes`: if any object sent (frame, slot, slot
  edge) exists, it answers `already_exists` and writes nothing. It was accepted —
  and on the entity route MERGED into the frame, keeping its old slots beside the
  new. **A caller that re-saves a frame through `create` must send `upsert`.**
  `VITALGRAPH_FRAME_CREATE_REFUSES_EXISTING` (0.0.45, default off) is REMOVED.
- **Entity-frame `update` is all or nothing.** It SKIPPED a frame that was
  missing or another entity's and still answered `updated`: a batch of an
  existing frame and a new one wrote the first, dropped the second, and reported
  success. Now the whole request is decided before any of it is written: a
  missing frame → `not_found`; another entity's frame → `invalid_request`;
  slots or edges sent without their frame → `invalid_request` (an update
  replaces the frame graph and would drop the frame). Nothing written. Frames
  that commit before a later one fails answer `partial` (not a success), not
  `updated`.

A caller meaning create-or-replace sends `upsert`, which is unchanged: it
replaces an existing frame's graph and creates a missing one.

## 0.0.45 — 2026-10-04

5 commits since 0.0.44 (same day). Slot writes to an entity's frame move to
their own route, locked on the entity; the entity registry gains get-or-create
by an identifier declared unique (`issues/227`); an unbound `GRAPH ?g` stops
being planned for one row (`issues/258`); and `VitalGraphClient` wraps every
KG entity and frame method — which found eleven wrappers that were broken.

**Deploy the server first, and run the registry migration BEFORE it.** The new
code writes `entity_identifier.entity_type_id`; deployed before
`apps/entity_registry/migrate.py` adds the column, every identifier insert
fails. The new client methods call routes only the new server has.

### Changed — behaviour a caller will see (server)

- **`/kgframes/kgslots` refuses an entity's frame** (write and delete),
  `invalid_request`, pointing to the new `/kgentities/kgframes/kgslots`. A
  caller editing an entity frame's slots through `/kgframes/kgslots` breaks on
  deploy until it moves (`issues/256`).
- **Slot routes:** `update` of a missing slot is `not_found`; a slot of another
  frame refuses the request; deleting a slot already gone is `no_op` (was
  `not_found`), with the URI in `absent_uris`.

### Added — server

- **`POST /kgentities/kgframes/kgslots`, `DELETE /kgentities/kgframes/kgslots`**
  — slot writes and deletes on an entity's frame: one transaction under the
  entity lock, the frame must be the entity's, `if_unmodified_since` is the
  entity's stamp, and `hasKGGraphURI` is set on what is written.
- **`POST /api/registry/entities/resolve`** — get-or-create by an identifier
  DECLARED unique for an entity type: `created` or `found`, and concurrent
  callers converge on one entity. A pair not declared is refused. `create` and
  `add_identifier` answer `already_exists`, naming the holder, when a declared
  value is taken (`issues/227`). Nothing is declared in this release.
- **Frame `create` can refuse an existing frame** —
  `VITALGRAPH_FRAME_CREATE_REFUSES_EXISTING=1`, default OFF: callers that rely
  on `create` overwriting must move to `upsert` first.

### Added — client

- `kgentities.create_entity_frame_slots` / `delete_entity_frame_slots`;
  `kgframes.delete_frame_slots(if_unmodified_since=...)` and `absent_uris`;
  `entity_registry.resolve_or_create_entity`.
- **`VitalGraphClient` wraps every `kgentities` and `kgframes` method** — 28
  added (slot routes, entity-frame writes, child frames, frame graphs, queries,
  counts), and the existing wrappers take every parameter their endpoint does.
  `VitalGraphClientInterface` declares them all.

### Fixed — client (behaviour changes)

- **`list_kgentities(..., search=...)` sent the search term as the entity TYPE
  filter.** It is a search now.
- **`get_kgframes_with_slots`** put `page_size` in `frame_uri`, `offset` in
  `page_size` and `search` in `offset`.
- **The six KGType wrappers** passed `graph_id` after KGTypes became
  space-scoped: five raised `TypeError`, `list_kgtypes` sent the graph id as
  `page_size`. They accept `graph_id` and ignore it; `list_kgtypes` gains
  `type_uri`.
- **`upload_file_content`** sent the file URI as the graph and the graph as the
  data.
- **`search_triples`** called a method that does not exist; it uses
  `list_triples`.
- **`execute_graph_operation` is REMOVED** — it called a method that does not
  exist and never worked. Use `create_graph` / `drop_graph` / `clear_graph`.

A caller that worked around any of these gets different results after
upgrading.

### Fixed — server

- **An unbound `GRAPH ?g` was estimated at ONE row** and planned as nested
  loops — the two `statement_timeout` cancellations on production
  (`issues/258`). The default graph was excluded through a subquery the planner
  cannot estimate; it is now a literal uuid, and the unbound plan is the bound
  plan. Locally 2.0 s → 156 ms median on the reported shape; results unchanged.

### Data

- `apps/entity_registry/migrate.py` adds `entity_identifier.entity_type_id` —
  run BEFORE deploying.
- `apps/entity_registry/backfill_identifier_entity_type.py` fills it for
  existing rows (batched, re-runnable) — run after deploying.
- `apps/entity_registry/declare_unique_identifiers.py --report` (read-only)
  shows, per type and namespace, the duplicates that block a declaration;
  `--apply` builds the declared indexes.

## 0.0.44 — 2026-10-04

31 commits since 0.0.43 (2026-10-01). A frame write now means what it says:
`update` and `upsert` REPLACE the frame graph instead of merging into it, and
every delete and `replace` is one locked, guarded transaction scoped to what the
request names (`issues/256`, `issues/257`). Several of these are **behaviour
changes a caller will see** — read the first section before upgrading.

**Release the client after the server.** An older server ignores
`if_unmodified_since` on deletes, so a guarded delete against it runs
unguarded. Everything else in the client works against either.

### Changed — behaviour a caller will see (server)

- **Frame `update` and `upsert` replace the whole frame graph.** A slot or slot
  edge left out of the request is DELETED; it used to survive, still attached
  (a merge reported as success). Send each frame you update whole: the frame,
  every slot, every `Edge_hasKGSlot`. Other frames, and child frames, are not
  touched.
- **The server decides every `hasFrameGraphURI`**; whatever a client sends is
  discarded. A request with several frames and a slot whose owning frame cannot
  be determined (no `Edge_hasKGSlot` naming it) is refused, `invalid_request`,
  nothing written.
- **Deleting an entity WITHOUT `delete_entity_graph=true` is refused** while
  the entity has frames, slots or edges (`invalid_request`). It used to delete
  the entity alone and leave them pointing at nothing.
- **`replace` is scoped to the frames it names** and their descendants, on both
  routes. It used to delete every root frame of the entity, or every child of
  the parent. It is one transaction now, guarded, and a refused or failed
  replace changes nothing.
- **`/kgframes` refuses an entity's frames** — create, update, upsert, replace
  or delete over one, or `parent_uri` naming one or naming an entity. Entity
  frames go through `/kgentities/kgframes`.
- **Entity-frame upsert** refuses a frame that belongs to another entity, and
  writes nothing onto a missing entity; a frame it creates is now linked from
  the entity. It answers `upserted` (was `created`).
- **`/kgframes` update of a frame that does not exist** answers `not_found`
  (it created it). **An unknown `operation_mode`** answers `invalid_request`
  (it became a create). **`/kgentities?operation_mode=replace`** answers
  `invalid_request` (was a 500).
- **Deleting something already gone answers `no_op`** on every route, with
  `absent_uris` naming it (was `store_failed` or `not_found`).

### Added — client

- **`upsert_kgentities`** — entity upsert, which the client could not send.
- **`if_unmodified_since` on the deletes** — `delete_kgentity`,
  `delete_kgentities_batch`, `delete_entity_frames`, `delete_kgframe`,
  `delete_kgframes_batch` and the methods that delegate to them. Stale ->
  `is_conflict`, nothing deleted. One stamp per request.
- **`delete_kgentities_batch(delete_entity_graph=...)`**, and the
  `VitalGraphClient` delete wrappers pass `delete_entity_graph`, `recursive`
  and `if_unmodified_since`.
- **`DeleteResponse.absent_uris`.**
- **`query_frames(include_frame_graph=True)` returns each frame's graph** —
  `frame_graph` as JSON quads, hydrated into `frame_graph_objects`
  (`issues/210`). It was accepted and never implemented.

### Changed — client

- **A `create` is no longer replayed after a post-send failure** (a timeout).
  The retry marking follows the mode: update, upsert and replace are replayed;
  create is not, because a replayed create that had landed answers
  ALREADY_EXISTS. A caller autosaving through `create` should move to `upsert`.
- **Delete responses report the server's count, list and message**;
  `delete_kgentity` said "Deleted 1 items" for a no-op.

### Fixed — client

- **`VitalGraphClient.delete_kgentities_batch` deleted nothing.** It passed a
  comma-separated string to a method that iterated it, so the URIs went out a
  character at a time and the server answered `no_op` — a success. Takes a
  list or a string now.

### Fixed — server

- **New KGTypes are indexed again** (`issues/260`). Auto-sync had no `kgtype`
  scope, so nothing indexed a new or changed type after 2026-09-21; re-populate
  `kgtype_default` after deploying.
- **Entity-frame writes keep vector, geo, fuzzy and FTS rows in step** — they
  scheduled no auto-sync — and an entity graph delete clears its members' rows.
- **A failed or cancelled query logs its SPARQL, its SQL and its timings**
  (`issues/259`): one WARNING `failed_query` line, the `slow_query` shape.
- Every early error in `/kgframes` create ("space not found", "no KGFrame
  objects") was a 500.
- Refused writes answer in the body with their reason; three latent ways a
  guarded write could go unguarded are closed (`issues/253`).
- Entity registry: the postgresql backend, and band rows are all deleted
  (`issues/251`, `issues/252`).

### Data

- `scripts/repair_frame_groupings.py`: the one-time repair of frame form types
  and groupings (`issues/257`), run on production before this release; re-run
  it after deploying.
- `scripts/census_entity_orphans.py`: read-only count of entity graphs whose
  entity is gone.

## 0.0.43 — 2026-10-01

73 commits since 0.0.42 (2026-09-24). THE CLIENT CHANGES, and that is why this
release exists: a caller can now refuse to lose its own update. Everything here
is **opt-in** — a client that passes nothing behaves exactly as 0.0.42 did, and
an older client against a newer server likewise.

### Added — client

- **`if_unmodified_since` on the ten write methods that reach a guarded route.**
  Pass the `hasObjectModificationDateTime` you read and the write is REFUSED if
  the stored value has moved, instead of overwriting a newer save. This is the
  lost update: no amount of locking prevents it, because the race spans a
  caller's READ, its merge and its write, issued as three separate requests. An
  autosave sending tens of writes a minute for one record is the shape that
  loses them, and every request reports success while it happens.

  On `kgentities`: `create_entity_frames`, `update_entity_frames`. On
  `kgframes`: `create_kgframes`, `update_kgframes`,
  `create_kgframes_with_slots`, `update_kgframes_with_slots`,
  `create_frame_slots`, `update_frame_slots`, `create_child_frames`,
  `update_child_frames`.

  **What it compares depends on which route you use, because the two routes
  address different objects.** A frame inside an entity is versioned by its
  owning ENTITY — that is what those callers hold — and a top-level frame or a
  child of one is versioned by the FRAME, because it has no owning entity. Not
  a strong guard and a weak one: two different units of concurrency.

  `operation_mode=replace` deliberately does NOT accept it on either route. It
  deletes the existing frames before writing, so a refusal would land after the
  deletes and leave neither the old frames nor the new ones.

- **`VitalGraphResponse.is_conflict`**, and `status="conflict"` as a new
  `OperationStatus`. A refusal arrives as **HTTP 200** with that status, per this
  project's convention of putting domain outcomes in the body — so nothing about
  the status code reveals it and a caller reading only the code sees a success.
  `is_conflict` is what distinguishes it from `is_error`, and the two want
  OPPOSITE responses: a conflict means re-read, re-merge and send again, while a
  `store_failed` means retrying will not change the outcome. Treating a conflict
  as the latter turns a lost update into a dropped one.

  Do NOT replay a conflict with the same `if_unmodified_since`: the point is
  that the value is stale, so the replay is refused identically.

- **`modification_stamp`, for reading the value you have to send.** On
  `EntityGraphResponse` and `EntityGraph`, on `FrameGraphResponse` and
  `FrameGraph`, as `modification_stamp_for(uri)` on any flat
  `GraphObjectResponse`, and as `modification_stamps` (URI → stamp) on
  `MultiEntityGraphResponse`.

  **Use these rather than the object's attribute.** The obvious call —
  `str(entity.objectModificationDateTime)` — produces a value the server can
  never match: VitalSigns parses the literal into a `datetime`, so `str()`
  renders it space-separated (`2026-10-01 12:23:37.333100+00:00`) while the
  stored text keeps the ISO `T`. The comparison is on the stored string
  deliberately — a datetime comparison would forgive a formatting difference,
  and a formatting difference means something rewrote the value — so the space
  form is refused every time, and a caller using it would re-read, get the same
  unusable value and loop with nothing it could fix. The accessors return the
  wire form, which round-trips.

  The entity-versus-graph distinction matters: an entity graph holds the entity,
  its frames, its slots and their edges, and every one of them carries its own
  stamp. The accessors pick the subject the guard keys on, not the first stamp
  in the list.

  **Frames did not carry this property before 0.0.43.** A frame written by an
  older release has no stamp until it is next written; reading one returns
  `None`, and a caller then writes unconditionally, which is the previous
  behaviour. Nothing needs backfilling.

- **`idempotent=True` on the 12 replay-safe writes**, so the retry policy may
  replay them after a post-send failure — `httpx.ReadTimeout` being the case
  that mattered. A POST is not idempotent by method, so these were never
  retried, which is how timed-out frame writes became UNCERTAIN WRITES nobody
  could resolve. Claimable now because every server-minted edge URI is derived
  from its endpoints rather than `uuid4()`, and the subject-level write deletes
  what it is about to write.

  `create_kgentities` is deliberately NOT marked: a replay is safe for the DATA
  but answers `already_exists`, a reported failure for a write that succeeded.

### Changed — client

- **The server's `status` survives a failure response.** Six short-circuits
  built their response without it — the "nothing was updated" path and five
  `success is False` paths — so a refused write arrived as `status=None` and
  `is_conflict` False, which is exactly the response that needed to say
  otherwise. The count is identical for a refusal and a failure; only the status
  separates them.

- **`create_entity_frames` and `update_entity_frames` return the SERVER's
  message** rather than composing `"Created 0 frames"` over it. That message is
  the only place a refusal's reason survives, since `raise_for_error` falls back
  to it.

### Fixed — client

- **`updated_uris: null` no longer raises `'NoneType' object is not
  subscriptable`.** Four methods read
  `response_data.get('updated_uris', [None])[0]`, and `get(k, default)` does not
  apply the default when the key is PRESENT AND NULL — which the server sends
  when it has none. The result was reported as a client-side error with the
  server's actual answer discarded. **Latent before this release** for any
  response whose `updated_uri` is falsy; a refused conditional write is simply
  the first response shaped that way. If you have been seeing that error, you
  will now get the real response.

### Added — server

- **The write-side half of all of the above**: `if_unmodified_since` on
  `POST /api/graphs/kgentities/kgframes`, `POST /api/graphs/kgframes` and
  `POST /api/graphs/kgframes/kgslots`, compared inside the write transaction and
  under the entity or frame lock — anywhere else is a race of its own. Sending
  one precondition for a write covering several frames is `INVALID_REQUEST`, not
  `CONFLICT`: a precondition names one version of one thing, and narrowing it
  silently to one frame would report success while leaving the rest unguarded.

- **A write is now bounded as a whole** (`VITALGRAPH_WRITE_DEADLINE_S`, default
  25 s). `statement_timeout` bounds each statement, `lock_timeout` each lock
  wait, and `idle_in_transaction_session_timeout` bounds idleness by destroying
  the connection — nothing bounded the write itself, so a write that parked
  between statements ended as a loss the caller could not see.

### Fixed — server

- **A write no longer waits for an `ANALYZE`.** `add_rdf_quads_batch_bulk`
  awaited `maybe_analyze` inside the CALLER's transaction; against a 60 s
  `idle_in_transaction_session_timeout` and ANALYZEs running 60–98 s, the
  connection was terminated and the write lost. Scheduled on the internal pool
  instead, at all three sites.

- **A refused subject write is no longer reported as written.** Five sites
  discarded `update_subjects_graph`'s False return and answered with the URIs
  they INTENDED to write.

- **`frame_slot`'s pre-delete filter is indexable again** — a subquery arm
  compiled to a hashed SubPlan and forced a sequential scan. 384x locally
  (37–348 ms and 11,260 buffers → 0.045 ms and 215 buffers).

## 0.0.42 — 2026-09-24

21 commits since 0.0.41 (2026-09-22). THE CLIENT CHANGES in this release, which
0.0.41 did not: a paginated response can now say it is SHORT of what was asked
for, and the entity create call can be told to keep the timestamps it was given.
Both are additive — an older client against a newer server, or the reverse,
behaves exactly as before.

### Added — client

- **`incomplete` and `missing_uris` on paginated responses**, forwarded by the
  Python client and typed in the TypeScript one. `missing_uris` names what was
  requested and did not come back; `incomplete` says whether the shortfall was a
  FAILURE and therefore retryable — three-valued, where `None` means the route
  cannot say and is NOT the same as `False`, exactly as `has_more` already
  works. A caller reading `None` as "complete" reintroduces the defect these
  exist to expose.

  Both had to be added in two places to reach anyone:
  `extract_pagination_from_json_quads` WHITELISTS what it forwards, and the
  response models are pydantic with the default `extra='ignore'`, so a field the
  server grows is discarded twice over until each is told about it.

- **`preserve_object_properties` on `create_kgentities`** (and on
  `POST /api/graphs/kgentities`). Default `False`, which is what every existing
  caller wants — a client minting a NEW entity should not be choosing its
  creation date. Set it when COPYING entities between spaces: without it the
  server stamps `objectCreationTime = now` on every entity, so an archive copy
  dates the whole archive to the day it ran, and if the originals are then
  deleted the real dates exist nowhere. A property the request omits is stamped
  as before, so enabling it never leaves a timestamp unset. Omitted from the
  query string entirely when false, so requests to a server that predates it are
  byte-identical.

### Changed

- **A KGQuery that times out returns HTTP 200 with `status: query_failed`**
  instead of HTTP 500, matching the entity and type endpoints. A caller that
  relied on the client raising `VitalGraphClientError` for a timeout now
  receives a response with `success: False` and must check it. A server-level
  fault — an unreachable query engine, a lost connection — is still HTTP 500.

### Added

- **`type_agreement`**, a global admin table holding whether `rdf:type` can be
  answered from the derived frame/edge type columns, decided by the maintenance
  job instead of per query. The question costs about two minutes on a large
  space and the query path could only spare 250 ms, so it was never answered
  and the optimisation it guards — measured at 6.8x of one reference query's
  cost for edges, 1.5x for frames — never fired. A stored verdict is used only
  while a cheap catalog token says its source table has not changed, so a
  verdict that stops describing the data declines rather than misleads. Created
  by the existing admin-table migration (`scripts/migrate_slot_sort_blocks.py`),
  which also grants it to the application role; a database without it keeps the
  previous behaviour exactly.

  **The refresh gates itself**, which it has to: the verdict carries a change
  token taken before its own scan, so on a space written to during that scan it
  is stale before it can be stored. Ungated on a production database that cost
  462 seconds of scanning per hour, of which roughly 420 s bought nothing — the
  row was born unusable, every reader declined it, and the gate rescheduled the
  same scan. A space that proves this is now recorded with a NULL verdict and
  left alone for an hour; one whose verdict still matches its token is skipped
  for a catalog read. The backoff expires, so a space that goes quiet recovers
  without intervention. Making it work on a continuously written space needs
  the invariant maintained at write time rather than inferred by a scan that
  cannot outrun the writes.

### Fixed

- **A saturated connection pool made an entity-graph read return FEWER entities
  with HTTP 200 and no error** (`issues/229`). Four layers each turned a failure
  into an absence: `execute_sparql_query` reports failure in its return value,
  the batched retriever read `bindings` and ignored `success` — the same defect
  `issues/215` fixed in the other reader — so a killed query became an empty
  page; `{}` rather than `None` meant the per-entity fallback never ran; and two
  bare `if objs:` loops dropped the rest without a word. Measured: a 500-entity
  bulk copy reported complete success and 387 arrived, with 113 `pool acquire
  timed out` failures matching the 113 missing exactly. The retriever now
  raises, the skips are recorded, and the response says so. Whether a
  30-connection pool is simply too small for this route is not settled.

- **FTS rows now go with a bulk entity-graph delete** (`issues/217`, bulk path).
  They are keyed on the SUBJECT — an entity's frames and slots — while the
  delete endpoint hands auto-sync the ENTITY uris, which carry no FTS row, so
  every slot row outlived its data and still matched searches. Deleting 1,387
  entities left a space at 0 quads and 5,409 orphaned rows, repairable only by
  dropping the index. Cleanup now runs in the same transaction as the quad
  delete, across every index in the space. The vector, geo and fuzzy
  equivalents remain open.

- **A `type_agreement` probe no longer aborts its caller's transaction.** The
  probe treats a missing table as "not migrated", which is supported — but a
  failed statement aborts the transaction block server-side and catching the
  exception does not undo that. Harmless while every query ran on its own
  autocommit connection; once `execute_sparql_query` accepted a CALLER'S
  connection the swallowed error poisoned everything after it, including the
  caller's own read, which came back empty and read as an answer. Now inside a
  savepoint.

- **A batched entity-graph read stops fetching a predicate it discards.**
  `URIProp` restates the subject URI and the deserialiser drops it unread, so
  every one of those rows was read from disk, term-resolved and transferred for
  nothing. Measured on a 49.7M-quad space, one 25-entity page with graphs:
  14,407 rows and 83,516 buffers becomes 12,356 and 75,308. Responses are
  unchanged — the quads are regenerated from the objects. `rdf:type` is
  deliberately left alone: it is redundant with `vitaltype`, but an object
  carrying only `rdf:type` would lose its type and be dropped from the response.
- **An entity listing that asks for entity graphs no longer gives up its fast
  path.** `include_entity_graph=true` took the page of URIs from SPARQL instead
  of `entity_prop_sort`, even though that path needs exactly the ordered page of
  URIs the fast path returns and hydrates the graphs itself. Measured on a
  25-entity page of one type sorted by creation time: the query looped once per
  entity of that type in the space — 84,941 times — resolving two term rows
  each, to return 25 rows. 27,935 ms and 1,430,060 buffers, against 71 ms for
  the same page through the fast path. Declining still falls back to the old
  query, so searched listings are unaffected.
- **A filtered entity count reads one property lane, not all of them.** The
  count matched every property row of every qualifying entity — five or six
  lanes each — and de-duplicated afterwards, while the page it accompanies read
  only the lane it sorts on. Pinning it to the lane the filter already
  restricts to is equivalent, because that subquery guarantees the row and the
  table's primary key makes it unique: measured, 81,135 rows and 83,800 buffers
  against 16,227 and 16,441, same answer both ways.
- **SQL generation stops re-buying a type-agreement verdict it cannot reach.**
  Whether `rdf:type` agrees with the derived type column is checked under a
  250 ms budget and cached against the table's row count. On a large space the
  check needs *two minutes*, so it always timed out — and because the row count
  of a space taking writes changes constantly, the same failure was recomputed
  for almost every query, behind a `count(*)` over millions of rows that cost
  ~236 ms by itself — 11.4 hours of cumulative database time across all spaces,
  and 111 seconds of generation time in a 43-minute window. (It was cheap on a
  typical query — 1.8 ms median — and occasionally very expensive, up to
  1.9 s.) An unreachable verdict is now remembered for 15 minutes, skipping
  both the check and the count. Unknown means "do not absorb", so this can only
  cost an optimisation, never change a result.
- **One KGQuery measures its full-text leaf once, not twice.** The page and the
  count generate SQL separately and each ran the same bounded count (201 ms
  mean, 3,676 ms max). They generate *concurrently*, so a completed-result cache
  never hit; an in-flight measurement is now awaited rather than duplicated, and
  a completed one is reused for 5 seconds. This halves the database work for
  such a query but does **not** shorten it — the two overlap, so the request
  waits for the slower rather than for the sum. The *inlined id set* is
  deliberately not cached — it is the answer rather than an estimate, and
  reusing a stale one would drop rows indexed in between.
- **A filtered or sorted FTS frame query is served from the derived tables at
  any match-set size.** It used to fall back to the general pipeline whenever
  the match set was small enough for that pipeline to inline, on a measurement
  taken against an unpopulated test space. On a real space the fallback is
  slower at every size measured: for a 72-match term — the size a type-ahead
  search produces — 285 ms against 44 ms, and for a 4,600-match term 18.0 s
  against 0.3 s. Plain (unfiltered, unsorted) searches are unchanged.
- **An unsorted FTS frame page is one row per frame, not per matching slot.**
  It was built without `DISTINCT` and de-duplicated afterwards, so a frame
  matching in two slots would have spent two of the page's rows and returned a
  short page with every later offset shifted. No such frame exists in any
  corpus checked, so no caller saw a wrong page; this closes the hole rather
  than repairing damage. The sorted, entity and fast paths were already
  `DISTINCT`.
- **An FTS criterion the space cannot answer is reported, not answered.** A
  nonexistent index returned HTTP 500 with the raw SQL error; a target slot type
  with no enabled search mapping returned a confident empty page,
  indistinguishable from no matches. Both now return HTTP 200 with
  `status: invalid_request` and a message naming the missing index or the
  uncovered slot types.

## 0.0.41 — 2026-09-22

243 commits since 0.0.40 (2026-09-08). Full-text search becomes an ordinary
KGQuery criterion; `frame_slot` replaces `frame_entity`; and a run of
correctness fixes in the derived-table fast paths, several of which returned
wrong answers rather than slow ones.

### Breaking

- **Entity and `frame_query` KGQueries now honour `include_total_count`, which
  defaults to `NO`.** In 0.0.40 those two paths ran the count unconditionally
  and ignored the field; only the connection-style frame path honoured it. Once
  a server is upgraded, a caller that reads `total_count` without setting
  `include_total_count` receives **0**. Pass `TotalCountMode.YES` (bounded at
  the server cap, with `total_count_capped` set when truncated) or
  `TotalCountMode.EXACT` (full count, full cost).
- **A failed read is reported as a failure.** It returns `success: False` with
  the new status `query_failed`, where it used to return a successful empty
  result indistinguishable from a genuinely empty space. `query_failed` is a
  new `OperationStatus` value, so a 0.0.40 client that receives it fails to
  deserialize the response: **upgrade clients before servers.**
- **`{space}_frame_entity` is dropped and replaced by `{space}_frame_slot`**
  (server). One row per slot with its role as data, rather than two role URIs
  baked into column names. Requires migration before the server upgrade; see
  Upgrading.

### Added

- **Full-text search as KGQuery criteria.** `KGQueryCriteria.fts_criteria =
  FTSCriteria(text, index_name, targets=[FTSTarget(slot_type, frame_type,
  kind)], include_match_text)` composes with entity type, owner-entity property
  filters and ordinary sort criteria, through the existing
  `POST /api/graphs/kgqueries`. Boolean only — no score, threshold or relevance
  order. Several targets form one page. Results carry `FTSMatch` on
  `FrameQueryResult.fts_matches`, or `entity_fts_matches` for entity queries.
  Query text is parsed with `websearch_to_tsquery`: quoted phrases, `or`, and
  `-exclusion`. The client refuses a response whose server did not acknowledge
  the criterion (`fts_applied`), so an older server cannot return an unfiltered
  page.
- **KGQuery projections:** `slot_projection` (served from `entity_slot_sort`)
  and `property_projection` (direct entity properties).
- Export writes literal datatypes (`^^<datatype>`) in every format; import reads
  gzip-compressed files and N-Quads.
- Maintenance detects edges whose endpoint no longer exists and objects nothing
  points at.
- Per-index `rank_normalization` for scored `vg:textSearch` (server, migration
  below).

### Fixed

- **Export dropped every literal datatype** — dates and numbers round-tripped
  as strings, silently disabling date and numeric filters and sorts on any
  space restored from an export. Spaces restored from an older export must be
  re-exported and re-imported, then have their derived tables rebuilt with
  `resync_all_auxiliary_tables`.
- **A negated frame criterion was served as its complement** by the slot-filter
  fast path, returning exactly the entities the caller asked to exclude.
- **An entity matching a criterion through two frames was counted and returned
  twice**, inflating `total_count` and shifting pagination.
- Dated and float-valued slot criteria could never bind against a typed column,
  and date bounds on `entity_prop_sort` were never served; both fell back to
  the slow path. Offset-bearing date bounds now compare in UTC.
- `update_entity_frames` silently discarded a non-frame object in its payload
  (for example a `KGEntity`) and still reported `updated`; the discard is now
  named in the response. Frame updates deliberately do not write the entity
  node.
- Full-text search: selective searches with date filters or sorts no longer
  walk every owner entity (seconds to milliseconds); FTS auto-sync respects the
  index mapping instead of indexing every literal; the `search text` CLI reads
  the FTS table and no longer raises on punctuation.
- Bulk import rebuilds `entity_slot_sort` in bounded batches instead of one
  unbounded statement that could exhaust server memory.
- SPARQL: `MINUS` correlation, path alternation as a multiset union, stacked
  `OPTIONAL` planning, and an untranslatable operator now refused rather than
  answering nothing.
- A fast-served entity page dropped `include_entity_graph`;
  `include_frame_graph` on KGQueries now says that it is not implemented.

### Deprecated

- `AdminResyncResponse.frame_entity_rows` — use `frame_slot_rows`. The old field
  stays populated with the same value.

### Removed

- Nothing a 0.0.40 client could call. The standalone `search_messages` method
  and its response models existed only between releases and never shipped; use
  `fts_criteria`.

### Upgrading

In this order:

1. **Migrations**, against each deployment's database:
   `scripts/migrate_frame_slot_table.py` then
   `scripts/migrate_drop_frame_entity.py` (and
   `scripts/migrate_drop_retired_tables.py` for any remaining retired tables);
   `scripts/migrate_shorten_index_names.py`;
   `python -m vitalgraph.db.migrations.migrate_fts_rank_normalization`.
2. **Clients to 0.0.41**, because of the new `query_failed` status.
3. **Servers.** Then audit callers that read `total_count` and set
   `include_total_count` where they need it.

Before enabling FTS on a space, create and populate its index with a mapping
for every slot type a query will target. An FTS target whose slot type the
mapping does not cover currently returns an empty page rather than an error.

## 0.0.40 — 2026-09-08

608 commits since 0.0.39 (2026-08-12). The theme is derived tables: sorting
and filtering entities and frames from purpose-built indexes instead of
walking quads, and the correctness work that had to come with them.

### Breaking

- **`vitalgraph.agent_registry.agent_models` is now `vitalgraph.model.agent_model`.**
  No re-export shim at the old path. Every model the Python client imports now
  lives in the model package; these 32 request/response contracts were the last
  set reached for outside it. Update imports to
  `from vitalgraph.model.agent_model import ...`.

### Added

- `entity_prop_sort` and `frame_prop_sort` — sorted, filterable indexes of
  direct entity and frame properties, with a block-list read gate and recorded
  coverage. Sorted and filtered listings are served from them, including
  top-level (Assertion) frames, without narrowing the set first.
- Entity listings can filter by property and sort without a prior search.
- Single-valued predicate enforcement: a migration, the survey that motivated
  it, and repair for duplicated slot values and server-stamped timestamps.
- WHERE-bound SPARQL updates serialise against concurrent entity and frame
  writes via an `UpdateLockPlan`.
- The write and query paths accept a caller's connection throughout.
- `FROM` and `FROM NAMED` are honoured rather than parsed and discarded;
  relative IRIs resolve against a request base; the default graph is no longer
  also a named graph.
- Equality slot-value entity queries are served from `entity_slot_sort`.
- A concurrent load test with graph-scoped cleanup.

### Fixed

- The `issues/174` grouping-lock degradation could not degrade: a server-side
  `lock_timeout` aborts the transaction, so "proceeding UNSERIALISED" logged
  reassurance and then failed on `InFailedSQLTransactionError`. Now wrapped in
  a savepoint. See `issues/177`.
- **A write no longer depends on the prop-sort tables existing.** Writes to a
  space that predates them failed outright with a 500. These tables are created
  by an explicit migration, so "not migrated yet" is a normal state — and the
  state every space is in between a deploy and its migration. Writes now
  degrade as reads already did.
- Property sorts use their indexes in both directions; a descending sort no
  longer falls back to a full sort.
- Silent declines in the prop-sort count path now log, so a count that declines
  while the page serves is visible rather than inferred.
- Graph enumeration uses a loose index scan instead of a full quad scan.
- Derived tables are read rather than re-derived from quads on every request.

### Changed

- Benchmark baselines re-promoted from ANALYZEd, representative runs, split by
  whether a benchmark builds data or reads resident data, with one baseline per
  tier.

### Client

- **TypeScript**: the four child-frame methods called
  `/api/graphs/kgframes/kgframes`, a route the server does not expose — every
  call was a 404. They now use the `parent_frame_uri` form of
  `/kgentities/kgframes`. Adds `id_list`, `delete_entity_graph` and `recursive`,
  without which a caller could not delete an entity's graph or a frame subtree.
- **Python**: no changes needed; it was already in sync with the server routes.

## 0.0.39 and earlier

Not tracked in this file. See `git log` and `issues/`.
