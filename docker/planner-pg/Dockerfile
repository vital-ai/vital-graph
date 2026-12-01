# PostgreSQL 18.4 + PostGIS + pgvector + the vg_planner extension.
# Used by docker-compose.planner.yml: a SEPARATE stack (project vg-planner) for
# developing and measuring the planner extension. Nothing here changes the vg
# test stack (docker/test-pg), whose image this mirrors apart from the plugin.
#
# PINNED TO THE SAME ENGINE AS docker/test-pg AND PRODUCTION (18.4). A plan
# difference between the two stacks must be the plugin's doing, never a version
# difference, so re-pin the two together or not at all.
#
# Build context is the REPO ROOT (the image needs pg_extensions/);
# docker/planner-pg/Dockerfile.dockerignore keeps the context to what it uses.

FROM postgres:18.4 AS compiled
ARG PG_MINOR=18.4
# The headers must be the SERVER'S OWN version: vg_planner's pg18_joinsearch.c is
# REL_18_4's join search, and an unpinned server-dev package also pulled the
# server forward to 18.7 (issues/347). Same pattern as
# deploy/eks-cnpg/images/vg-planner/Dockerfile.
# PGDG's main repository keeps only the newest minor, so the 18.4 headers come
# from its archive repository (https only; this image ships no CA certificates,
# hence ca-certificates first).
RUN set -eux; \
    apt-mark hold postgresql-18 postgresql-client-18 libpq5 postgresql-18-jit; \
    v="$(dpkg-query -W -f='${Version}' postgresql-18)"; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates; \
    echo "deb [ signed-by=/usr/local/share/keyrings/postgres.gpg.asc ] https://apt-archive.postgresql.org/pub/repos/apt trixie-pgdg-archive main" \
        > /etc/apt/sources.list.d/pgdg-archive.list; \
    apt-get update; \
    apt-get install -y --no-install-recommends build-essential "postgresql-server-dev-18=$v" "libpq-dev=$v"; \
    rm -rf /var/lib/apt/lists/*; \
    have="$(pg_config --version | awk '{print $2}')"; \
    [ "$have" = "${PG_MINOR}" ] || { echo "building against PostgreSQL $have, pinned ${PG_MINOR}"; exit 1; }
COPY pg_extensions/vg_planner /src/vg_planner
WORKDIR /src/vg_planner
RUN make USE_PGXS=1 \
    && make USE_PGXS=1 install \
    && make USE_PGXS=1 install DESTDIR=/out
COPY pg_extensions/vg_planner/run_regress_in_container.sh /usr/local/bin/vgp-regress

# The regression suite runs against a throwaway cluster with the library
# preloaded, as the stack runs it. A failing suite fails the build, so an image
# that exists has passed it.
FROM compiled AS tested
RUN vgp-regress /src/vg_planner

FROM postgres:18.4
ARG PG_MINOR=18.4
# THE FROM LINE ALONE DOES NOT HOLD THE PIN (issues/347). The extension packages
# were installed unversioned, and once pgvector was rebuilt for 18.7
# (0.8.7-1.pgdg13+2: Depends postgresql-18 >> 18.7) apt upgraded the SERVER inside
# this image: it ran 18.7 while saying 18.4, and the 2026-11-15 baselines were
# recorded on it. So the server packages are held, the extensions are pinned to
# builds that accept 18.4, and the build FAILS if the server is not ${PG_MINOR}.
# PostGIS 3.7.0: PGDG dropped 3.6.4 by 2026-11-30, so a fresh build could not
# resolve the old pin. The CloudNativePG profile still pins 3.6.4. The code uses
# only long-standing functions (ST_DWithin, ST_Distance, ST_Within, ST_MakePoint,
# ST_MakeEnvelope, ST_SetSRID, ST_GeomFromText, ST_GeomFromGeoJSON, geography),
# unchanged in 3.7.
# The FIRST 3.7.0 build, on purpose. Like pgvector above, the later rebuilds
# (3.7.0+dfsg-1.pgdg13+2, 3.7.0+dfsg-2.pgdg13+1) were compiled against 18.7: apt
# installs them on the held 18.4, but the library then fails to LOAD ("undefined
# symbol: heap_datum_check"), so CREATE EXTENSION and every ST_ call fail while the
# image builds clean. Checked on 2026-12-01 in a clean postgres:18.4 container.
# PGDG's main repository keeps only the newest builds (3.6.4 vanished from it), so
# its ARCHIVE repository is added too: it keeps every version, and these pins stay
# installable after main moves on (https only, hence ca-certificates first).
RUN set -eux; \
    apt-mark hold postgresql-18 postgresql-client-18 libpq5 postgresql-18-jit; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates; \
    echo "deb [ signed-by=/usr/local/share/keyrings/postgres.gpg.asc ] https://apt-archive.postgresql.org/pub/repos/apt trixie-pgdg-archive main" \
        > /etc/apt/sources.list.d/pgdg-archive.list; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
       postgresql-18-pgvector=0.8.7-1.pgdg13+1 \
       postgresql-18-postgis-3=3.7.0+dfsg-1.pgdg13+1 \
       postgresql-18-postgis-3-scripts=3.7.0+dfsg-1.pgdg13+1; \
    rm -rf /var/lib/apt/lists/*; \
    have="$(postgres --version | awk '{print $3}')"; \
    [ "$have" = "${PG_MINOR}" ] || { echo "image runs PostgreSQL $have, pinned ${PG_MINOR}"; exit 1; }
COPY --from=tested /out/ /
# Same extensions as the test stack, plus the plugin. Runs on first init only.
COPY docker/planner-pg/init-extensions.sql /docker-entrypoint-initdb.d/00-extensions.sql
