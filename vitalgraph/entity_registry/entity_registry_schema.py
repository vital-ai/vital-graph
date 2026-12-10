"""
PostgreSQL schema for the Entity Registry.

Global tables (not per-space) for tracking real-world entities
with unique identifiers, aliases, external identifiers, and same-as mappings.
"""

from typing import Dict, List

from .entity_status import STATUS_SETS


class EntityRegistrySchema:
    """
    Schema definitions for the Entity Registry tables.
    All tables are global (not per-space).
    """

    TABLES = {
        'entity_type': '''
            CREATE TABLE IF NOT EXISTS entity_type (
                type_id SERIAL PRIMARY KEY,
                type_key VARCHAR(50) UNIQUE NOT NULL,
                type_label VARCHAR(255) NOT NULL,
                type_description TEXT,
                is_active BOOLEAN NOT NULL DEFAULT TRUE,
                created_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                updated_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            )
        ''',

        # Metadata table for identifier namespaces (EIN, SSN, EMAIL, SF_LEAD_ID, ...).
        # type_key holds what entity_identifier.identifier_namespace stores.
        # VARCHAR(255) to match that column. No hard FK yet (Phase 2) — the write
        # path upserts here so new namespaces auto-register, preserving today's
        # free-text ingest behavior.
        'identifier_type': '''
            CREATE TABLE IF NOT EXISTS identifier_type (
                identifier_type_id SERIAL PRIMARY KEY,
                type_key VARCHAR(255) UNIQUE NOT NULL,
                type_label VARCHAR(255) NOT NULL,
                type_description TEXT,
                is_active BOOLEAN NOT NULL DEFAULT TRUE,
                created_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                updated_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            )
        ''',

        # Metadata table for alias types (aka, dba, legal, ...).
        # type_key holds what entity_alias.alias_type stores; VARCHAR(50) to match.
        'alias_type': '''
            CREATE TABLE IF NOT EXISTS alias_type (
                alias_type_id SERIAL PRIMARY KEY,
                type_key VARCHAR(50) UNIQUE NOT NULL,
                type_label VARCHAR(255) NOT NULL,
                type_description TEXT,
                is_active BOOLEAN NOT NULL DEFAULT TRUE,
                created_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                updated_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            )
        ''',

        'entity': '''
            CREATE TABLE IF NOT EXISTS entity (
                entity_id VARCHAR(50) PRIMARY KEY,
                entity_type_id INTEGER NOT NULL REFERENCES entity_type(type_id),
                primary_name VARCHAR(500) NOT NULL,
                description TEXT,
                country VARCHAR(100),
                region VARCHAR(255),
                locality VARCHAR(255),
                website VARCHAR(500),
                latitude DOUBLE PRECISION,
                longitude DOUBLE PRECISION,
                status VARCHAR(20) NOT NULL DEFAULT 'active',
                fuzzy_hash VARCHAR(32),
                created_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                updated_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                created_by VARCHAR(255),
                notes TEXT
            )
        ''',

        'entity_identifier': '''
            CREATE TABLE IF NOT EXISTS entity_identifier (
                identifier_id SERIAL PRIMARY KEY,
                entity_id VARCHAR(50) NOT NULL REFERENCES entity(entity_id) ON DELETE CASCADE,
                identifier_namespace VARCHAR(255) NOT NULL,
                identifier_value VARCHAR(500) NOT NULL,
                is_primary BOOLEAN DEFAULT FALSE,
                status VARCHAR(20) NOT NULL DEFAULT 'active',
                created_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                created_by VARCHAR(255),
                notes TEXT,
                entity_type_id INTEGER REFERENCES entity_type(type_id)
            )
        ''',

        'entity_alias': '''
            CREATE TABLE IF NOT EXISTS entity_alias (
                alias_id SERIAL PRIMARY KEY,
                entity_id VARCHAR(50) NOT NULL REFERENCES entity(entity_id) ON DELETE CASCADE,
                alias_name VARCHAR(500) NOT NULL,
                alias_type VARCHAR(50) NOT NULL DEFAULT 'aka',
                is_primary BOOLEAN DEFAULT FALSE,
                status VARCHAR(20) NOT NULL DEFAULT 'active',
                created_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                created_by VARCHAR(255),
                notes TEXT
            )
        ''',

        'entity_same_as': '''
            CREATE TABLE IF NOT EXISTS entity_same_as (
                same_as_id SERIAL PRIMARY KEY,
                source_entity_id VARCHAR(50) NOT NULL REFERENCES entity(entity_id),
                target_entity_id VARCHAR(50) NOT NULL REFERENCES entity(entity_id),
                relationship_type VARCHAR(50) NOT NULL DEFAULT 'same_as',
                status VARCHAR(20) NOT NULL DEFAULT 'active',
                confidence FLOAT,
                reason TEXT,
                created_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                retracted_time TIMESTAMPTZ,
                created_by VARCHAR(255),
                retracted_by VARCHAR(255),
                notes TEXT,
                CONSTRAINT no_self_reference CHECK (source_entity_id != target_entity_id)
            )
        ''',

        'category': '''
            CREATE TABLE IF NOT EXISTS category (
                category_id SERIAL PRIMARY KEY,
                category_key VARCHAR(50) UNIQUE NOT NULL,
                category_label VARCHAR(255) NOT NULL,
                category_description TEXT,
                is_active BOOLEAN NOT NULL DEFAULT TRUE,
                created_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                updated_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            )
        ''',

        'entity_category_map': '''
            CREATE TABLE IF NOT EXISTS entity_category_map (
                entity_category_id SERIAL PRIMARY KEY,
                entity_id VARCHAR(50) NOT NULL REFERENCES entity(entity_id) ON DELETE CASCADE,
                category_id INTEGER NOT NULL REFERENCES category(category_id),
                status VARCHAR(20) NOT NULL DEFAULT 'active',
                created_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                created_by VARCHAR(255),
                notes TEXT,
                CONSTRAINT uq_entity_category UNIQUE (entity_id, category_id)
            )
        ''',

        'entity_change_log': '''
            CREATE TABLE IF NOT EXISTS entity_change_log (
                log_id BIGSERIAL PRIMARY KEY,
                entity_id VARCHAR(50) REFERENCES entity(entity_id) ON DELETE SET NULL,
                change_type VARCHAR(50) NOT NULL,
                change_detail JSONB,
                changed_by VARCHAR(255),
                comment TEXT,
                created_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            )
        ''',

        'entity_location_type': '''
            CREATE TABLE IF NOT EXISTS entity_location_type (
                location_type_id SERIAL PRIMARY KEY,
                type_key VARCHAR(50) UNIQUE NOT NULL,
                type_label VARCHAR(255) NOT NULL,
                type_description TEXT,
                is_active BOOLEAN NOT NULL DEFAULT TRUE,
                created_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                updated_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            )
        ''',

        'entity_location': '''
            CREATE TABLE IF NOT EXISTS entity_location (
                location_id SERIAL PRIMARY KEY,
                entity_id VARCHAR(50) NOT NULL REFERENCES entity(entity_id) ON DELETE CASCADE,
                location_type_id INTEGER NOT NULL REFERENCES entity_location_type(location_type_id),
                location_name VARCHAR(255),
                description TEXT,
                address_line_1 VARCHAR(500),
                address_line_2 VARCHAR(500),
                locality VARCHAR(255),
                admin_area_2 VARCHAR(255),
                admin_area_1 VARCHAR(255),
                country VARCHAR(100),
                country_code VARCHAR(2),
                postal_code VARCHAR(50),
                formatted_address VARCHAR(1000),
                latitude DOUBLE PRECISION,
                longitude DOUBLE PRECISION,
                timezone VARCHAR(100),
                google_place_id VARCHAR(255),
                external_location_id VARCHAR(50),
                effective_from DATE,
                effective_to DATE,
                is_primary BOOLEAN DEFAULT FALSE,
                status VARCHAR(20) NOT NULL DEFAULT 'active',
                created_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                updated_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                created_by VARCHAR(255),
                notes TEXT
            )
        ''',

        'entity_location_category_map': '''
            CREATE TABLE IF NOT EXISTS entity_location_category_map (
                location_category_map_id SERIAL PRIMARY KEY,
                location_id INTEGER NOT NULL REFERENCES entity_location(location_id) ON DELETE CASCADE,
                category_id INTEGER NOT NULL REFERENCES category(category_id),
                status VARCHAR(20) NOT NULL DEFAULT 'active',
                created_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                created_by VARCHAR(255),
                notes TEXT,
                CONSTRAINT uq_location_category UNIQUE (location_id, category_id)
            )
        ''',

        'relationship_type': '''
            CREATE TABLE IF NOT EXISTS relationship_type (
                relationship_type_id SERIAL PRIMARY KEY,
                type_key VARCHAR(50) UNIQUE NOT NULL,
                type_label VARCHAR(255) NOT NULL,
                type_description TEXT,
                inverse_key VARCHAR(50),
                is_active BOOLEAN NOT NULL DEFAULT TRUE,
                created_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                updated_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                -- inverse_key points at another (or the same) relationship type.
                -- DEFERRABLE INITIALLY DEFERRED so mutual pairs (owner_of/owned_by)
                -- can be inserted in one transaction and checked at commit.
                CONSTRAINT fk_relationship_inverse FOREIGN KEY (inverse_key)
                    REFERENCES relationship_type(type_key) DEFERRABLE INITIALLY DEFERRED
            )
        ''',

        'entity_relationship': '''
            CREATE TABLE IF NOT EXISTS entity_relationship (
                relationship_id SERIAL PRIMARY KEY,
                entity_source VARCHAR(50) NOT NULL REFERENCES entity(entity_id) ON DELETE CASCADE,
                entity_destination VARCHAR(50) NOT NULL REFERENCES entity(entity_id) ON DELETE CASCADE,
                relationship_type_id INTEGER NOT NULL REFERENCES relationship_type(relationship_type_id),
                status VARCHAR(20) NOT NULL DEFAULT 'active',
                start_datetime TIMESTAMPTZ,
                end_datetime TIMESTAMPTZ,
                description TEXT,
                created_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                updated_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                created_by VARCHAR(255),
                notes TEXT,
                CONSTRAINT uq_entity_relationship UNIQUE (entity_source, entity_destination, relationship_type_id)
            )
        ''',

        'entity_fuzzy_band': '''
            CREATE TABLE IF NOT EXISTS entity_fuzzy_band (
                band_id SMALLINT NOT NULL,
                band_hash BYTEA NOT NULL,
                entity_key TEXT NOT NULL,
                PRIMARY KEY (band_id, band_hash, entity_key)
            )
        ''',

        'entity_fuzzy_phonetic_band': '''
            CREATE TABLE IF NOT EXISTS entity_fuzzy_phonetic_band (
                band_id SMALLINT NOT NULL,
                band_hash BYTEA NOT NULL,
                entity_key TEXT NOT NULL,
                PRIMARY KEY (band_id, band_hash, entity_key)
            )
        ''',

        'entity_fuzzy_hash': '''
            CREATE TABLE IF NOT EXISTS entity_fuzzy_hash (
                entity_id VARCHAR(50) PRIMARY KEY,
                fuzzy_hash CHAR(32) NOT NULL
            )
        ''',
    }

    INDEXES = [
        'CREATE INDEX IF NOT EXISTS idx_entity_type ON entity(entity_type_id)',
        'CREATE INDEX IF NOT EXISTS idx_entity_name ON entity(primary_name)',
        'CREATE INDEX IF NOT EXISTS idx_entity_status ON entity(status)',
        'CREATE INDEX IF NOT EXISTS idx_entity_country ON entity(country)',
        'CREATE INDEX IF NOT EXISTS idx_entity_created ON entity(created_time)',

        'CREATE INDEX IF NOT EXISTS idx_identifier_entity ON entity_identifier(entity_id)',
        'CREATE INDEX IF NOT EXISTS idx_identifier_namespace ON entity_identifier(identifier_namespace)',
        'CREATE INDEX IF NOT EXISTS idx_identifier_value ON entity_identifier(identifier_value)',
        'CREATE INDEX IF NOT EXISTS idx_identifier_ns_value ON entity_identifier(identifier_namespace, identifier_value)',

        'CREATE INDEX IF NOT EXISTS idx_alias_entity ON entity_alias(entity_id)',
        'CREATE INDEX IF NOT EXISTS idx_alias_name ON entity_alias(alias_name)',
        'CREATE INDEX IF NOT EXISTS idx_alias_type ON entity_alias(alias_type)',

        'CREATE INDEX IF NOT EXISTS idx_same_as_source ON entity_same_as(source_entity_id)',
        'CREATE INDEX IF NOT EXISTS idx_same_as_target ON entity_same_as(target_entity_id)',
        'CREATE INDEX IF NOT EXISTS idx_same_as_status ON entity_same_as(status)',

        'CREATE INDEX IF NOT EXISTS idx_category_key ON category(category_key)',

        'CREATE INDEX IF NOT EXISTS idx_catmap_entity ON entity_category_map(entity_id)',
        'CREATE INDEX IF NOT EXISTS idx_catmap_category ON entity_category_map(category_id)',
        'CREATE INDEX IF NOT EXISTS idx_catmap_status ON entity_category_map(status)',

        'CREATE INDEX IF NOT EXISTS idx_changelog_entity ON entity_change_log(entity_id)',
        'CREATE INDEX IF NOT EXISTS idx_changelog_type ON entity_change_log(change_type)',
        'CREATE INDEX IF NOT EXISTS idx_changelog_time ON entity_change_log(created_time)',
        'CREATE INDEX IF NOT EXISTS idx_changelog_changed_by ON entity_change_log(changed_by)',

        # Location indexes
        'CREATE INDEX IF NOT EXISTS idx_location_entity ON entity_location(entity_id)',
        'CREATE INDEX IF NOT EXISTS idx_location_type ON entity_location(location_type_id)',
        'CREATE INDEX IF NOT EXISTS idx_location_country ON entity_location(country)',
        'CREATE INDEX IF NOT EXISTS idx_location_admin1 ON entity_location(admin_area_1)',
        'CREATE INDEX IF NOT EXISTS idx_location_locality ON entity_location(locality)',
        'CREATE INDEX IF NOT EXISTS idx_location_postal ON entity_location(postal_code)',
        'CREATE INDEX IF NOT EXISTS idx_location_status ON entity_location(status)',
        'CREATE INDEX IF NOT EXISTS idx_location_primary ON entity_location(entity_id, is_primary) WHERE is_primary = TRUE',
        'CREATE INDEX IF NOT EXISTS idx_location_latlon ON entity_location(latitude, longitude) WHERE latitude IS NOT NULL',
        'CREATE INDEX IF NOT EXISTS idx_location_country_code ON entity_location(country_code)',
        'CREATE INDEX IF NOT EXISTS idx_location_place_id ON entity_location(google_place_id) WHERE google_place_id IS NOT NULL',
        'CREATE INDEX IF NOT EXISTS idx_location_external_id ON entity_location(external_location_id) WHERE external_location_id IS NOT NULL',
        'CREATE INDEX IF NOT EXISTS idx_location_effective ON entity_location(effective_from, effective_to)',
        'CREATE INDEX IF NOT EXISTS idx_loc_type_key ON entity_location_type(type_key)',
        'CREATE INDEX IF NOT EXISTS idx_loc_catmap_location ON entity_location_category_map(location_id)',
        'CREATE INDEX IF NOT EXISTS idx_loc_catmap_category ON entity_location_category_map(category_id)',
        'CREATE INDEX IF NOT EXISTS idx_loc_catmap_status ON entity_location_category_map(status)',

        # Relationship indexes
        'CREATE INDEX IF NOT EXISTS idx_rel_type_key ON relationship_type(type_key)',
        'CREATE INDEX IF NOT EXISTS idx_rel_source ON entity_relationship(entity_source)',
        'CREATE INDEX IF NOT EXISTS idx_rel_destination ON entity_relationship(entity_destination)',
        'CREATE INDEX IF NOT EXISTS idx_rel_type ON entity_relationship(relationship_type_id)',
        'CREATE INDEX IF NOT EXISTS idx_rel_status ON entity_relationship(status)',
        'CREATE INDEX IF NOT EXISTS idx_rel_dates ON entity_relationship(start_datetime, end_datetime)',

        # Fuzzy band indexes (covering index for fast band lookups)
        'CREATE INDEX IF NOT EXISTS idx_fuzzy_band_lookup ON entity_fuzzy_band (band_id, band_hash) INCLUDE (entity_key)',
        'CREATE INDEX IF NOT EXISTS idx_fuzzy_phonetic_lookup ON entity_fuzzy_phonetic_band (band_id, band_hash) INCLUDE (entity_key)',

        # Entity-id expression indexes, for removing every band row of one
        # entity without knowing its variant count (issues/252).
        #
        # Deleting by entity_key alone cannot use the primary key, where it is
        # the THIRD column: measured 6.3 s per call on production. These make it
        # an equality lookup instead. Equality, not LIKE — a prefix match is
        # unindexable under any non-C collation, which is every deployed
        # database.
        #
        # THE EXPRESSION DIFFERS PER TABLE. Primary keys are entity_id::variant;
        # phonetic keys are P::entity_id::variant. Field 1 of a phonetic key is
        # the literal 'P', so the primary expression here would build an index
        # holding a single distinct value. Must match ENTITY_ID_EXPR in
        # entity_fuzzy_storage.py.
        "CREATE INDEX IF NOT EXISTS idx_fuzzy_band_entity_id "
        "ON entity_fuzzy_band ((split_part(entity_key, '::', 1)))",
        "CREATE INDEX IF NOT EXISTS idx_fuzzy_phonetic_entity_id "
        "ON entity_fuzzy_phonetic_band ((split_part(entity_key, '::', 2)))",
    ]

    SEED_ENTITY_TYPES = [
        ('person', 'Person', 'An individual person'),
        ('business', 'Business', 'A business or company'),
        ('organization', 'Organization', 'A non-commercial organization'),
        ('government', 'Government', 'A government body or agency'),
    ]

    SEED_ENTITY_CATEGORIES = [
        ('customer', 'Customer', 'A customer or client'),
        ('partner', 'Partner', 'A business partner or affiliate'),
        ('vendor', 'Vendor', 'A vendor or supplier'),
        ('competitor', 'Competitor', 'A competitor'),
        ('prospect', 'Prospect', 'A prospective customer or lead'),
        ('investor', 'Investor', 'An investor or shareholder'),
        ('regulator', 'Regulator', 'A regulatory or oversight body'),
    ]

    SEED_LOCATION_TYPES = [
        ('headquarters', 'Headquarters', 'Primary headquarters'),
        ('branch', 'Branch Office', 'A branch or satellite office'),
        ('warehouse', 'Warehouse', 'A warehouse or distribution center'),
        ('mailing', 'Mailing Address', 'A mailing or correspondence address'),
        ('residence', 'Residence', 'A residential address'),
        ('registered', 'Registered Office', 'Officially registered office address'),
    ]

    SEED_RELATIONSHIP_TYPES = [
        ('parent_of', 'Parent Of', 'Parent company or organization', 'subsidiary_of'),
        ('subsidiary_of', 'Subsidiary Of', 'Subsidiary or child organization', 'parent_of'),
        ('employer_of', 'Employer Of', 'Employs a person', 'employee_of'),
        ('employee_of', 'Employee Of', 'Employed by an organization', 'employer_of'),
        ('investor_in', 'Investor In', 'Invests in an entity', 'funded_by'),
        ('funded_by', 'Funded By', 'Receives funding from an entity', 'investor_in'),
        ('partner_of', 'Partner Of', 'Business partner (symmetric)', 'partner_of'),
        ('advisor_to', 'Advisor To', 'Advises an entity', 'advised_by'),
        ('advised_by', 'Advised By', 'Receives advice from an entity', 'advisor_to'),
        ('supplier_to', 'Supplier To', 'Supplies goods/services to an entity', 'customer_of'),
        ('customer_of', 'Customer Of', 'Purchases goods/services from an entity', 'supplier_to'),
        ('board_member_of', 'Board Member Of', 'Serves on the board of an entity', 'has_board_member'),
        ('has_board_member', 'Has Board Member', 'Has a person on its board', 'board_member_of'),
        # An acquisition is a relationship between two entities that both go on
        # existing, not identity: it is not a same-as link (which would mark the
        # acquired entity merged and resolve callers to the acquirer).
        ('acquired_by', 'Acquired By', 'Was acquired by an entity', 'acquirer_of'),
        ('acquirer_of', 'Acquirer Of', 'Acquired an entity', 'acquired_by'),
    ]

    MIGRATIONS = [
        # Add latitude/longitude columns (idempotent)
        "ALTER TABLE entity ADD COLUMN IF NOT EXISTS latitude DOUBLE PRECISION",
        "ALTER TABLE entity ADD COLUMN IF NOT EXISTS longitude DOUBLE PRECISION",
        # Remove unique constraint on identifiers (same ID can map to multiple entities)
        "ALTER TABLE entity_identifier DROP CONSTRAINT IF EXISTS uq_entity_ns_value",
        # Clean up trace_id and partial index if they were previously applied
        "ALTER TABLE entity_identifier DROP COLUMN IF EXISTS trace_id",
        "DROP INDEX IF EXISTS uq_entity_ns_value_active",
        # Phase 0: entity table enhancements
        "ALTER TABLE entity ADD COLUMN IF NOT EXISTS metadata JSONB DEFAULT '{}'",
        "ALTER TABLE entity ADD COLUMN IF NOT EXISTS verified BOOLEAN DEFAULT FALSE",
        "ALTER TABLE entity ADD COLUMN IF NOT EXISTS verified_by VARCHAR(255)",
        "ALTER TABLE entity ADD COLUMN IF NOT EXISTS verified_time TIMESTAMPTZ",
        # Rename entity_category -> category (idempotent: rename only if old name exists)
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_name = 'entity_category') "
        "AND NOT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_name = 'category') "
        "THEN EXECUTE 'ALTER TABLE entity_category RENAME TO category'; END IF; END $$",
        # Rename the old category_key index to match new table name
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_indexes WHERE indexname = 'idx_category_key' AND tablename = 'entity_category') "
        "THEN EXECUTE 'ALTER INDEX idx_category_key RENAME TO idx_category_key_old'; END IF; END $$",
        # Add external_location_id for business-assigned location references
        "ALTER TABLE entity_location ADD COLUMN IF NOT EXISTS external_location_id VARCHAR(50)",
        # Fuzzy hash: MD5 of fuzzy-relevant fields for fast PG ↔ MemoryDB comparison
        "ALTER TABLE entity ADD COLUMN IF NOT EXISTS fuzzy_hash VARCHAR(32)",
        # Placeholder names never enter the fuzzy index (`issues/249`). Per NAME,
        # so an entity with a placeholder primary and a real alias stays findable
        # by the alias. The backfill runs ONLY in the step that adds the column:
        # re-running it at every startup would undo a manual "this is a real
        # name" correction. The pattern matches KNOWN_PLACEHOLDER_PATTERNS in
        # placeholder_names.py, the only format measured on production.
        "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM information_schema.columns "
        "WHERE table_name = 'entity' AND column_name = 'is_placeholder_name') THEN "
        "ALTER TABLE entity ADD COLUMN is_placeholder_name BOOLEAN NOT NULL DEFAULT FALSE; "
        "UPDATE entity SET is_placeholder_name = TRUE WHERE primary_name ~* '^company-[0-9]+$'; "
        "END IF; END $$",
        "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM information_schema.columns "
        "WHERE table_name = 'entity_alias' AND column_name = 'is_placeholder_name') THEN "
        "ALTER TABLE entity_alias ADD COLUMN is_placeholder_name BOOLEAN NOT NULL DEFAULT FALSE; "
        "UPDATE entity_alias SET is_placeholder_name = TRUE WHERE alias_name ~* '^company-[0-9]+$'; "
        "END IF; END $$",

        # --- Metadata management refactor (Phase 1) ---
        # is_active on the four existing lookup tables so a value can be retired
        # from dropdowns without deleting rows that reference it.
        "ALTER TABLE entity_type ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT TRUE",
        "ALTER TABLE category ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT TRUE",
        "ALTER TABLE relationship_type ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT TRUE",
        "ALTER TABLE entity_location_type ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT TRUE",
        # Backfill the two new metadata tables from the free-text values already in
        # use. Idempotent (ON CONFLICT); label defaults to the key and can be
        # renamed later via the management API. Tables are created in the CREATE
        # step, which runs before migrations.
        "INSERT INTO identifier_type (type_key, type_label) "
        "SELECT DISTINCT identifier_namespace, identifier_namespace FROM entity_identifier "
        "WHERE identifier_namespace IS NOT NULL ON CONFLICT (type_key) DO NOTHING",
        "INSERT INTO alias_type (type_key, type_label) "
        "SELECT DISTINCT alias_type, alias_type FROM entity_alias "
        "WHERE alias_type IS NOT NULL ON CONFLICT (type_key) DO NOTHING",

        # --- Metadata management (Phase 2): hard FKs on the promoted columns ---
        # Re-backfill immediately before adding each FK so any value written since
        # the initial backfill is covered (the add would fail on an orphan).
        # The write paths (_insert_identifier / _insert_alias) upsert the parent
        # row in the same transaction, so ingest stays FK-safe. RESTRICT (default)
        # also blocks a direct DELETE of an in-use type at the DB level, backing
        # up the app-layer delete guard.
        "INSERT INTO identifier_type (type_key, type_label) "
        "SELECT DISTINCT identifier_namespace, identifier_namespace FROM entity_identifier "
        "WHERE identifier_namespace IS NOT NULL ON CONFLICT (type_key) DO NOTHING",
        "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'fk_identifier_namespace_type') "
        "THEN ALTER TABLE entity_identifier ADD CONSTRAINT fk_identifier_namespace_type "
        "FOREIGN KEY (identifier_namespace) REFERENCES identifier_type(type_key); END IF; END $$",

        "INSERT INTO alias_type (type_key, type_label) "
        "SELECT DISTINCT alias_type, alias_type FROM entity_alias "
        "WHERE alias_type IS NOT NULL ON CONFLICT (type_key) DO NOTHING",
        "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'fk_alias_type_type') "
        "THEN ALTER TABLE entity_alias ADD CONSTRAINT fk_alias_type_type "
        "FOREIGN KEY (alias_type) REFERENCES alias_type(type_key); END IF; END $$",

        # Self-FK on relationship_type.inverse_key. DEFERRABLE INITIALLY DEFERRED
        # because inverse pairs are mutually referential (owner_of <-> owned_by):
        # both sides can be inserted in one transaction and validated at commit.
        "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'fk_relationship_inverse') "
        "THEN ALTER TABLE relationship_type ADD CONSTRAINT fk_relationship_inverse "
        "FOREIGN KEY (inverse_key) REFERENCES relationship_type(type_key) "
        "DEFERRABLE INITIALLY DEFERRED; END IF; END $$",

        # `issues/227`: the entity's TYPE on the identifier row, so uniqueness
        # can be declared per (namespace, entity_type). Safe to denormalise
        # because an entity's type is immutable (`update_entity` never writes
        # it). Only the column here: filling it for existing rows is
        # `apps/entity_registry/backfill_identifier_entity_type.py`, batched,
        # because one UPDATE over the table outlasts a 60 s statement_timeout.
        # New rows get it from `_insert_identifier`.
        "ALTER TABLE entity_identifier ADD COLUMN IF NOT EXISTS entity_type_id INTEGER "
        "REFERENCES entity_type(type_id)",
    ]

    # ------------------------------------------------------------------
    # DECLARED UNIQUE IDENTIFIERS (`issues/227`)
    # ------------------------------------------------------------------
    #
    # A (type_key, namespace) pair is declared UNIQUE: at most one ACTIVE
    # identifier row per value for entities of that type. The declaration IS a
    # partial unique index on `entity_identifier`, so every write path —
    # `create_entity`, `add_identifier`, `resolve_or_create_entity` — is held to
    # it, and `resolve_or_create_entity` works only for a declared pair.
    #
    # Everything NOT declared keeps today's semantics: identifiers are pointers,
    # not identity, and `lookup_by_identifier` returns a list. A blanket unique
    # constraint would reject legitimate data (one Salesforce lead is a person
    # AND a business; a contact and its company share a phone).
    #
    # PER DATABASE, NOT IN CODE. Each install has its own identifier namespaces
    # and its own duplicates to merge, so which pairs are declared is that
    # install's data: the index's existence in that database is the whole
    # record (`is_identifier_declared`). There is no list here. An operator
    # declares a pair with
    # `apps/entity_registry/declare_unique_identifiers.py --apply TYPE:NAMESPACE`,
    # which refuses while any existing row contradicts it — that refusal IS the
    # precondition check; `--report` shows what blocks each pair.

    @staticmethod
    def declared_index_name(type_key: str, namespace: str) -> str:
        """The partial unique index that IS the declaration for this pair."""
        import hashlib
        import re
        base = re.sub(r'[^a-z0-9]+', '_', f"uq_ident_{namespace}_{type_key}".lower()).strip('_')
        if len(base) <= 63:
            return base
        return base[:54] + '_' + hashlib.sha1(base.encode()).hexdigest()[:8]

    @classmethod
    def declared_index_sql(cls, type_key: str, namespace: str, type_id: int) -> str:
        """The DDL for one declaration, with THIS database's type id.

        A partial-index predicate must be immutable, so it cannot join
        `entity_type` to look up `type_key`; the surrogate `type_id` is a
        literal. It is SERIAL, seeded in whatever order each database happened
        to be seeded in (on dev `person` is 1 and `business` 2), so it is
        resolved per database at emit time — a hardcoded id builds a perfectly
        valid index over the WRONG type, and nothing reports it.
        """
        ns = namespace.replace("'", "''")
        return (
            f"CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS "
            f"{cls.declared_index_name(type_key, namespace)} "
            f"ON entity_identifier (identifier_namespace, identifier_value, entity_type_id) "
            f"WHERE identifier_namespace = '{ns}' AND entity_type_id = {int(type_id)} "
            f"AND status = 'active'")

    VIEWS = [
        """CREATE OR REPLACE VIEW entity_location_view AS
            SELECT *, (effective_to IS NULL OR effective_to >= CURRENT_DATE) AS is_active
            FROM entity_location""",
        """CREATE OR REPLACE VIEW entity_relationship_view AS
            SELECT *,
                (status = 'active'
                 AND (start_datetime IS NULL OR start_datetime <= CURRENT_TIMESTAMP)
                 AND (end_datetime IS NULL OR end_datetime >= CURRENT_TIMESTAMP)
                ) AS is_current
            FROM entity_relationship""",
    ]

    def create_tables_sql(self) -> List[str]:
        """Get SQL statements to create all entity registry tables in order."""
        return [sql.strip() for sql in self.TABLES.values()]

    def migrations_sql(self) -> List[str]:
        """Get SQL statements for schema migrations (safe to re-run)."""
        return list(self.MIGRATIONS) + self._status_standardization_sql()

    @staticmethod
    def _status_standardization_sql() -> List[str]:
        """status vocabulary standardization (all migrations idempotent):

        1. Unify the binary 'gone' word: 'removed' -> 'retracted' on the three
           tables that used it. Runs before the CHECK constraints so no row
           violates them.
        2. A CHECK constraint per table encoding its allowed status set from
           entity_status.STATUS_SETS, so a fourth word can never be inserted.
        """
        stmts: List[str] = [
            "UPDATE entity_category_map          SET status = 'retracted' WHERE status = 'removed'",
            "UPDATE entity_location              SET status = 'retracted' WHERE status = 'removed'",
            "UPDATE entity_location_category_map SET status = 'retracted' WHERE status = 'removed'",
        ]
        for table, allowed in STATUS_SETS.items():
            in_list = ', '.join(f"'{s}'" for s in allowed)
            cname = f"chk_{table}_status"
            stmts.append(
                f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = '{cname}') "
                f"THEN ALTER TABLE {table} ADD CONSTRAINT {cname} "
                f"CHECK (status IN ({in_list})); END IF; END $$"
            )
        return stmts

    def create_indexes_sql(self) -> List[str]:
        """Get SQL statements to create all indexes."""
        return list(self.INDEXES)

    def seed_entity_types_sql(self) -> str:
        """Get SQL statement to insert seed entity types (idempotent)."""
        values = ', '.join(
            f"('{key}', '{label}', '{desc}')"
            for key, label, desc in self.SEED_ENTITY_TYPES
        )
        return f"""
            INSERT INTO entity_type (type_key, type_label, type_description)
            VALUES {values}
            ON CONFLICT (type_key) DO NOTHING
        """

    def seed_entity_categories_sql(self) -> str:
        """Get SQL statement to insert seed categories (idempotent)."""
        values = ', '.join(
            f"('{key}', '{label}', '{desc}')"
            for key, label, desc in self.SEED_ENTITY_CATEGORIES
        )
        return f"""
            INSERT INTO category (category_key, category_label, category_description)
            VALUES {values}
            ON CONFLICT (category_key) DO NOTHING
        """

    def seed_location_types_sql(self) -> str:
        """Get SQL statement to insert seed location types (idempotent)."""
        values = ', '.join(
            f"('{key}', '{label}', '{desc}')"
            for key, label, desc in self.SEED_LOCATION_TYPES
        )
        return f"""
            INSERT INTO entity_location_type (type_key, type_label, type_description)
            VALUES {values}
            ON CONFLICT (type_key) DO NOTHING
        """

    def seed_relationship_types_sql(self) -> str:
        """Get SQL statement to insert seed relationship types (idempotent)."""
        values = ', '.join(
            f"('{key}', '{label}', '{desc}', {('chr(39) + inv + chr(39)') if inv else 'NULL'})"
            .replace("chr(39) + inv + chr(39)", f"'{inv}'")
            for key, label, desc, inv in self.SEED_RELATIONSHIP_TYPES
        )
        return f"""
            INSERT INTO relationship_type (type_key, type_label, type_description, inverse_key)
            VALUES {values}
            ON CONFLICT (type_key) DO NOTHING
        """

    def create_views_sql(self) -> List[str]:
        """Get SQL statements to create all views."""
        return list(self.VIEWS)
