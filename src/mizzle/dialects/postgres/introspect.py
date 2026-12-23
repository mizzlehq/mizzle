"""Read a live PostgreSQL schema into a Snapshot (used by push, pull and studio)."""

from __future__ import annotations

import copy
import json
import logging
import re
from collections.abc import Callable, Sequence
from functools import partial
from typing import Protocol, cast

from mizzle.core.errors import DatabaseError, SchemaError
from mizzle.core.snapshot import (
    CheckSnap,
    ColumnSnap,
    EnumSnap,
    ForeignKeySnap,
    GeneratedSnap,
    IdentitySnap,
    IndexSnap,
    PolicySnap,
    PrimaryKeySnap,
    RlsSnap,
    RoleSnap,
    Snapshot,
    TableSnap,
    UniqueSnap,
    ViewSnap,
    check_schema_name,
    empty_snapshot,
    key,
    sequence_defaults,
)
from mizzle.dialects.base import Connection
from mizzle.dialects.postgres.ddl import (
    DEFAULT_SCHEMA,
    EQ,
    NE,
    PG_CLASS,
    PRINTED,
    REGCLASS,
    SERIAL_TYPES,
    create_index,
    default_sql,
    literal,
    normalize_default,
    qualified,
    quote,
    quote_collation,
    requote_casts,
    requote_type,
)

MIGRATIONS_TABLE = "__mizzle_migrations"

_ACTIONS = {"a": None, "r": "restrict", "c": "cascade", "n": "set null", "d": "set default"}
_NEXTVAL = re.compile(r"nextval\('.*'::regclass\)")

# Every built-in, catalog, catalog type and operator below is named in pg_catalog (K8-6).
# Arrays come back as text[]: on a name[] or int2[] result asyncpg first runs its own type
# lookup, which calls current_setting() and set_config() unqualified.
_GT = "OPERATOR(pg_catalog.>)"
_LT = "OPERATOR(pg_catalog.<)"


def _chars(*kinds: str) -> str:
    """``= ANY`` of "char" catalog codes (``IN`` would resolve ``=`` on the path)."""
    return f"{EQ} ANY ('{{{','.join(kinds)}}}'::pg_catalog.\"char\"[])"


# Objects that belong to an extension (pg_trgm's functions...) are not the schema's own.
_NOT_EXTENSION = (
    "NOT EXISTS (SELECT 1 FROM pg_catalog.pg_depend d WHERE d.classid "
    f"{EQ} 'pg_catalog.{{catalog}}'{REGCLASS}\n"
    f"                  AND d.objid {EQ} {{oid}} AND d.deptype {EQ} 'e')"
)


# A partition, an inheritance child or an extension's table: not managed (K6-3, K6-6). A
# foreign key that references one is not managed either (K7-2).
def _unmanaged_relation(oid: str) -> str:
    return (
        f"(EXISTS (SELECT 1 FROM pg_catalog.pg_inherits i WHERE i.inhrelid {EQ} {oid})\n  OR "
        + _NOT_EXTENSION.format(catalog="pg_class", oid=oid).removeprefix("NOT ")
        + ")"
    )


# A Table needs a column, so CREATE TABLE t () is not read (not managed, G20).
_HAS_COLUMNS = (
    f"EXISTS (SELECT 1 FROM pg_catalog.pg_attribute a WHERE a.attrelid {EQ} c.oid"
    f" AND a.attnum {_GT} 0 AND NOT a.attisdropped)"
)


# A collation ``c`` in schema ``cn``: the bare name where that finds it, else "schema"."name"
# (a dot alone is part of the name: en_US.utf8), as quote_collation() reads them (M9).
_COLLATION = f"""CASE WHEN cn.nspname {EQ} 'pg_catalog'
              OR (cn.nspname {EQ} 'public' AND pg_catalog.pg_collation_is_visible(c.oid))
            THEN c.collname::pg_catalog.text
            ELSE pg_catalog.concat(
              '"', pg_catalog.replace(cn.nspname::pg_catalog.text, '"', '""'),
              '"."', pg_catalog.replace(c.collname::pg_catalog.text, '"', '""'), '"') END"""

_TABLES = f"""
SELECT c.oid, n.nspname AS schema, c.relname AS name,
       c.relrowsecurity AS rls, c.relforcerowsecurity AS rls_force,
       pg_catalog.obj_description(c.oid, 'pg_class') AS comment,
       c.relpersistence::pg_catalog.text AS persistence,
       coalesce(c.reloptions, '{{}}') AS options,
       coalesce(tc.reloptions, '{{}}') AS toast_options
FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid {EQ} c.relnamespace
LEFT JOIN pg_catalog.pg_class tc ON tc.oid {EQ} c.reltoastrelid
-- A partitioned table reads as a plain one; its partitions and inheritance children are
-- not read (not managed, K6-6), nor are an extension's tables (K6-3).
WHERE c.relkind {_chars("r", "p")} AND n.nspname {EQ} ANY($1::pg_catalog.text[])
  AND c.relname {NE} $2 AND NOT {_unmanaged_relation("c.oid")} AND {_HAS_COLUMNS}
ORDER BY n.nspname, c.relname
"""

log = logging.getLogger("mizzle")

_COLUMNS = f"""
SELECT a.attrelid AS table_oid, a.attname AS name,
       pg_catalog.pg_get_serial_sequence(a.attrelid{REGCLASS}::pg_catalog.text, a.attname)
         AS owned_sequence,
       pg_catalog.format_type(a.atttypid, a.atttypmod) AS type, a.attnotnull AS not_null,
       pg_catalog.pg_get_expr(d.adbin, d.adrelid) AS default,
       a.attidentity::pg_catalog.text AS identity, a.attgenerated::pg_catalog.text AS generated,
       CASE WHEN c.oid IS NOT NULL THEN {_COLLATION} END AS collation,
       pg_catalog.col_description(a.attrelid, a.attnum) AS comment,
       s.seqstart AS identity_start, s.seqincrement AS identity_increment,
       s.seqmin AS identity_min, s.seqmax AS identity_max, s.seqcache AS identity_cache,
       s.seqcycle AS identity_cycle,
       -- NOT NULL ... NOT VALID (PostgreSQL 18; before it there is no contype 'n').
       EXISTS (SELECT 1 FROM pg_catalog.pg_constraint nn WHERE nn.conrelid {EQ} a.attrelid
               AND nn.contype {EQ} 'n' AND NOT nn.convalidated
               AND a.attnum {EQ} ANY (nn.conkey)) AS not_null_not_valid
FROM pg_catalog.pg_attribute a
LEFT JOIN pg_catalog.pg_attrdef d ON d.adrelid {EQ} a.attrelid AND d.adnum {EQ} a.attnum
JOIN pg_catalog.pg_type t ON t.oid {EQ} a.atttypid
-- Only one that is not the type's own: name and a domain can have another than default (M5).
LEFT JOIN pg_catalog.pg_collation c ON c.oid {EQ} a.attcollation
  AND a.attcollation {NE} t.typcollation
LEFT JOIN pg_catalog.pg_namespace cn ON cn.oid {EQ} c.collnamespace
-- An identity column's sequence depends on it internally (deptype 'i'), a serial one's
-- automatically ('a').
LEFT JOIN pg_catalog.pg_sequence s ON s.seqrelid {EQ} (
  SELECT dep.objid FROM pg_catalog.pg_depend dep
  JOIN pg_catalog.pg_sequence ds ON ds.seqrelid {EQ} dep.objid
  WHERE dep.refclassid {EQ} {PG_CLASS} AND dep.refobjid {EQ} a.attrelid
    AND dep.refobjsubid {EQ} a.attnum AND dep.classid {EQ} {PG_CLASS}
    AND dep.deptype {_chars("a", "i")}
  ORDER BY dep.deptype DESC, dep.objid LIMIT 1)
WHERE a.attrelid {EQ} ANY($1::pg_catalog.oid[]) AND a.attnum {_GT} 0 AND NOT a.attisdropped
ORDER BY a.attrelid, a.attnum
"""

_CONSTRAINTS = f"""
SELECT con.conrelid AS table_oid, con.conname AS name, con.contype::pg_catalog.text AS kind,
       ARRAY(SELECT a.attname::pg_catalog.text
             FROM pg_catalog.unnest(con.conkey) WITH ORDINALITY k(n, ord)
             JOIN pg_catalog.pg_attribute a ON a.attrelid {EQ} con.conrelid AND a.attnum {EQ} k.n
             ORDER BY k.ord) AS columns,
       fn.nspname AS ref_schema, fc.relname AS ref_table,
       ARRAY(SELECT a.attname::pg_catalog.text
             FROM pg_catalog.unnest(con.confkey) WITH ORDINALITY k(n, ord)
             JOIN pg_catalog.pg_attribute a ON a.attrelid {EQ} con.confrelid AND a.attnum {EQ} k.n
             ORDER BY k.ord) AS ref_columns,
       con.confdeltype::pg_catalog.text AS on_delete,
       con.confdelsetcols IS NOT NULL AS delete_set_columns,
       con.confupdtype::pg_catalog.text AS on_update,
       pg_catalog.pg_get_constraintdef(con.oid) AS definition,
       con.condeferrable AS deferrable, con.condeferred AS initially_deferred,
       con.convalidated AS validated, con.conenforced AS enforced, con.conperiod AS period,
       EXISTS (SELECT 1 FROM pg_catalog.pg_index i WHERE i.indexrelid {EQ} con.conindid
               AND i.indnatts {_GT} i.indnkeyatts) AS has_include,
       EXISTS (SELECT 1 FROM pg_catalog.pg_index i WHERE i.indexrelid {EQ} con.conindid
               AND i.indnullsnotdistinct) AS nulls_not_distinct
FROM pg_catalog.pg_constraint con
LEFT JOIN pg_catalog.pg_class fc ON fc.oid {EQ} con.confrelid
LEFT JOIN pg_catalog.pg_namespace fn ON fn.oid {EQ} fc.relnamespace
-- Exclusion constraints (contype 'x') are not managed: not read. Nor are the per-partition
-- copies of an FK that references a partitioned table (K6-2), nor an FK to a table that
-- is not managed (K7-2), nor one to a table in a schema not read (F10).
WHERE con.conrelid {EQ} ANY($1::pg_catalog.oid[]) AND con.contype {_chars("p", "u", "f", "c")}
  AND con.conparentid {EQ} 0
  AND NOT (con.contype {EQ} 'f' AND ({_unmanaged_relation("con.confrelid")}
                                     OR fn.nspname {NE} ALL($2::pg_catalog.text[])))
ORDER BY con.conrelid, con.conname
"""

_INDEXES = f"""
SELECT i.indrelid AS table_oid, ic.relname AS name, i.indisunique AS unique,
       -- Key columns only: INCLUDE columns follow them in indkey (C25).
       ARRAY(SELECT a.attname::pg_catalog.text
             FROM pg_catalog.unnest(i.indkey::pg_catalog.int2[]) WITH ORDINALITY k(n, ord)
             JOIN pg_catalog.pg_attribute a ON a.attrelid {EQ} i.indrelid AND a.attnum {EQ} k.n
             WHERE k.ord OPERATOR(pg_catalog.<=) i.indnkeyatts ORDER BY k.ord) AS columns,
       i.indnatts {_GT} i.indnkeyatts AS has_include,
       -- Per key: DESC (bit 1) and NULLS FIRST (bit 2), and a collation other than the
       -- column's own.
       ARRAY(SELECT k.o::pg_catalog.text
             FROM pg_catalog.unnest(i.indoption::pg_catalog.int2[]) WITH ORDINALITY k(o, ord)
             ORDER BY k.ord) AS key_options,
       ARRAY(SELECT CASE WHEN c.oid IS NULL OR c.oid {EQ} a.attcollation
                          OR (c.collname {EQ} 'default' AND a.attnum IS NULL) THEN NULL
                          ELSE {_COLLATION} END
             FROM pg_catalog.unnest(i.indcollation::pg_catalog.oid[]) WITH ORDINALITY k(o, ord)
             LEFT JOIN pg_catalog.pg_collation c ON c.oid {EQ} k.o
             LEFT JOIN pg_catalog.pg_namespace cn ON cn.oid {EQ} c.collnamespace
             LEFT JOIN pg_catalog.pg_attribute a ON a.attrelid {EQ} i.indrelid
                  AND a.attnum {EQ} (i.indkey::pg_catalog.int2[])[k.ord OPERATOR(pg_catalog.-) 1]
             ORDER BY k.ord) AS collations,
       pg_catalog.pg_get_expr(i.indpred, i.indrelid) AS predicate,
       i.indexprs IS NOT NULL AS has_expressions,
       -- Each key on its own, straight from the catalog (no parsing of definition text).
       -- One with an array has every bracket, as spread_array_casts() reads them.
       ARRAY(SELECT pg_catalog.pg_get_indexdef(i.indexrelid, k, pg_catalog.strpos(
               pg_catalog.pg_get_indexdef(i.indexrelid, k, true), 'ARRAY[') {EQ} 0)
             FROM pg_catalog.generate_series(1, i.indnkeyatts) AS k
             ORDER BY k) AS keys,
       am.amname AS method,
       ARRAY(SELECT CASE WHEN oc.opcdefault AND a.attoptions IS NULL THEN NULL
                         WHEN pg_catalog.pg_opclass_is_visible(oc.oid)
                         THEN pg_catalog.quote_ident(oc.opcname::pg_catalog.text)
                         ELSE pg_catalog.concat(pg_catalog.quote_ident(
                                ocn.nspname::pg_catalog.text), '.',
                              pg_catalog.quote_ident(oc.opcname::pg_catalog.text)) END
             FROM pg_catalog.unnest(i.indclass::pg_catalog.oid[]) WITH ORDINALITY k(o, ord)
             JOIN pg_catalog.pg_opclass oc ON oc.oid {EQ} k.o
             JOIN pg_catalog.pg_namespace ocn ON ocn.oid {EQ} oc.opcnamespace
             JOIN pg_catalog.pg_attribute a ON a.attrelid {EQ} i.indexrelid AND a.attnum {EQ} k.ord
             ORDER BY k.ord) AS opclasses,
       -- Operator class parameters per key: gist_trgm_ops(siglen='32').
       ARRAY(SELECT pg_catalog.array_to_json(a.attoptions)::pg_catalog.text
             FROM pg_catalog.pg_attribute a WHERE a.attrelid {EQ} i.indexrelid
              AND a.attnum OPERATOR(pg_catalog.<=) i.indnkeyatts
             ORDER BY a.attnum) AS opclass_options,
       coalesce(ic.reloptions, '{{}}') AS options,
       i.indnullsnotdistinct AS nulls_not_distinct,
       -- Left by a failed CREATE INDEX CONCURRENTLY, or being built by one right now: that
       -- holds this lock on the table (VACUUM and ANALYZE do too). An index on a partitioned table
       -- is invalid while a partition lacks it: partitions are not managed.
       i.indisvalid OR ic.relkind {EQ} 'I' AS valid,
       NOT i.indisvalid AND EXISTS (SELECT 1 FROM pg_catalog.pg_locks l
         LEFT JOIN pg_catalog.pg_stat_progress_vacuum v ON v.pid {EQ} l.pid
         LEFT JOIN pg_catalog.pg_stat_progress_analyze an ON an.pid {EQ} l.pid
         WHERE l.locktype {EQ} 'relation' AND l.relation {EQ} i.indrelid AND l.granted
           AND l.mode {EQ} 'ShareUpdateExclusiveLock'
           AND l.pid {NE} pg_catalog.pg_backend_pid() AND v.pid IS NULL AND an.pid IS NULL
           AND l.database {EQ} (SELECT db.oid FROM pg_catalog.pg_database db
                                WHERE db.datname {EQ} pg_catalog.current_database())) AS building
FROM pg_catalog.pg_index i
JOIN pg_catalog.pg_class ic ON ic.oid {EQ} i.indexrelid
JOIN pg_catalog.pg_am am ON am.oid {EQ} ic.relam
WHERE i.indrelid {EQ} ANY($1::pg_catalog.oid[])
  -- The index of a key or of an exclusion constraint (not managed) is not an index of its own.
  AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_constraint con
                  WHERE con.conindid {EQ} i.indexrelid AND con.contype {_chars("p", "u", "x")})
ORDER BY i.indrelid, ic.relname
"""

_ENUMS = f"""
SELECT n.nspname AS schema, t.typname AS name,
       ARRAY(SELECT e.enumlabel::pg_catalog.text FROM pg_catalog.pg_enum e
             WHERE e.enumtypid {EQ} t.oid ORDER BY e.enumsortorder) AS values
FROM pg_catalog.pg_type t
JOIN pg_catalog.pg_namespace n ON n.oid {EQ} t.typnamespace
WHERE n.nspname {EQ} ANY($1::pg_catalog.text[])
  AND t.typtype {EQ} 'e'
  AND {_NOT_EXTENSION.format(catalog="pg_type", oid="t.oid")}
ORDER BY n.nspname, t.typname
"""

_VIEWS = f"""
SELECT c.oid, n.nspname AS schema, c.relname AS name, c.relkind {EQ} 'm' AS materialized,
       pg_catalog.pg_get_viewdef(c.oid) AS definition, coalesce(c.reloptions, '{{}}') AS options,
       pg_catalog.obj_description(c.oid, 'pg_class') AS comment
FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid {EQ} c.relnamespace
WHERE c.relkind {_chars("v", "m")} AND n.nspname {EQ} ANY($1::pg_catalog.text[])
  AND {_NOT_EXTENSION.format(catalog="pg_class", oid="c.oid")}
ORDER BY n.nspname, c.relname
"""

# What mizzle does not manage, for pull to say it leaves out (K8): generate, push and pull
# neither read nor drop these.
_IN_SCHEMAS = f"n.nspname {EQ} ANY($1::pg_catalog.text[])"
_REL = f"{REGCLASS}::pg_catalog.text"
_SKIPPED = f"""
SELECT pg_catalog.concat(CASE WHEN p.prokind {EQ} 'p' THEN 'procedure ' ELSE 'function ' END,
       p.oid::pg_catalog.regprocedure::pg_catalog.text) AS what
FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid {EQ} p.pronamespace
WHERE p.prokind {_chars("f", "p")} AND {_IN_SCHEMAS}
  AND {_NOT_EXTENSION.format(catalog="pg_proc", oid="p.oid")}
UNION ALL
SELECT pg_catalog.concat('trigger ', pg_catalog.quote_ident(t.tgname), ' on ', c.oid{_REL})
FROM pg_catalog.pg_trigger t JOIN pg_catalog.pg_class c ON c.oid {EQ} t.tgrelid
JOIN pg_catalog.pg_namespace n ON n.oid {EQ} c.relnamespace
WHERE NOT t.tgisinternal AND {_IN_SCHEMAS}
UNION ALL
SELECT pg_catalog.concat(CASE WHEN t.typtype {EQ} 'd' THEN 'domain ' ELSE 'composite type ' END,
       t.oid::pg_catalog.regtype::pg_catalog.text)
FROM pg_catalog.pg_type t JOIN pg_catalog.pg_namespace n ON n.oid {EQ} t.typnamespace
LEFT JOIN pg_catalog.pg_class c ON c.oid {EQ} t.typrelid
WHERE (t.typtype {EQ} 'd' OR (t.typtype {EQ} 'c' AND c.relkind {EQ} 'c'))
  AND {_IN_SCHEMAS}
  AND {_NOT_EXTENSION.format(catalog="pg_type", oid="t.oid")}
UNION ALL
SELECT pg_catalog.concat('extension ', pg_catalog.quote_ident(e.extname))
FROM pg_catalog.pg_extension e WHERE e.extname {NE} 'plpgsql'
UNION ALL
SELECT pg_catalog.concat('exclusion constraint ', pg_catalog.quote_ident(con.conname), ' on ',
       con.conrelid{_REL})
FROM pg_catalog.pg_constraint con JOIN pg_catalog.pg_class c ON c.oid {EQ} con.conrelid
JOIN pg_catalog.pg_namespace n ON n.oid {EQ} c.relnamespace
WHERE con.contype {EQ} 'x' AND {_IN_SCHEMAS}
UNION ALL
SELECT pg_catalog.concat('foreign key ', pg_catalog.quote_ident(con.conname), ' on ',
       con.conrelid{_REL}, ' (it references ', con.confrelid{_REL},
       CASE WHEN fn.nspname {NE} ALL($1::pg_catalog.text[]) THEN ', outside schema_filter' END,
       ')')
FROM pg_catalog.pg_constraint con JOIN pg_catalog.pg_class c ON c.oid {EQ} con.conrelid
JOIN pg_catalog.pg_namespace n ON n.oid {EQ} c.relnamespace
JOIN pg_catalog.pg_class fc ON fc.oid {EQ} con.confrelid
JOIN pg_catalog.pg_namespace fn ON fn.oid {EQ} fc.relnamespace
WHERE con.contype {EQ} 'f' AND con.conparentid {EQ} 0 AND {_IN_SCHEMAS}
  AND ({_unmanaged_relation("con.confrelid")} OR fn.nspname {NE} ALL($1::pg_catalog.text[]))
UNION ALL
SELECT pg_catalog.concat('sequence ', c.oid{_REL})
FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid {EQ} c.relnamespace
WHERE c.relkind {EQ} 'S' AND {_IN_SCHEMAS}
  AND {_NOT_EXTENSION.format(catalog="pg_class", oid="c.oid")}
  -- A nullable serial is read as an integer: its sequence is not made with it.
  AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_depend d
                  JOIN pg_catalog.pg_attribute a ON a.attrelid {EQ} d.refobjid
                       AND a.attnum {EQ} d.refobjsubid
                  WHERE d.classid {EQ} {PG_CLASS} AND d.refclassid {EQ} {PG_CLASS}
                  AND d.objid {EQ} c.oid AND d.refobjsubid {_GT} 0
                  AND (d.deptype {EQ} 'i' OR (d.deptype {EQ} 'a' AND a.attnotnull)))
UNION ALL
SELECT pg_catalog.concat(CASE WHEN c.relispartition THEN 'partition '
                              ELSE 'table inheritance ' END,
       c.oid{_REL}, ' of ', i.inhparent{_REL})
FROM pg_catalog.pg_inherits i JOIN pg_catalog.pg_class c ON c.oid {EQ} i.inhrelid
JOIN pg_catalog.pg_namespace n ON n.oid {EQ} c.relnamespace
WHERE {_IN_SCHEMAS} AND c.relkind {_chars("r", "p", "f")}  -- not indexes (K4-10)
UNION ALL
-- The table itself is read, as a plain one.
SELECT pg_catalog.concat('the PARTITION BY of table ', c.oid{_REL})
FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid {EQ} c.relnamespace
WHERE c.relkind {EQ} 'p' AND {_IN_SCHEMAS} AND NOT {_unmanaged_relation("c.oid")}
  AND {_HAS_COLUMNS}
UNION ALL
SELECT pg_catalog.concat('the storage options of ', con.conindid{_REL}, ' (the index of a key)')
FROM pg_catalog.pg_constraint con JOIN pg_catalog.pg_class c ON c.oid {EQ} con.conindid
JOIN pg_catalog.pg_namespace n ON n.oid {EQ} c.relnamespace
WHERE con.contype {_chars("p", "u")} AND c.reloptions IS NOT NULL AND {_IN_SCHEMAS}
  AND {_NOT_EXTENSION.format(catalog="pg_class", oid="con.conrelid")}
UNION ALL
SELECT pg_catalog.concat(o.what, ' of column ', c.oid{_REL}, '.',
                         pg_catalog.quote_ident(a.attname))
FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_class c ON c.oid {EQ} a.attrelid
JOIN pg_catalog.pg_namespace n ON n.oid {EQ} c.relnamespace
JOIN pg_catalog.pg_type t ON t.oid {EQ} a.atttypid
LEFT JOIN pg_catalog.pg_class s ON a.attidentity {NE} '' AND s.oid {EQ}
  pg_catalog.pg_get_serial_sequence(c.oid{_REL}, a.attname){REGCLASS}
CROSS JOIN LATERAL (VALUES
  ('STORAGE', a.attstorage {NE} t.typstorage),
  ('COMPRESSION', a.attcompression {NE} ''),
  ('the sequence name', pg_catalog.strpos(s.relname,
    pg_catalog.concat(c.relname, '_', a.attname, '_seq')) {NE} 1
    AND pg_catalog.length(pg_catalog.concat(c.relname, '_', a.attname)) {_LT} 58)
) o(what, differs)
WHERE c.relkind {_chars("r", "p")} AND {_IN_SCHEMAS} AND a.attnum {_GT} 0 AND o.differs
  AND NOT a.attisdropped AND NOT {_unmanaged_relation("c.oid")}
UNION ALL
SELECT pg_catalog.concat('table ', c.oid{_REL}, ' (it has no columns)')
FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid {EQ} c.relnamespace
WHERE c.relkind {_chars("r", "p")} AND {_IN_SCHEMAS} AND NOT c.relispartition
  AND c.relname {NE} $2 AND NOT {_unmanaged_relation("c.oid")} AND NOT {_HAS_COLUMNS}
UNION ALL
SELECT pg_catalog.concat('grants on ', c.oid{_REL})
FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid {EQ} c.relnamespace
WHERE c.relkind {_chars("r", "p", "v", "m")} AND {_IN_SCHEMAS} AND NOT c.relispartition
  AND c.relname {NE} $2 AND {_NOT_EXTENSION.format(catalog="pg_class", oid="c.oid")}
  AND (EXISTS (SELECT 1 FROM pg_catalog.aclexplode(c.relacl) g WHERE g.grantee {NE} c.relowner)
       OR EXISTS (SELECT 1 FROM pg_catalog.pg_attribute a
                  WHERE a.attrelid {EQ} c.oid AND a.attacl IS NOT NULL))
ORDER BY 1
"""


async def skipped_objects(conn: Connection, schemas: Sequence[str]) -> list[str]:
    """Objects mizzle does not manage, so introspection does not read them: functions,
    procedures, triggers, domains, composite types, extensions, exclusion constraints,
    partitions, table inheritance, standalone sequences, grants (K8) and foreign keys to
    tables that are not read (K7-2, F10)."""
    rows = await conn.fetch_dicts(_SKIPPED, [list(schemas), MIGRATIONS_TABLE])
    return [str(row["what"]) for row in rows]


_POLICIES = f"""
SELECT p.polrelid AS table_oid, p.polname AS name, p.polcmd::pg_catalog.text AS command,
       p.polpermissive AS permissive,
       ARRAY(SELECT CASE WHEN r {EQ} 0 THEN 'public'
                         ELSE pg_catalog.pg_get_userbyid(r)::pg_catalog.text END
             FROM pg_catalog.unnest(p.polroles) AS r ORDER BY 1) AS roles,
       pg_catalog.pg_get_expr(p.polqual, p.polrelid) AS using,
       pg_catalog.pg_get_expr(p.polwithcheck, p.polrelid) AS with_check
FROM pg_catalog.pg_policy p
WHERE p.polrelid {EQ} ANY($1::pg_catalog.oid[])
ORDER BY p.polrelid, p.polname
"""

# Privileges granted on tables and views, except the owner's own.
_ROLES = f"""
SELECT rolname AS name, rolcanlogin AS login, rolcreatedb AS create_db,
       rolcreaterole AS create_role, rolinherit AS inherit
FROM pg_catalog.pg_roles WHERE rolname {EQ} ANY($1::pg_catalog.text[])
"""
_COMMANDS = {"*": "all", "r": "select", "a": "insert", "w": "update", "d": "delete"}


type _Row = dict[str, object]


def _int(value: object) -> int:
    if not isinstance(value, int):
        raise TypeError(f"expected int from the catalog, got {type(value).__name__}")
    return value


def _opt_str(value: object) -> str | None:
    return None if value is None else str(value)


def _strs(value: object) -> list[str]:
    if not isinstance(value, list):
        raise TypeError(f"expected an array from the catalog, got {type(value).__name__}")
    return [str(v) for v in cast(list[object], value)]


def _collation(row: _Row) -> str | None:
    """The ``COLLATE`` name, or None for the type's own collation. Type and collation mutate
    independently, so this is separate."""
    return _opt_str(row["collation"])


def _column(row: _Row, relation: str) -> ColumnSnap:
    name, sql_type, not_null = str(row["name"]), str(row["type"]), bool(row["not_null"])
    if row["not_null_not_valid"]:
        _not_modelled(f"column {relation}.{name}", "NOT NULL ... NOT VALID")
    default = _opt_str(row["default"])
    serial = next((s for s, base in SERIAL_TYPES.items() if base == sql_type), None)
    # Only a sequence the column owns (what serial creates; its name survives a rename): a
    # shared or hand-made sequence pulled as serial() changed the column on the next
    # generate (C26). Nor a nullable one: serial() is NOT NULL.
    if (
        serial is not None
        and not_null
        and row["owned_sequence"] is not None
        and default is not None
        and _NEXTVAL.fullmatch(default)
    ):
        column = ColumnSnap(name=name, type=serial, not_null=not_null, default=None)
        options = [row[f"identity_{o}"] for o in ("start", "increment", "min", "max", "cache")]
        if row["identity_cycle"] or options != [1, 1, *sequence_defaults(sql_type, 1), 1]:
            _not_modelled(f"column {relation}.{name}", "a sequence with options of its own")
        if (comment := _opt_str(row["comment"])) is not None:
            column["comment"] = comment
        return column
    if row["generated"] in ("s", "v"):  # pg_attrdef holds the expression, not a default
        assert default is not None
        column = ColumnSnap(name=name, type=sql_type, not_null=not_null, default=None)
        column["generated"] = GeneratedSnap(expression=default, stored=row["generated"] == "s")
        if (collation := _collation(row)) is not None:
            column["collation"] = collation
        if (comment := _opt_str(row["comment"])) is not None:
            column["comment"] = comment
        return column
    column = ColumnSnap(
        name=name,
        type=sql_type,
        not_null=not_null,
        default=normalize_default(default, sql_type),
    )
    if (collation := _collation(row)) is not None:
        column["collation"] = collation
    if (comment := _opt_str(row["comment"])) is not None:
        column["comment"] = comment
    if row["identity"] in ("a", "d"):
        increment = _int(row["identity_increment"])
        identity = column["identity"] = IdentitySnap(
            always=row["identity"] == "a", start=_int(row["identity_start"]), increment=increment
        )
        low, high = sequence_defaults(sql_type, increment)
        if (low_value := _int(row["identity_min"])) != low:
            identity["min_value"] = low_value
        if (high_value := _int(row["identity_max"])) != high:
            identity["max_value"] = high_value
        if (cache := _int(row["identity_cache"])) != 1:
            identity["cache"] = cache
        if row["identity_cycle"]:
            identity["cycle"] = True
    return column


def _view_definition(text: str) -> str:
    # pg_get_viewdef: " SELECT id,\n    name\n   FROM t;"
    return text.strip().removesuffix(";")


def _view_options(view: ViewSnap, options: list[str]) -> None:
    """pg_class.reloptions of a view: "security_invoker=true", "check_option=local" (K6)."""
    for option in options:
        name, _, value = option.partition("=")
        on = value.lower() in ("true", "on", "yes", "1", "t", "y")
        if name == "security_invoker" and on:
            view["security_invoker"] = True
        elif name == "security_barrier" and on:
            view["security_barrier"] = True
        elif name == "check_option" and value in ("local", "cascaded"):
            view["check_option"] = "local" if value == "local" else "cascaded"


def _index(row: _Row, relation: str) -> IndexSnap:
    method = str(row["method"])
    index = IndexSnap(
        name=str(row["name"]),
        columns=_strs(row["columns"]),
        unique=bool(row["unique"]),
        where=_opt_str(row["predicate"]),
    )
    opclasses = cast(list[str | None], row["opclasses"])
    orders = [_key_order(int(o)) for o in _strs(row["key_options"])]
    collations = cast(list[str | None], row["collations"])
    if row["has_include"]:
        _not_modelled(f"index {index['name']}", "INCLUDE")
    parameters = cast(list[str | None], row["opclass_options"])
    if (
        row["has_expressions"]
        or any(orders)
        or any(collations)
        or any(parameters)
        or any('"' in op for op in opclasses if op)
    ):
        # The key list as SQL: the only form that carries DESC, NULLS, COLLATE (C25),
        # operator class parameters and an operator class whose name needs quotes.
        index["columns"] = []
        keys = _strs(row["keys"])
        index["expression"] = ", ".join(
            k
            + (f" COLLATE {quote_collation(coll)}" if coll else "")
            + (f" {op}{_opclass_options(params)}" if op else "")
            + order
            for k, op, params, coll, order in zip(
                keys, opclasses, parameters, collations, orders, strict=True
            )
        )
    elif any(opclasses):
        index["opclasses"] = opclasses
    if method != "btree":
        index["method"] = method
    if bool(row["nulls_not_distinct"]):
        index["nulls_not_distinct"] = True
    if options := _strs(row["options"]):
        index["options"] = dict(o.split("=", 1) for o in options)
    if not row["valid"]:
        building = bool(row["building"])
        log.warning(
            "mizzle: index %s on %s is INVALID: %s",
            index["name"],
            relation,
            "another session is building it now"
            if building
            else "CREATE INDEX CONCURRENTLY failed, so queries do not use it and a unique one "
            "does not guarantee uniqueness; drop it and create it again",
        )
        # For diff only, not part of a schema: no snapshot is written with it.
        cast(dict[str, object], cast(object, index))["invalid"] = (
            "building" if building else "failed"
        )
    return index


def _opclass_options(options: str | None) -> str:
    """``["siglen=32"]`` -> ``(siglen='32')``."""
    if options is None:
        return ""
    pairs = (str(o).partition("=") for o in cast(list[object], json.loads(options)))
    return f"({', '.join(f'{name}={literal(value)}' for name, _, value in pairs)})"


def _key_order(option: int) -> str:
    """An index key's sort order from ``pg_index.indoption`` (DESC: 1, NULLS FIRST: 2),
    written only where it is not the default."""
    descending, nulls_first = bool(option & 1), bool(option & 2)
    if descending:
        return " DESC" if nulls_first else " DESC NULLS LAST"
    return " NULLS FIRST" if nulls_first else ""


def _not_modelled(what: str, option: str) -> None:
    log.warning(
        "mizzle: %s uses %s, which mizzle does not model; a schema built from this one "
        "creates it without it",
        what,
        option,
    )


def _check_expression(definition: str) -> str:
    # pg_get_constraintdef: "CHECK ((title <> ''::text))" -> "(title <> ''::text)"
    # NO INHERIT and NOT ENFORCED are not modelled: kept in the text they made the next
    # migrate fail (C26, F14).
    expr = definition.removeprefix("CHECK ").removesuffix(" NOT ENFORCED")
    expr = expr.removesuffix(" NOT VALID").removesuffix(" NO INHERIT")
    return expr[1:-1] if expr.startswith("(") and expr.endswith(")") else expr


async def _server_version_num(conn: Connection) -> int:
    [row] = await conn.fetch_dicts("SHOW server_version_num", [])
    return int(str(row["server_version_num"]))


# pg_index.indnullsnotdistinct exists from PostgreSQL 15; on 14 every index reads as
# distinct, so the column is replaced with a literal false. pg_constraint.conenforced
# exists from 18; before it every constraint is enforced. pg_constraint.confdelsetcols
# (ON DELETE SET NULL (col, ...)) exists from 15.
def _constraints_query(version: int) -> str:
    query = _CONSTRAINTS
    if version < 180000:
        query = query.replace("con.conenforced AS enforced", "true AS enforced")
        query = query.replace("con.conperiod AS period", "false AS period")
    if version < 150000:
        query = query.replace("AND i.indnullsnotdistinct", "AND false")
        query = query.replace("con.confdelsetcols IS NOT NULL", "false")
    return query


def _indexes_query(version: int) -> str:
    if version >= 150000:
        return _INDEXES
    return _INDEXES.replace(
        "i.indnullsnotdistinct AS nulls_not_distinct", "false AS nulls_not_distinct"
    )


async def introspect(
    conn: Connection,
    schemas: Sequence[str] = (DEFAULT_SCHEMA,),
    roles: Sequence[str] = (),
    *,
    references: Sequence[str] | None = None,
) -> Snapshot:
    """The database's schema, read in UTC: the server prints a timestamptz constant (a
    default, a check) in the session TimeZone, and a schema writes it in UTC (Q4-15).
    ``references``: the schemas a foreign key may point into (default: ``schemas``)."""
    for schema in schemas:
        check_schema_name(schema)
    try:
        async with conn.transaction():  # rolled back, and the SET LOCAL with it
            reads, prints = await _pin_settings(conn)
            await conn.execute(prints, [])
            snapshot = await _introspect(conn, schemas, roles, references)
            await conn.execute(reads, [])
            # As normalize_snapshot: it may read a view's query again.
            await conn.execute("SET LOCAL lock_timeout = '2s'", [])
            version = await _server_version_num(conn)
            await _settle_array_casts(snapshot, _reader(conn, prints), version)
            rows = await conn.fetch_dicts(_SERVER_KEYWORDS, [])
            _requote_types(snapshot, frozenset(str(r["word"]) for r in rows))
            raise _Undo(snapshot)
    except _Undo as undo:
        return cast(Snapshot, undo.args[0])


# A schema on the search path that holds extensions and no tables or enums stays on it: the
# names of an extension (vector(3), gin_trgm_ops) are written without their schema.
_PATHS = f"""
SELECT pg_catalog.concat_ws(', ', 'pg_catalog, public',
         CASE WHEN p.path {NE} '' THEN p.path END) AS reads,
       pg_catalog.concat_ws(', ', 'public', (
         SELECT pg_catalog.string_agg(
           pg_catalog.quote_ident(n.nspname::pg_catalog.text), ', ' ORDER BY s.ord)
         FROM pg_catalog.unnest(pg_catalog.current_schemas(false)) WITH ORDINALITY s(name, ord)
         JOIN pg_catalog.pg_namespace n ON n.nspname {EQ} s.name AND n.nspname {NE} 'public'
         WHERE EXISTS (SELECT 1 FROM pg_catalog.pg_extension e WHERE e.extnamespace {EQ} n.oid)
           AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_class c WHERE c.relnamespace {EQ} n.oid
             AND c.relkind {_chars("r", "p", "v", "m", "f")}
             AND {_NOT_EXTENSION.format(catalog="pg_class", oid="c.oid")})
           AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_type t WHERE t.typnamespace {EQ} n.oid
             AND t.typtype {_chars("e", "d")}
             AND {_NOT_EXTENSION.format(catalog="pg_type", oid="t.oid")}))) AS prints
FROM (SELECT pg_catalog.current_setting('search_path') AS path) p
"""


async def _pin_settings(conn: Connection) -> tuple[str, str]:
    """Set, for this transaction, what an expression means and how it is printed. Returns two
    statements: one sets the search path to read SQL (a bare name is public's, else what the
    role's own path finds); the other sets how the server prints it, with the schema of every
    name outside ``public`` whatever the role's path is."""
    await conn.execute("SET LOCAL TimeZone = 'UTC'", [])
    # Printed '...' strings keep their backslashes as written (K8-3).
    await conn.execute("SET LOCAL standard_conforming_strings = on", [])
    await conn.execute("SET LOCAL quote_all_identifiers = off", [])  # nor all names
    [row] = await conn.fetch_dicts(_PATHS, [])

    def put(settings: dict[str, str]) -> str:
        calls = (
            f"pg_catalog.set_config({literal(k)}, {literal(v)}, true)" for k, v in settings.items()
        )
        return f"SELECT {', '.join(calls)}"

    return (
        put({"search_path": str(row["reads"])}),
        put({"search_path": str(row["prints"]), **PRINTED}),
    )


_SERVER_KEYWORDS = f"SELECT word FROM pg_catalog.pg_get_keywords() WHERE catcode {NE} 'U'"


def _requote_types(snapshot: Snapshot, server_keywords: frozenset[str]) -> None:
    """Type names quoted as the schema quotes them, whatever the server's version (K4-22)."""
    relations = [*snapshot["tables"].values(), *snapshot.get("views", {}).values()]
    for column in (c for r in relations for c in r["columns"].values()):
        column["type"] = requote_type(column["type"], server_keywords)
        if (default := column["default"]) is not None:  # K4-29
            column["default"] = requote_casts(default, server_keywords)


def _table_expressions(table: TableSnap, change: Callable[[str], str]) -> None:
    """``change`` every expression of a table."""
    for column in table["columns"].values():
        if column["default"] is not None:
            column["default"] = change(column["default"])
        if (generated := column.get("generated")) is not None:
            generated["expression"] = change(generated["expression"])
    for check in table["checks"].values():
        check["expression"] = change(check["expression"])
    for policy in table.get("policies", {}).values():
        if policy["using"] is not None:
            policy["using"] = change(policy["using"])
        if policy["with_check"] is not None:
            policy["with_check"] = change(policy["with_check"])
    _index_expressions(table["indexes"], change)


def _index_expressions(indexes: dict[str, IndexSnap], change: Callable[[str], str]) -> None:
    for index in indexes.values():
        if index["where"] is not None:
            index["where"] = change(index["where"])
        if "expression" in index:
            index["expression"] = change(index["expression"])


async def _settle_array_casts(snapshot: Snapshot, read_back: _ReadBack, version: int) -> None:
    """The same text for ``varchar IN (...)`` as declared, as pulled, and after a dump and
    restore (``spread_array_casts``). Where the text does not show whether the elements are
    arrays, PostgreSQL reads and prints it once more: from then on its text stays the same.
    Without temporary tables that text is kept as it is."""
    from mizzle.kit.sqltext import (  # mizzle.kit imports the dialects
        has_array_cast,
        spread_array_casts,
    )

    left: set[str] = set()  # the relations with such a text

    def spread(name: str, text: str) -> str:
        text = spread_array_casts(text)
        if has_array_cast(text):
            left.add(name)
        return text

    views = snapshot.get("views", {})
    for name, table in snapshot["tables"].items():
        _table_expressions(table, partial(spread, name))
    for name, view in views.items():
        view["definition"] = spread(name, view["definition"])
        _index_expressions(view.get("indexes", {}), partial(spread, name))
    if left:  # the same objects, changed in place
        again = empty_snapshot("postgresql")
        again["tables"] = {k: t for k, t in snapshot["tables"].items() if k in left}
        again["views"] = {k: v for k, v in views.items() if k in left}
        await _normalize(again, read_back, version)


async def _introspect(
    conn: Connection,
    schemas: Sequence[str],
    roles: Sequence[str],
    references: Sequence[str] | None = None,
) -> Snapshot:
    snapshot = empty_snapshot("postgresql")
    version = await _server_version_num(conn)
    schema_list = list(schemas)
    tables = await conn.fetch_dicts(_TABLES, [schema_list, MIGRATIONS_TABLE])
    by_oid: dict[int, TableSnap] = {}
    for t in tables:
        schema, name = str(t["schema"]), str(t["name"])
        snap = TableSnap(
            schema=schema,
            name=name,
            columns={},
            primary_key=None,
            uniques={},
            checks={},
            foreign_keys={},
            indexes={},
        )
        if t["rls"] or t["rls_force"]:
            snap["rls"] = RlsSnap(enabled=bool(t["rls"]), force=bool(t["rls_force"]))
        if (comment := _opt_str(t["comment"])) is not None:
            snap["comment"] = comment
        if str(t["persistence"]) == "u":
            snap["unlogged"] = True
        if options := [
            *_strs(t["options"]),
            *(f"toast.{o}" for o in _strs(t["toast_options"])),
        ]:
            snap["options"] = dict(o.split("=", 1) for o in options)
        by_oid[_int(t["oid"])] = snap
        snapshot["tables"][key(schema, name)] = snap
        _add_schema(snapshot, schema)

    oids = list(by_oid)
    for row in await conn.fetch_dicts(_COLUMNS, [oids]):
        table = by_oid[_int(row["table_oid"])]
        column = _column(row, table["name"])
        table["columns"][column["name"]] = column

    targets = schema_list if references is None else list(references)
    for row in await conn.fetch_dicts(_constraints_query(version), [oids, targets]):
        table = by_oid[_int(row["table_oid"])]
        name, columns = str(row["name"]), _strs(row["columns"])
        if row["kind"] in ("p", "u"):
            what = f"{'primary key' if row['kind'] == 'p' else 'unique constraint'} {name}"
            if row["has_include"]:
                _not_modelled(what, "INCLUDE")
            if row["period"]:
                _not_modelled(what, "WITHOUT OVERLAPS")
        match row["kind"]:
            case "p":
                pk = PrimaryKeySnap(name=name, columns=columns)
                if row["deferrable"]:
                    pk["deferrable"] = True
                if row["initially_deferred"]:
                    pk["initially_deferred"] = True
                table["primary_key"] = pk
            case "u":
                unique = UniqueSnap(name=name, columns=columns)
                if row["nulls_not_distinct"]:
                    unique["nulls_not_distinct"] = True
                if row["deferrable"]:
                    unique["deferrable"] = True
                if row["initially_deferred"]:
                    unique["initially_deferred"] = True
                table["uniques"][name] = unique
            case "c":
                definition = str(row["definition"])
                if " NO INHERIT" in definition:
                    _not_modelled(f"check {name}", "NO INHERIT")
                if not row["enforced"]:  # (F14)
                    _not_modelled(f"check {name}", "NOT ENFORCED")
                expression = _check_expression(definition)
                check = CheckSnap(name=name, expression=expression)
                if not row["validated"] and row["enforced"]:  # NOT ENFORCED reads unvalidated
                    check["not_valid"] = True
                table["checks"][name] = check
            case "f":
                fk = ForeignKeySnap(
                    name=name,
                    columns=columns,
                    ref_schema=str(row["ref_schema"]),
                    ref_table=str(row["ref_table"]),
                    ref_columns=_strs(row["ref_columns"]),
                    on_delete=_ACTIONS[str(row["on_delete"])],
                    on_update=_ACTIONS[str(row["on_update"])],
                )
                if row["deferrable"]:
                    fk["deferrable"] = True
                if row["initially_deferred"]:
                    fk["initially_deferred"] = True
                if not row["enforced"]:  # (F14)
                    _not_modelled(f"foreign key {name}", "NOT ENFORCED")
                elif not row["validated"]:  # NOT ENFORCED reads unvalidated
                    fk["not_valid"] = True
                if row["period"]:
                    _not_modelled(f"foreign key {name}", "PERIOD")
                if " MATCH FULL" in str(row["definition"]):
                    _not_modelled(f"foreign key {name}", "MATCH FULL")
                if row["delete_set_columns"]:  # it would set every FK column (M1)
                    action = "SET NULL" if row["on_delete"] == "n" else "SET DEFAULT"
                    _not_modelled(f"foreign key {name}", f"ON DELETE {action} (columns)")
                table["foreign_keys"][name] = fk
            case _:
                pass

    for row in await conn.fetch_dicts(_indexes_query(version), [oids]):
        table = by_oid[_int(row["table_oid"])]
        index = _index(row, table["name"])
        table["indexes"][index["name"]] = index

    for row in await conn.fetch_dicts(_POLICIES, [oids]):
        table = by_oid[_int(row["table_oid"])]
        policy = PolicySnap(
            name=str(row["name"]),
            command=_COMMANDS[str(row["command"])],
            permissive=bool(row["permissive"]),
            roles=_strs(row["roles"]),
            using=_opt_str(row["using"]),
            with_check=_opt_str(row["with_check"]),
        )
        table.setdefault("policies", {})[policy["name"]] = policy

    await _introspect_objects(conn, schema_list, snapshot, roles, version)

    for row in await conn.fetch_dicts(_ENUMS, [schema_list]):
        schema, name = str(row["schema"]), str(row["name"])
        enum = EnumSnap(schema=schema, name=name, values=_strs(row["values"]))
        snapshot["enums"][key(schema, name)] = enum
        _add_schema(snapshot, schema)

    return snapshot


def _add_schema(snapshot: Snapshot, schema: str) -> None:
    if schema != DEFAULT_SCHEMA and schema not in snapshot["schemas"]:
        snapshot["schemas"].append(schema)


async def _introspect_objects(
    conn: Connection, schemas: list[str], snapshot: Snapshot, roles: Sequence[str], version: int
) -> None:
    """Views and roles."""
    views: dict[int, ViewSnap] = {}
    for row in await conn.fetch_dicts(_VIEWS, [schemas]):
        schema, name = str(row["schema"]), str(row["name"])
        view = ViewSnap(
            schema=schema,
            name=name,
            definition=_view_definition(str(row["definition"])),
            materialized=bool(row["materialized"]),
            columns={},
        )
        _view_options(view, _strs(row["options"]))
        if view["materialized"] and (options := _strs(row["options"])):
            _not_modelled(f"materialized view {name}", f"WITH ({', '.join(options)})")
        if row["comment"] is not None:
            _not_modelled(f"view {name}", "a comment")
        views[_int(row["oid"])] = view
        snapshot.setdefault("views", {})[key(schema, name)] = view
        _add_schema(snapshot, schema)
    if views:
        for row in await conn.fetch_dicts(_COLUMNS, [list(views)]):
            view = views[_int(row["table_oid"])]
            column = _column(row, view["name"])
            if "comment" in column:
                _not_modelled(f"column {view['name']}.{column['name']}", "a comment on a view")
            view["columns"][column["name"]] = column
        for row in await conn.fetch_dicts(_indexes_query(version), [list(views)]):
            view = views[_int(row["table_oid"])]
            index = _index(row, view["name"])
            view.setdefault("indexes", {})[index["name"]] = index

    # Only the named roles: the others belong to the server (and other databases), and a
    # pulled baseline must never contain them, or the next generate would drop them.
    for row in await conn.fetch_dicts(_ROLES, [list(roles)]) if roles else []:
        name = str(row["name"])
        snapshot.setdefault("roles", {})[name] = RoleSnap(
            name=name,
            login=bool(row["login"]),
            create_db=bool(row["create_db"]),
            create_role=bool(row["create_role"]),
            inherit=bool(row["inherit"]),
        )


type _Types = set[tuple[str, str | None]]


def _columns_sql(table: TableSnap, missing: _Types) -> str:
    """The declared columns, for a temporary table to create an expression on. With their
    collation: an expression key on a collated column prints its COLLATE (M1). Without the
    ones of a type the database does not have yet, so a new enum column leaves the other
    expressions comparable (M7)."""
    return ", ".join(
        f"{quote(c['name'])} {SERIAL_TYPES.get(c['type'], c['type'])}"
        + (f" COLLATE {quote_collation(collation)}" if (collation := c.get("collation")) else "")
        for c in table["columns"].values()
        if (c["type"], c.get("collation")) not in missing
    )


async def _normalize_indexes(
    snapshot: Snapshot, read_back: _ReadBack, version: int, missing: _Types
) -> None:
    """Operator classes (naming the default one is the same as naming none) and expression
    keys as the database prints them, from the index made on a temporary table. Keys that
    are plain columns (``a ASC``, ``(a)``) become the plain columns they are there."""
    # A materialized view's columns are those of its query (M2).
    relations = [
        (table["schema"], table["name"], table["indexes"], f"({_columns_sql(table, missing)})")
        for table in snapshot["tables"].values()
    ]
    relations += [
        (view["schema"], view["name"], view["indexes"], f"AS {view['definition']} WITH NO DATA")
        for view in snapshot.get("views", {}).values()
        if "indexes" in view
    ]
    from mizzle.kit.sqltext import rename_table  # mizzle.kit imports the dialects

    widen = await _opclass_path(read_back)
    for schema, relation, indexes, body in relations:
        for index in indexes.values():
            if "opclasses" not in index and "expression" not in index and index["where"] is None:
                continue
            row = None
            names = _names_for(relation, index.get("expression"), index["where"])
            for name, path in [(n, p) for p in dict.fromkeys(("", widen)) for n in names]:
                temp_index = copy.copy(index)
                temp_index["name"] = f"{_NORM}_index"  # not the table's name
                if "expression" in temp_index:
                    keys = rename_table(temp_index["expression"], schema, relation, name)
                    temp_index["expression"] = keys
                if (where := temp_index["where"]) is not None:
                    temp_index["where"] = rename_table(where, schema, relation, name)
                rel = f"pg_catalog.to_regclass({literal(f'pg_temp.{quote(name)}')})"
                row = row or await read_back(
                    [
                        f"CREATE TEMP TABLE {quote(name)} {body}",
                        path,
                        create_index("pg_temp", name, temp_index),
                    ],
                    _indexes_query(version).replace(
                        "ANY($1::pg_catalog.oid[])", f"ANY(ARRAY[{rel}::pg_catalog.oid])"
                    ),
                )
            if row is None:
                continue
            printed = _index(row, relation)
            index.pop("opclasses", None)
            index.pop("expression", None)
            if "opclasses" in printed:
                index["opclasses"] = printed["opclasses"]
            if "expression" in printed:
                index["expression"] = printed["expression"]
            index["columns"] = printed["columns"]
            index["where"] = printed["where"]  # as the database prints it (C24)


async def _opclass_path(read_back: _ReadBack) -> str:
    """A statement that adds the schemas of operator classes the search path does not find;
    "" when it finds them all. A snapshot an older mizzle pulled names such an operator class
    without its schema."""
    row = await read_back(
        [],
        "SELECT ARRAY(SELECT DISTINCT pg_catalog.quote_ident(n.nspname::pg_catalog.text) "
        "FROM pg_catalog.pg_opclass oc JOIN pg_catalog.pg_namespace n "
        f"ON n.oid {EQ} oc.opcnamespace "
        "WHERE NOT pg_catalog.pg_opclass_is_visible(oc.oid) ORDER BY 1) AS more",
    )
    if row is None or not (more := _strs(row["more"])):
        return ""
    return (
        "SELECT pg_catalog.set_config('search_path', pg_catalog.concat("
        f"pg_catalog.current_setting('search_path'), {literal(', ' + ', '.join(more))}), true)"
    )


class _ReadBack(Protocol):
    async def __call__(self, statements: list[str], query: str, /) -> _Row | None: ...


def _reader(conn: Connection, prints: str) -> _ReadBack:
    """Runs statements in a savepoint, reads one row with the settings ``prints`` makes, and
    undoes it all; None when one fails."""

    async def read_back(statements: list[str], query: str, /) -> _Row | None:
        try:
            async with conn.transaction():
                for statement in filter(None, [*statements, prints]):
                    await conn.execute(statement, [])
                rows = await conn.fetch_dicts(query, [])
                raise _Undo(rows[0] if rows else None)
        except _Undo as undo:
            return cast(_Row | None, undo.args[0])
        except DatabaseError:
            return None

    return read_back


class _Undo(Exception):
    """Rolls back a savepoint whose work was only needed to read something."""


_NORM = "__mizzle_norm"


def _mentions(expression: str, column: str) -> bool:
    """Whether an expression names ``column`` (quoted, or as a plain identifier)."""
    if f'"{column}"' in expression:
        return True
    plain = re.escape(column)
    return re.search(rf"(?<![\w$\"]){plain}(?![\w$\"])", expression, re.IGNORECASE) is not None


def _names_for(relation: str, *texts: str | None) -> list[str]:
    """The names a temporary table needs for expressions on ``relation`` to work on it: also
    the relation's own when one names it (``t.a > 0``; pg_temp is searched first)."""
    own = any(text is not None and _mentions(text, relation) for text in texts)
    return [_NORM, relation] if own else [_NORM]


async def _normalize_types(snapshot: Snapshot, read_back: _ReadBack, *, temp: bool) -> _Types:
    """Column types as format_type() prints them, from a temporary table with a column of
    each declared type: ``decimal(10,2)``, ``float(24)``, ``int[3]`` or ``public.int4`` (a
    domain) all have spellings no rule here guessed right (K7-6, K7-7). Their collation with
    them: none when it is the type's own (M5). A type the database does not have yet (an
    enum this migration makes) keeps its offline spelling; those are returned.

    Without ``temp`` the catalog resolves the names alone, so a type with a size keeps its
    spelling (but float(24), which is real)."""
    printed: dict[tuple[str, str | None], _Row | None] = {}
    for table in snapshot["tables"].values():
        for column in table["columns"].values():
            written, collation = column["type"], column.get("collation")
            if written in SERIAL_TYPES:
                continue
            collate = None if collation is None else quote_collation(collation)
            if (written, collation) not in printed:
                if temp:
                    create = [
                        f"CREATE TEMP TABLE {quote(_NORM)} "
                        f"(c {written}{f' COLLATE {collate}' if collate else ''})"
                    ]
                    source = (
                        "pg_catalog.format_type(a.atttypid, a.atttypmod) AS t",
                        f"pg_catalog.pg_attribute a JOIN pg_catalog.pg_type t "
                        f"ON t.oid {EQ} a.atttypid",
                        "a.attcollation",
                        f"a.attrelid {EQ} pg_catalog.to_regclass('pg_temp.{quote(_NORM)}') "
                        f"AND a.attname {EQ} 'c'",
                    )
                else:
                    # Looked up before the search path is the one to print with.
                    found = {
                        "type": f"pg_catalog.to_regtype({literal(written)})",
                        "collation": f"pg_catalog.to_regcollation({literal(collate or '')})",
                    }
                    create = [
                        f"SELECT pg_catalog.set_config('mizzle.{k}', coalesce("
                        f"{f}::pg_catalog.oid::pg_catalog.text, '0'), true)"
                        for k, f in found.items()
                        if k == "type" or collate is not None
                    ]
                    source = (
                        "pg_catalog.format_type(t.oid, NULL) AS t",
                        "pg_catalog.pg_type t",
                        "t.typcollation"
                        if collate is None
                        else "pg_catalog.current_setting('mizzle.collation')::pg_catalog.oid",
                        f"t.oid {EQ} pg_catalog.current_setting('mizzle.type')::pg_catalog.oid",
                    )
                fields, relation, oid, where = source
                printed[written, collation] = await read_back(
                    create,
                    f"SELECT {fields}, CASE WHEN c.oid IS NOT NULL THEN {_COLLATION} END "
                    f"AS collation FROM {relation} LEFT JOIN pg_catalog.pg_collation c "
                    f"ON c.oid {EQ} {oid} AND c.oid {NE} t.typcollation "
                    f"LEFT JOIN pg_catalog.pg_namespace cn ON cn.oid {EQ} c.collnamespace "
                    f"WHERE {where}",
                )
            if (row := printed[written, collation]) is None:
                continue
            if temp or "(" not in written or written.startswith("float"):
                column["type"] = str(row["t"])
                if not temp and "bpchar" in written:  # printed as character, which is one wide
                    column["type"] = column["type"].replace("character", "bpchar")
            column.pop("collation", None)
            if (own := _collation(row)) is not None:
                column["collation"] = own
    return {k for k, row in printed.items() if row is None}


async def _normalize_column_expressions(snapshot: Snapshot, read_back: _ReadBack) -> None:
    """Defaults and generated expressions as the database prints them, from a temporary
    table holding that column. Compared as written, ``1e-7`` never matched ``0.0000001``
    nor ``'1 day 5 seconds'::interval`` its printed form, so push repeated them forever and
    doctor reported drift right after migrate (C24)."""
    from mizzle.kit.sqltext import rename_table  # mizzle.kit imports the dialects

    for table in snapshot["tables"].values():
        plain = {
            name: f"{quote(name)} {SERIAL_TYPES.get(c['type'], c['type'])}"
            for name, c in table["columns"].items()
        }
        for name, column in table["columns"].items():
            generated, default = column.get("generated"), column["default"]
            if generated is not None:
                extra = ""  # it can name the table: below
            elif default is not None:
                extra = f" DEFAULT {default_sql(default)}"
            else:
                continue
            # Only the columns it can use (K4): one of a type made later (a new enum) failed
            # the whole table, so every other expression kept its text and showed as drift.
            used = {
                n: sql
                for n, sql in plain.items()
                if n == name or (generated is not None and _mentions(generated["expression"], n))
            }
            row = None
            for temp in _names_for(table["name"], generated and generated["expression"]):
                if generated is not None:
                    text = generated["expression"]
                    text = rename_table(text, table["schema"], table["name"], temp)
                    extra = f" GENERATED ALWAYS AS ({text}) STORED"
                columns = ", ".join(sql + (extra if n == name else "") for n, sql in used.items())
                rel = f"pg_catalog.to_regclass({literal(f'pg_temp.{quote(temp)}')})"
                row = row or await read_back(
                    [f"CREATE TEMP TABLE {quote(temp)} ({columns})"],
                    "SELECT pg_catalog.pg_get_expr(d.adbin, d.adrelid) AS e "
                    "FROM pg_catalog.pg_attribute a LEFT JOIN pg_catalog.pg_attrdef d "
                    f"ON a.attrelid {EQ} d.adrelid AND a.attnum {EQ} d.adnum "
                    f"WHERE a.attrelid {EQ} {rel} AND a.attname {EQ} {literal(name)}",
                )
            if row is None:
                continue  # cannot be created here (a type or sequence made later): as is
            if generated is not None:
                generated["expression"] = str(row["e"])
            else:  # as introspect; DEFAULT NULL is stored as no default at all (L2)
                column["default"] = normalize_default(_opt_str(row["e"]), column["type"])


async def can_normalize(conn: Connection) -> bool:
    """Whether ``normalize_snapshot`` can work here: it needs temporary tables, which a role
    without the TEMP privilege or a read-only connection cannot make (M6)."""
    try:
        async with conn.transaction():
            await conn.execute(f"CREATE TEMP TABLE {quote(_NORM)} (c pg_catalog.int4)", [])
            raise _Undo
    except _Undo:
        return True
    except DatabaseError as exc:
        if exc.sqlstate in ("42501", "25006"):  # insufficient privilege, read only
            return False
        raise


async def normalize_snapshot(
    conn: Connection, snapshot: Snapshot, *, temp: bool = True
) -> Snapshot:
    """Let the server print view queries, policy expressions, checks and defaults, by
    creating each as a temporary object and reading it back.

    Everything runs in a transaction that is rolled back. An object that cannot be created
    against the current database (on a new table, using a new column...) keeps its text:
    it differs from the database anyway, so it is created or replaced.

    The result is to compare with only: the text is printed for the tables as they are now,
    and means something else after a type change (``diff(written=...)``, M1).

    ``temp=False`` where ``can_normalize`` says no: only what the catalog alone answers."""
    out = copy.deepcopy(snapshot)
    version = await _server_version_num(conn)

    try:
        async with conn.transaction():
            reads, prints = await _pin_settings(conn)  # as introspect reads
            await conn.execute(reads, [])
            read_back = _reader(conn, prints)
            # A view takes ACCESS SHARE on its tables: never wait long behind a migration
            # holding it (what times out keeps its text, K8-1).
            await conn.execute("SET LOCAL lock_timeout = '2s'", [])
            if temp:
                await _normalize(out, read_back, version)
                await _settle_array_casts(out, read_back, version)
            else:
                await _normalize_types(out, read_back, temp=False)
                for table in out["tables"].values():
                    for column in table["columns"].values():
                        if (column["default"] or "").upper() == "NULL":  # (L2)
                            column["default"] = None
                await _settle_array_casts(out, read_back, version)
            rows = await conn.fetch_dicts(_SERVER_KEYWORDS, [])  # as introspect prints them
            _requote_types(out, frozenset(str(r["word"]) for r in rows))
            raise _Undo
    except _Undo:
        pass
    return out


async def _on_table(
    table: TableSnap,
    columns: str,
    statements: Callable[[str], list[str]],
    query: Callable[[str], str],
    texts: Sequence[str],
    read_back: _ReadBack,
) -> _Row | None:
    """Create objects (a policy, checks) on a table like ``table`` and read them back.

    First on a temporary table with the declared ``columns`` (not a copy of the real table:
    that has no new column, nor the table's new name, M7), then on one under the table's own
    name (pg_temp is searched first, so ``refs.t`` works, K7-3). An expression
    naming the table with its schema (``app.items.owner``) or its row type (``mine(items)``)
    only works on the table itself (K9-1): there, in the savepoint, and only when its ACCESS
    EXCLUSIVE lock is free right now (waiting for it queued every reader behind it, K8-1).
    Otherwise the text is kept."""
    real = qualified(table["schema"], table["name"])
    for name in (_NORM, table["name"]):
        target = f"pg_temp.{quote(name)}"
        row = await read_back(
            [f"CREATE TEMP TABLE {quote(name)} ({columns})", *statements(target)],
            query(f"pg_catalog.to_regclass({literal(target)})"),
        )
        if row is not None:
            return row
    if not any(_mentions(text, table["name"]) for text in texts):
        return None  # it fails there too (a column made later...): no lock for nothing
    return await read_back(
        [f"LOCK TABLE {real} IN ACCESS EXCLUSIVE MODE NOWAIT", *statements(real)],
        query(f"{literal(real)}{REGCLASS}"),
    )


async def _normalize_policies(table: TableSnap, columns: str, read_back: _ReadBack) -> None:
    for policy in table.get("policies", {}).values():
        body = f" FOR {policy['command'].upper()}"
        if policy["using"] is not None:
            body += f" USING ({policy['using']})"
        if policy["with_check"] is not None:
            body += f" WITH CHECK ({policy['with_check']})"

        def create(target: str, body: str = body) -> list[str]:
            return [f"CREATE POLICY {quote(_NORM)} ON {target}{body}"]

        def query(rel: str) -> str:
            return (
                "SELECT pg_catalog.pg_get_expr(polqual, polrelid) AS using, "
                "pg_catalog.pg_get_expr(polwithcheck, polrelid) AS with_check "
                f"FROM pg_catalog.pg_policy WHERE polrelid {EQ} {rel} "
                f"AND polname {EQ} {literal(_NORM)}"
            )

        texts = [t for t in (policy["using"], policy["with_check"]) if t is not None]
        row = await _on_table(table, columns, create, query, texts, read_back)
        if row is not None:
            policy["using"], policy["with_check"] = (
                _opt_str(row["using"]),
                _opt_str(row["with_check"]),
            )


async def _normalize_checks(
    table: TableSnap, columns: str, checks: dict[str, CheckSnap], read_back: _ReadBack
) -> None:
    """CHECK expressions as PostgreSQL prints them.

    A CHECK written by hand (``status <> ''``) reads back as ``(status <> ''::text)``.
    Without this ``generate`` after ``pull`` (or a hand-written constraint) drops and
    re-adds it forever. All the table's checks are created in one savepoint, then read
    back together, under names of their own (the real table has the real ones), NOT VALID
    so no row is scanned (it prints the same). When one of them fails (it needs what the
    migration makes), each on its own (M7).
    """
    if not checks:
        return
    names = {f"{_NORM}{i}": name for i, name in enumerate(checks)}

    def create(target: str) -> list[str]:
        return [
            f"ALTER TABLE {target} ADD CONSTRAINT {quote(norm)} "
            f"CHECK ({checks[name]['expression']}) NOT VALID"
            for norm, name in names.items()
        ]

    listed = f"ARRAY[{', '.join(map(literal, names))}]::pg_catalog.name[]"

    def query(rel: str) -> str:
        ours = f"c.conrelid {EQ} {rel} AND c.conname {EQ} ANY ({listed})"
        return (
            "SELECT "
            "ARRAY(SELECT c.conname::pg_catalog.text FROM pg_catalog.pg_constraint c "
            f"WHERE {ours} ORDER BY c.conname) AS check_names, "
            "ARRAY(SELECT pg_catalog.pg_get_constraintdef(c.oid) FROM pg_catalog.pg_constraint c "
            f"WHERE {ours} ORDER BY c.conname) AS check_defs"
        )

    texts = [c["expression"] for c in checks.values()]
    row = await _on_table(table, columns, create, query, texts, read_back)
    if row is None:
        for name, check in checks.items() if len(checks) > 1 else ():
            await _normalize_checks(table, columns, {name: check}, read_back)
        return
    for norm, definition in zip(_strs(row["check_names"]), _strs(row["check_defs"]), strict=True):
        checks[names[norm]]["expression"] = _check_expression(definition)


async def _gained(snapshot: Snapshot, view: ViewSnap, name: str, read_back: _ReadBack) -> bool:
    """Whether a ``SELECT *`` returns column ``name`` once the relation that declares it has
    it (this migration adds it), so the view is not wrong (M4)."""
    from mizzle.kit.sqltext import selects_star  # mizzle.kit imports the dialects

    if not selects_star(view["definition"]):
        return False
    for other in [*snapshot["tables"].values(), *snapshot.get("views", {}).values()]:
        if other is view or name not in other["columns"]:
            continue
        if not _mentions(view["definition"], other["name"]):
            continue
        relation = literal(f"{quote(other['schema'])}.{quote(other['name'])}")
        row = await read_back(
            [],
            "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_attribute WHERE attrelid "
            f"{EQ} pg_catalog.to_regclass({relation}) AND attname {EQ} {literal(name)} "
            "AND NOT attisdropped) AS found",
        )
        if row is not None and not row["found"]:
            return True
    return False


async def _normalize(snapshot: Snapshot, read_back: _ReadBack, version: int) -> None:
    norm = f"pg_temp.{quote(_NORM)}"
    # Looked up when each query runs (a missing object reads as NULL, never as text).
    rel = f"pg_catalog.to_regclass('{norm}')"
    for view in snapshot.get("views", {}).values():
        create = f"CREATE TEMP VIEW {quote(_NORM)} AS {view['definition']}"
        row = await read_back(
            [create],
            f"SELECT pg_catalog.pg_get_viewdef({rel}) AS d, ARRAY(SELECT attname::pg_catalog.text "
            f"FROM pg_catalog.pg_attribute WHERE attrelid {EQ} {rel} AND attnum {_GT} 0 "
            "ORDER BY attnum) AS columns",
        )
        if row is None or row["d"] is None:
            continue
        if absent := [c for c in view["columns"] if c not in _strs(row["columns"])]:
            if all([await _gained(snapshot, view, c, read_back) for c in absent]):
                continue  # the text as written differs from the database's: made again
            raise SchemaError(
                f"view {view['name']!r} declares columns {absent} that its query does not "
                f"return (it returns {_strs(row['columns'])})"
            )
        view["definition"] = _view_definition(str(row["d"]))

    missing = await _normalize_types(snapshot, read_back, temp=True)
    await _normalize_indexes(snapshot, read_back, version, missing)
    await _normalize_column_expressions(snapshot, read_back)

    for table in snapshot["tables"].values():
        columns = _columns_sql(table, missing)
        await _normalize_policies(table, columns, read_back)
        await _normalize_checks(table, columns, table["checks"], read_back)
