# 347 — The test and planner images run PostgreSQL 18.7, not the pinned 18.4

## Status: FIXED 2026-11-16 in `f842e74e` (both Dockerfiles). Both images report 18.4 (Debian 18.4-1.pgdg13+1) and fail to build on any other minor. Baseline re-record on 18.4 in progress (`query`, `query_lead100k`). NOT a production change: production is 18.4 already.

## Found

During the PG 19 evaluation (`planning_pg19`, E2/E7), the 18 arm built from the vg test
stack's image reported `server_version` **18.7**. So does the running vg test stack:

    $ docker exec vitalgraph-test-pg postgres --version
    postgres (PostgreSQL) 18.7 (Debian 18.7-1.pgdg13+2)

`docker/test-pg/Dockerfile` says `FROM postgres:18.4` and explains why the minor must be
pinned ("THE MINOR IS PINNED, NOT JUST THE MAJOR … a performance baseline is a claim about a
specific engine"). Production (RDS) runs 18.4.

The committed baselines already disagree with each other:

    tests/performance/baselines/query.json   "server_version": "18.7 (Debian 18.7-1.pgdg13+2)"
    tests/performance/baselines/load.json    "server_version": "18.4 (Debian 18.4-1.pgdg13+1)"

## Cause

The image installs PostGIS and pgvector from PGDG without versions:

    apt-get install -y --no-install-recommends postgresql-18-postgis-3 postgresql-18-pgvector

The current pgvector build declares `Depends: postgresql-18 (>> 18.7)` (`0.8.7-1.pgdg13+2`,
rebuilt for 18.7), so apt upgrades the server inside the image: `postgresql-18`,
`postgresql-client-18`, `postgresql-18-jit` and `libpq5` all go 18.4 → 18.7, and PostGIS
comes in at 3.7.0. Verified with `apt-get install -s` on `postgres:18.4`. The `FROM` pin
holds only until the first extension rebuild after a minor release.

**`docker/planner-pg/Dockerfile` has the same flaw twice.** The runtime stage upgrades the
server the same way, and the build stage installs `postgresql-server-dev-18` unpinned. But
`vg_planner`'s `src/pg18_joinsearch.c` is a verbatim copy of `REL_18_4`'s join search, and
`planning_planner` D1 rests on the plugin stack running *the same planner as production*.
An 18.4-copied join search inside an 18.7 server is exactly the drift D1 rules out.
(`deploy/eks-cnpg/images/vg-planner/Dockerfile` is correct: it pins the dev package to the
server's own version and asserts `pg_config --version`.)

## Fix (applied in `f842e74e`, approved by Marc)

Hold the server packages at the base image's version and pin the extension builds that do
not demand a newer server:

    apt-mark hold postgresql-18 postgresql-client-18 libpq5 postgresql-18-jit
    apt-get install -y --no-install-recommends \
        postgresql-18-pgvector=0.8.7-1.pgdg13+1 \
        postgresql-18-postgis-3=3.6.4+dfsg-2.pgdg13+1 \
        postgresql-18-postgis-3-scripts=3.6.4+dfsg-2.pgdg13+1

`apt-get install -s` on `postgres:18.4` installs only those three and leaves the server at
18.4. PostGIS 3.6.4 is the version the CloudNativePG profile pins. The planner image's build
stage needs `postgresql-server-dev-18=<the server's package version>`, as the CNPG
Dockerfile does. Add the same `pg_config --version` assertion to both images, so a future
drift fails the build instead of passing silently.

**Consequence**: perf baselines recorded on the 18.7 image (`query.json`, re-promoted
2026-11-16) are refused against an 18.4 run (`perf_compare` checks `server_version`), so
they must be re-recorded on the fixed image. Whether to go to 18.4 (production's version)
or deliberately re-pin to 18.7 is the decision. 18.4 keeps parity with RDS. The pinned
package versions above will disappear from the repository eventually; a long-term fix may
need a local mirror or a minor bump made deliberately, as the Dockerfile's comment intends.

**Applied as above, plus one thing the dry run did not reach.** The planner image's build stage
also needs `libpq-dev` pinned to the server's version: with the server held,
`postgresql-server-dev-18=18.4-1.pgdg13+1` depends on `libpq-dev`, whose newest build wants
`libpq5` 18.7, so apt refused ("held broken packages"). Both images now install pgvector
0.8.7-1.pgdg13+1 and PostGIS 3.6.4, `vg_planner`'s regression suite passes 3/3 in the
build, and both assert `pg_config --version` = 18.4.

Existing volumes (`vgtest_core`, `vgdata_corpus1`, `vgdata_uw_prodshape2`) hold PostGIS
3.6.4 and vector 0.8.6/0.8.7 in their catalogs, so they load on the pinned libraries.

## Not done

- The `query` and `query_lead100k` baselines are being re-recorded on 18.4 at HEAD (in
  progress, by another session).
- The pinned package builds will leave the PGDG repository eventually; when they do, the
  build fails loudly (by design), and the minor has to be moved deliberately.

## 2026-12-01: PGDG dropped PostGIS 3.6.4; pinned to the first 3.7.0 build

**Found.** A fresh build of either image failed at the pinned install on 2026-11-30:
`Version '3.6.4+dfsg-2.pgdg13+1' for 'postgresql-18-postgis-3' was not found`. Only 3.7.0
builds remain in PGDG. Images already built still worked; any fresh build, such as a
scratch EC2 stack, could not be built at all.

**This failure mode is worse than the one above.** The later 3.7.0 builds
(`+dfsg-1.pgdg13+2`, `+dfsg-2.pgdg13+1`) install cleanly on the held 18.4 and the image
builds. Then the library fails to load: `undefined symbol: heap_datum_check`, because
they were compiled against 18.7. So `CREATE EXTENSION postgis` and every `ST_` call fail,
while the stack starts healthy.

**Fix.** Both Dockerfiles pin `3.7.0+dfsg-1.pgdg13+1`, the only 3.7.0 build that loads
on 18.4.
- **Checked in a clean `postgres:18.4` container:** each build installed, then
  `CREATE EXTENSION` and one `ST_Distance` were run.
- **Checked on the rebuilt test image (scratch EC2), on the restored `vgtest_core`
  database (catalog 3.6.4, now running the 3.7.0 library) and on a fresh database (3.7.0):**
  every PostGIS call the code makes returned the right answer. That is `ST_DWithin` and
  `ST_Distance` on geography (SF-LA 559.5 km), `ST_Within` with `ST_MakeEnvelope`,
  `ST_GeomFromText` and `ST_GeomFromGeoJSON`.
- **The geo API tests pass, 40 of 40, none skipped** (`test_geo_search_api.py`,
  `test_geo_search_integration.py`, `test_registry_search_api.py`). They ran against the
  rebuilt test stack on a scratch EC2 instance started with `OPENAI_API_KEY`, with the
  API and database ports tunnelled. A first run without the key failed on vectorisation
  only.

**The CloudNativePG profile now matches: PostGIS 3.7.0.**
- **The change:** `deploy/eks-cnpg` (base `cluster.yaml`, `local/up.sh`, the EKS overlay)
  moves from `postgis-extension:3.6.4-202610221437-18-trixie` to
  `3.7.0-202611061246-18-trixie`.
- **Why that build:** the newest 3.7.0 build that loads on 18.4. Every build from
  2026-11-16 on has the same `heap_datum_check` reference.
- **Checked by loading it the way CNPG mounts image volumes:** into
  `postgresql:18.4-minimal-trixie`, through `extension_control_path`,
  `dynamic_library_path` and `LD_LIBRARY_PATH=system`. Every `ST_` call above, plus
  pgvector, gave correct results. The newest build failed the same check (the control).
- **The profile's plugin image could not be built either, for the same reason as
  PostGIS.** PGDG's main repository keeps only the newest minor, so
  `postgresql-server-dev-18=18.4-1.pgdg13+1` had gone.
  - The fix: both plugin builds (`deploy/eks-cnpg/images/vg-planner/Dockerfile`, and
    `docker/planner-pg/Dockerfile`, which also needs `libpq-dev`) add PGDG's archive
    repository (`apt-archive.postgresql.org`, `trixie-pgdg-archive`), which keeps every
    version.
  - The official `postgres` image needs `ca-certificates` first: the archive is https
    only.
  - Both images now build against 18.4 and pass the plugin's regression suite, 3 of 3.
  - The archive also still has PostGIS 3.6.4. Staying on 3.6.4 that way was considered,
    and 3.7.0 kept (2026-12-01).
- **`deploy/eks-cnpg/local/verify.sh`: ALL PASS** on a kind cluster on the scratch
  instance:
  - extensions from their image volumes (`postgis 3.7.0`, `vector 0.8.7`, `vg_planner 0.2`);
  - parameters, a synchronous standby in two zones, plugin advice applied;
  - failover: the new primary writable after 3 s, and the committed row survived;
  - the pooler, TLS-only, and a switchover with no 25006 errors (6 of 105 attempts
    failed, ~3 s).

  That run switched the instance's Docker to the classic image store; see below for the
  fix that made the switch unnecessary.

**Follow-ups, same day (fixed and verified):**
- **Every pin now survives PGDG moving on, not just the headers.**
  - The test and planner images' extension installs (pgvector `0.8.7-1.pgdg13+1`, PostGIS
    `3.7.0+dfsg-1.pgdg13+1`) add PGDG's archive repository too.
  - In the profile, pgvector moves from the floating `0.8.7-18-trixie`, which CNPG
    rebuilds, to the dated `0.8.7-202611301201-18-trixie` (the same digest the floating
    tag had, and the one verified).
- **`up.sh` works on Docker's containerd image store** (the default from Docker 29 on Linux).
  - `kind load docker-image` imports with `ctr import --all-platforms`. On that store a
    pulled image is a multi-platform index whose other platforms were never fetched, so
    it failed with "content digest ... not found".
  - `up.sh` now detects the store, saves each image for the nodes' platform only, and
    loads it with `kind load image-archive`. The classic store keeps the direct path.
- **The EKS overlay pins the upstream digests:** operand `sha256:2cf8d1c2…`, pgvector
  `sha256:839782c9…`, PostGIS `sha256:45000efe…` (ghcr.io index digests).
  - Mirroring the whole index (`crane copy`, `skopeo copy --all`) keeps those digests.
    That is the tools' documented behaviour; it was not tested here.
  - What stays per install: the account ids, and the digest of the vg_planner image,
    which each install builds.
- **Verified on a fresh scratch instance with Docker 29's default containerd store:**
  - the test image builds through the archive, and PostGIS 3.7.0 works;
  - `up.sh` loads every image, and `verify.sh` is ALL PASS (failover and switchover
    included);
  - the planner image builds, and the regression suite passes, 3 of 3;
  - both overlays render (`kubectl kustomize`), and `render_all.sh --check` matches.

**Still open:** nothing makes the image fail when an extension's library cannot load. A
build-time check would need a running server. The cheapest guard is to run `CREATE
EXTENSION` for every pinned extension in the image's init, and to make that fail loudly.
