"""PostgreSQL DDL: normalized types/defaults for snapshots, and SQL for migration steps."""

from __future__ import annotations

import datetime
import re
from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from typing import cast

from mizzle.core.compiler import no_nul
from mizzle.core.errors import MigrationError, SchemaError
from mizzle.core.naming import Casing
from mizzle.core.schema.column import MISSING, ColumnBase
from mizzle.core.snapshot import (
    ColumnSnap,
    ForeignKeySnap,
    GeneratedSnap,
    IdentitySnap,
    IndexSnap,
    PolicySnap,
    RoleSnap,
    TableSnap,
    UniqueSnap,
    keyword_default,
    not_null_name,
    repeated_uniques,
    sequence_defaults,
)
from mizzle.core.sql.nodes import Node
from mizzle.core.steps import (
    AddCheck,
    AddColumn,
    AddEnumValue,
    AddForeignKey,
    AddPrimaryKey,
    AddUnique,
    AlterColumnCollation,
    AlterColumnDefault,
    AlterColumnGenerated,
    AlterColumnIdentity,
    AlterColumnNullability,
    AlterColumnType,
    AlterPolicy,
    AlterRole,
    AlterTableStorage,
    CreateEnum,
    CreateIndex,
    CreatePolicy,
    CreateRole,
    CreateSchema,
    CreateTable,
    CreateView,
    DropColumn,
    DropConstraint,
    DropEnum,
    DropIndex,
    DropPolicy,
    DropRole,
    DropTable,
    DropView,
    FreeName,
    RenameColumn,
    RenameConstraint,
    RenameEnum,
    RenameEnumValue,
    RenameIndex,
    RenameTable,
    ReplaceEnum,
    RestoreGrants,
    SaveGrants,
    SetColumnComment,
    SetRowLevelSecurity,
    SetTableComment,
    SetTableLogged,
    SetTableSchema,
    Statement,
    Step,
    ValidateConstraint,
)
from mizzle.dialects.postgres.compiler import (
    PostgresCompiler,
    temporal_text,
)

DEFAULT_SCHEMA = "public"

# K8-6: the kit's own SQL (introspection, the DO blocks it writes) names every built-in,
# catalog, catalog type and operator in pg_catalog. Unqualified, a planted function or
# operator (an exact type match, or any match with public before pg_catalog on the path)
# beat the built-in and ran as the migrating role. User expressions stay as written.
EQ = "OPERATOR(pg_catalog.=)"
NE = "OPERATOR(pg_catalog.<>)"
REGCLASS = "::pg_catalog.regclass"
PG_CLASS = "'pg_catalog.pg_class'::pg_catalog.regclass"

# Settings that change how the server prints a constant, at values that lose nothing and that
# every session reads the same.
PRINTED = {
    "DateStyle": "ISO",
    "IntervalStyle": "postgres",
    "extra_float_digits": "1",
    "bytea_output": "hex",
}
# In a DO block that reads expressions back to run them again: set PRINTED, and undo it. Not
# IntervalStyle: it changes how the user's SQL is read, and the session reads what it prints.
_IN_BLOCK = {n: v for n, v in PRINTED.items() if n != "IntervalStyle"}
_PRINTED_NAMES = f"'{{{','.join(_IN_BLOCK)}}}'::pg_catalog.text[]"
_WAS = (
    "was pg_catalog.text[] := ARRAY(SELECT pg_catalog.current_setting(n) "
    f"FROM pg_catalog.unnest({_PRINTED_NAMES}) n); "
)


def _set_printed(values: str) -> str:
    return (
        "PERFORM pg_catalog.set_config(s.n, s.v, true) FROM "
        f"ROWS FROM (pg_catalog.unnest({_PRINTED_NAMES}), pg_catalog.unnest({values})) s(n, v);\n"
    )


_PIN = _set_printed(f"'{{{','.join(_IN_BLOCK.values())}}}'::pg_catalog.text[]")
_UNPIN = _set_printed("was")

SERIAL_TYPES = {"serial": "integer", "bigserial": "bigint", "smallserial": "smallint"}

_TYPE_ALIASES = {
    "varchar": "character varying",
    "char": "character",
    "timestamptz": "timestamp with time zone",
    "timestamp": "timestamp without time zone",
    "timetz": "time with time zone",
    "time": "time without time zone",
    "int": "integer",
    "int4": "integer",
    "int8": "bigint",
    "int2": "smallint",
    "float8": "double precision",
    "float4": "real",
    "bool": "boolean",
    "varbit": "bit varying",
}
_PLAIN_IDENT = re.compile(r"[a-z_][a-z0-9_$]*")
# Keywords quote_ident()/format_type() quote (K4-8): PostgreSQL 18's pg_get_keywords()
# where catcode <> 'U'; older servers have a few less (json_table, merge_action), which
# introspect quotes back with requote_type() (K4-22).
_KEYWORDS = frozenset(
    """
    all analyse analyze and any array as asc asymmetric authorization between bigint
    binary bit boolean both case cast char character check coalesce collate collation
    column concurrently constraint create cross current_catalog current_date
    current_role current_schema current_time current_timestamp current_user dec decimal
    default deferrable desc distinct do else end except exists extract false fetch float
    for foreign freeze from full grant greatest group grouping having ilike in initially
    inner inout int integer intersect interval into is isnull join json json_array
    json_arrayagg json_exists json_object json_objectagg json_query json_scalar
    json_serialize json_table json_value lateral leading least left like limit localtime
    localtimestamp merge_action national natural nchar none normalize not notnull null
    nullif numeric offset on only or order out outer overlaps overlay placing position
    precision primary real references returning right row select session_user setof
    similar smallint some substring symmetric system_user table tablesample then time
    timestamp to trailing treat trim true union unique user using values varchar
    variadic verbose when where window with xmlattributes xmlconcat xmlelement xmlexists
    xmlforest xmlnamespaces xmlparse xmlpi xmlroot xmlserialize xmltable
    """.split()  # noqa: SIM905
)
# A type name is dotted parts, each plain or quoted: ::"App"."Mood" too (K4-4).
_TYPE_PART = r'(?:"(?:[^"]|"")+"|[a-z_][a-z0-9_ ]*)'
_TRAILING_CAST = re.compile(rf"::{_TYPE_PART}(?:\.{_TYPE_PART})*(?:\(\d+(?:,\s*\d+)?\))?(?:\[\])*$")
_NUMBER = re.compile(r"-?\d+(?:\.\d+)?(?:e[-+]?\d+)?", re.IGNORECASE)
# A number PostgreSQL prints back the same: no leading zeros, exponent or negative zero.
_CANONICAL_NUMBER = re.compile(r"(?!-0(?:\.0+)?$)-?(?:0|[1-9]\d*)(?:\.\d+)?", re.ASCII)
_QUOTED_LITERAL = re.compile(r"'(?:[^']|'')*'")
# Types a bare number cannot be assigned to: '5'::jsonb and '0101'::"bit" keep their quotes.
_QUOTED_CAST = re.compile(r'::(?:jsonb?|"bit"|bit(?: varying)?|varbit)(?:\(\d+\))?$')


def quote(ident: str) -> str:
    return '"' + no_nul(ident).replace('"', '""') + '"'


_QUALIFIED_COLLATION = re.compile(r'"(?:[^"]|"")+"\."(?:[^"]|"")+"')


def quote_collation(name: str) -> str:
    """``COLLATE``'s name: ``C`` and ``en_US.utf8`` are bare names; one in another schema is
    written ``"schema"."name"``, quoted already (M9)."""
    return name if _QUALIFIED_COLLATION.fullmatch(no_nul(name)) else quote(name)


# Studio renders with ``qualify=True``: a bare public name resolved through the role's
# search_path, so a "$user" schema's same-named table was the one changed (S8-2).
_QUALIFY = ContextVar("mizzle_qualify", default=False)


def qualified(schema: str, name: str) -> str:
    if schema == DEFAULT_SCHEMA and not _QUALIFY.get():
        return quote(name)
    return f"{quote(schema)}.{quote(name)}"


def type_ident(name: str) -> str:
    """A type name as format_type() prints it: quoted only when necessary."""
    return name if _PLAIN_IDENT.fullmatch(name) and name not in _KEYWORDS else quote(name)


_IDENT_PART = r'"(?:[^"]|"")+"|[a-z_][a-z0-9_$]*'
_TYPE_PATH = re.compile(rf"(?:({_IDENT_PART})\.)?({_IDENT_PART})((?:\[\])*)")


def requote_type(text: str, server_keywords: frozenset[str]) -> str:
    """A type name as format_type() printed it, quoted as type_ident() quotes it: a server
    older than PostgreSQL 18 leaves a few of _KEYWORDS bare (json_table before 17), so a
    type named so differed from the schema there (K4-22)."""
    match = _TYPE_PATH.fullmatch(text)
    if match is None:
        return text
    schema, name, dims = cast(tuple[str | None, str, str], match.groups())
    if schema is None and name == "json":  # the built-in type, bare on every server
        return text
    stale = _KEYWORDS - server_keywords
    name = quote(name) if name in stale else name
    if schema is None:
        return name + dims
    return f"{quote(schema) if schema in stale else schema}.{name}{dims}"


# A string literal or quoted name (kept as is), or the type of a ::cast.
_CAST = re.compile(rf"""'(?:[^']|'')*'|"(?:[^"]|"")*"|::(?P<type>{_TYPE_PATH.pattern})""")


def requote_casts(text: str, server_keywords: frozenset[str]) -> str:
    """Default text with the type of each ``::`` cast requoted (K4-29)."""

    def one(match: re.Match[str]) -> str:
        cast_type = match["type"]
        return match[0] if cast_type is None else "::" + requote_type(cast_type, server_keywords)

    return _CAST.sub(one, text)


_TYPE_NAME = re.compile(r"([A-Za-z_][A-Za-z0-9_$ .]*?)\s*(\(.*\))?")


def normalize_type(sql_type: str) -> str:
    """``varchar(255)`` -> ``character varying(255)``, ``numeric(10, 2)`` -> ``numeric(10,2)``,
    ``integer[][]`` -> ``integer[]`` (PostgreSQL has one array type per element; Q5-8).

    Offline, so conservative: what the database would print is read from the database
    (``normalize_snapshot``). Unquoted names fold to lower case, and only an unqualified
    built-in name takes its canonical spelling; a qualified name keeps its schema
    (``public.int4`` can be a domain named int4, K7-7), and a spelling not known here is
    left as written."""
    sql_type, array = _array_base(sql_type.strip())
    match = _TYPE_NAME.fullmatch(sql_type.strip())
    if match is None:
        return sql_type + array
    base, args = " ".join(match.group(1).lower().split()), match.group(2) or ""
    args = args.replace(" ", "")
    if "." in base:
        return base + args + array
    base = _TYPE_ALIASES.get(base, base)
    if base == "bpchar" and args:  # without a size it has no limit, and character is (1)
        base = "character"
    if base == "numeric" and re.fullmatch(r"\(\d+\)", args):
        args = args[:-1] + ",0)"  # format_type prints the implicit zero scale.
    if args and base.startswith(("timestamp with", "time with")):  # also "...without"
        base = base.replace(" with", f"{args} with")
        args = ""
    return base + args + array


# Every built-in type name a bare spelling may resolve to (with _TYPE_ALIASES and
# _KEYWORDS): a missing one let public.jsonpath pass for the built-in (K9-4). From
# PostgreSQL 19 (a superset of 14-18's; 19 added oid8 and regdatabase):
#   SELECT typname FROM pg_type WHERE typnamespace = 'pg_catalog'::regnamespace
#   AND typtype IN ('b', 'r', 'm', 'p') AND NOT (typcategory = 'A' AND typname LIKE '\_%')
BUILTIN_TYPES = frozenset(
    """
    _record aclitem any anyarray anycompatible anycompatiblearray anycompatiblemultirange
    anycompatiblenonarray anycompatiblerange anyelement anyenum anymultirange anynonarray
    anyrange bit bool box bpchar bytea char cid cidr circle cstring date datemultirange
    daterange event_trigger fdw_handler float4 float8 gtsvector index_am_handler inet int2
    int2vector int4 int4multirange int4range int8 int8multirange int8range internal
    interval json jsonb jsonpath language_handler line lseg macaddr macaddr8 money name
    numeric nummultirange numrange oid oid8 oidvector path pg_brin_bloom_summary
    pg_brin_minmax_multi_summary pg_ddl_command pg_dependencies pg_lsn pg_mcv_list
    pg_ndistinct pg_node_tree pg_snapshot point polygon record refcursor regclass
    regcollation regconfig regdatabase regdictionary regnamespace regoper regoperator regproc
    regprocedure regrole regtype table_am_handler text tid time timestamp timestamptz
    timetz trigger tsm_handler tsmultirange tsquery tsrange tstzmultirange tstzrange
    tsvector txid_snapshot unknown uuid varbit varchar void xid xid8 xml
    """.split()  # noqa: SIM905
)


def same_type(a: str, b: str) -> bool:
    """Whether two spellings name one type, offline: an older mizzle stored ``posint`` and
    ``integer`` for ``custom('public.posint')`` and ``custom('pg_catalog.int4')`` (K8-2).
    ``public.X`` is bare X unless X names a built-in (``public.int4`` can be a domain,
    K7-7); ``pg_catalog.X`` is X as a built-in."""
    return a == b or _comparable(a) == _comparable(b)


def _comparable(sql_type: str) -> str:
    sql_type = normalize_type(sql_type)
    base, array = _array_base(sql_type)
    schema, dot, rest = base.partition(".")
    if dot and schema == "pg_catalog":
        return normalize_type(rest) + array
    if dot and schema == DEFAULT_SCHEMA and "." not in rest:
        name = rest.split("(")[0].strip()
        builtin = {*_TYPE_ALIASES, *_TYPE_ALIASES.values(), *_KEYWORDS, *BUILTIN_TYPES}
        if name not in builtin:
            return rest + array
    return sql_type


def _array_base(sql_type: str) -> tuple[str, str]:
    """``integer[][]`` -> ``("integer", "[]")``."""
    base = sql_type
    while base.endswith("[]"):
        base = base[:-2]
    return base, "[]" if base != sql_type else ""


def _enum_name(schema: str, name: str) -> str:
    # ALTER and DROP resolve a bare "text" to pg_catalog.text (S37).
    if schema == DEFAULT_SCHEMA and name in BUILTIN_TYPES:
        return f"{quote(schema)}.{quote(name)}"
    return qualified(schema, name)


def enum_type(schema: str, name: str) -> str:
    """PostgreSQL prints even a public enum qualified when pg_catalog hides it (S30)."""
    ident = type_ident(name)
    if schema != DEFAULT_SCHEMA or name in BUILTIN_TYPES:
        return f"{type_ident(schema)}.{ident}"
    return ident


def column_type(column: ColumnBase) -> str:
    if column.enum is not None:
        base = column.base_column().sql_type
        suffix = "[]" if column.item is not None else ""
        return enum_type(column.enum_schema or DEFAULT_SCHEMA, base) + suffix
    return normalize_type(column.sql_type)


def normalize_default(text: str | None, column_type: str | None = None) -> str | None:
    """Make a default comparable: ``'user'::role`` -> ``'user'``, ``'-1'::integer`` -> ``-1``.
    With ``column_type``, only a cast to the column's own type goes (S17): ``'00123'::int``
    in a text column is ``'123'``."""
    if text is None:
        return None
    text = text.strip()
    target = None if column_type is None else _base_type(column_type)
    # A whole timestamptz literal, printed in the session's time zone, compares in UTC. Not
    # one inside an expression, with a precision, or for another column type (S21).
    if (target is None or target == "timestamp with time zone") and (
        whole := _TIMESTAMPTZ_DEFAULT.fullmatch(text)
    ):
        text = _utc_timestamptz(whole)
    keep_quotes = _QUOTED_CAST.search(text) is not None  # (Q10, Q12)
    while True:
        cast = _TRAILING_CAST.search(text)
        # Only a cast right on a quoted literal, without a size (S02, S15, S18): in
        # 5 / 2::numeric it is on the 2 alone, 1.9::int rounds, 'abc'::varchar(1) cuts, and
        # without ::integer, '42'::text is text. 'x'::type is how the database prints a
        # plain default, and the column's own type reads it the same.
        stripped = text
        if (
            cast
            and "(" not in cast.group()
            and _bare_literal(text[: cast.start()])
            and (
                column_type is None
                or _keeps_value(cast.group()[2:], column_type, text[: cast.start()])
            )
        ):
            stripped = text[: cast.start()]
        if stripped.startswith("(") and stripped.endswith(")") and stripped.count("(") == 1:
            stripped = stripped[1:-1]
        # An empty ARRAY[] has no type without its cast: CREATE TABLE would fail.
        if stripped == text or stripped == "ARRAY[]":
            break
        text = stripped
    quoted = len(text) >= 2 and text[0] == text[-1] == "'"
    # Only a number that reads back as the same text (S01): '00123' as a bare 00123 is 123.
    # And only for a column a number goes into (S20): jsonb and bit need their quotes, and
    # this runs again on the snapshot's own text, without the cast that said so.
    numeric = target is None or target in _TAKES_NUMBERS
    # '1.9' is no integer: without its quotes it rounds (S24).
    if quoted and numeric and not keep_quotes:
        number = text[1:-1]
        if _CANONICAL_NUMBER.fullmatch(number) and (target is None or _fits(number, target)):
            return number
    return keyword_default(text)  # PostgreSQL prints current_user as CURRENT_USER


def _closes_at_end(text: str, start: int) -> bool:
    """Whether the bracket at ``start`` closes at the last character (quotes skipped)."""
    depth, quoted = 0, False
    for i in range(start, len(text)):
        ch = text[i]
        if ch == "'":
            quoted = not quoted
        elif quoted:
            continue
        elif ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
            if depth == 0:
                return i == len(text) - 1
    return False


# Types a literal can be cast between on its way to the column without changing: varchar
# without a size is text, and varbit holds the same bits as bit.
_SAME_VALUE = ({"text", "character varying"}, {"bit", "bit varying"})
_WHOLE = {"smallint", "integer", "bigint", "numeric"}
# Columns a bare number goes into as the same value: numbers, and text by its digits.
_TAKES_NUMBERS = {*_WHOLE, "real", "double precision", "text", "character varying", "character"}


def _base_type(sql_type: str) -> str:
    """``varchar(5)`` -> ``character varying``, ``"bit"`` -> ``bit``."""
    sql_type = normalize_type(sql_type)
    # PostgreSQL prints unsized bit as "bit". Other quoted names can be user types,
    # including an enum named "integer" whose numeric labels must stay quoted (S32).
    if '"' in sql_type:
        return {'"bit"': "bit", '"bit"[]': "bit[]"}.get(sql_type, sql_type)
    return re.sub(r"\(\d+(?:,\s*\d+)?\)", "", sql_type).replace("bpchar", "character")


def _keeps_value(cast_type: str, column_type: str, literal: str) -> bool:
    """Whether ``literal::cast_type`` stores the same as ``literal`` in a column of
    ``column_type`` (no sizes on the cast): ``'x'::text`` in text or varchar(5), and
    ``'-1'::integer`` in smallint, as PostgreSQL prints them; not ``'00123'::int`` in text."""
    # char and bit without a size are one wide (S19); PostgreSQL prints no width as bpchar
    # and "bit".
    element, _ = _array_base(cast_type.strip())
    if element.strip().lower() in ("char", "character", "bit"):
        return False  # one-wide elements at any array depth (S22, S26)
    cast, column = _base_type(cast_type), _base_type(column_type)
    if cast == column or any({cast, column} <= family for family in _SAME_VALUE):
        return True
    quoted = _QUOTED_LITERAL.fullmatch(literal.strip())
    number = quoted is not None and _CANONICAL_NUMBER.fullmatch(literal.strip()[1:-1])
    if not (number and cast in _WHOLE and column in _WHOLE):
        return False
    # '1.9'::integer and '32768'::smallint are errors, not 1.9 and 32768 (S24), and
    # '1.5'::numeric rounds to 2 in an integer column, where a bare '1.5' is an error.
    number_text = literal.strip()[1:-1]
    return _fits(number_text, cast) and _fits(number_text, column)


_INT_RANGE = {"smallint": 2**15, "integer": 2**31, "bigint": 2**63}


def _fits(number: str, sql_type: str) -> bool:
    """Whether ``number`` is valid input for ``sql_type``: an integer type takes a whole
    number in its range (S24)."""
    if sql_type not in _INT_RANGE:
        return True
    # Even bigint has at most 19 digits. Never pass unbounded SQL input to int() (S25).
    if not re.fullmatch(r"-?[0-9]{1,19}", number):
        return False
    return -_INT_RANGE[sql_type] <= int(number) < _INT_RANGE[sql_type]


def _bare_literal(text: str) -> bool:
    """Whether ``text`` is a quoted literal with no type yet: 'x' or ('x')."""
    text = text.strip()
    if text.startswith("(") and _closes_at_end(text, 0):
        return _bare_literal(text[1:-1])
    return _QUOTED_LITERAL.fullmatch(text) is not None


def compiler(casing: Casing | None) -> PostgresCompiler:
    return PostgresCompiler(casing, inline_literals=True, qualify_columns=False)


def expression(node: Node, casing: Casing | None = None) -> str:
    return compiler(casing).compile(node).sql


def view_definition(query: Node, casing: Casing | None = None) -> str:
    """A view's query as SQL; columns stay qualified, since it may join tables."""
    compiled = PostgresCompiler(casing, inline_literals=True).compile(query)
    if compiled.params:
        raise MigrationError("a view query cannot have placeholders or parameters")
    return compiled.sql


def column_default(column: ColumnBase, casing: Casing | None = None) -> str | None:
    if column.default_value is MISSING:
        return None
    value = column.default_value
    c = compiler(casing)
    sql_type = column_type(column)
    if isinstance(value, Node):
        return normalize_default(c.visit(value), sql_type)
    return normalize_default(c.column_literal(column, column.encode(value)), sql_type)


# Only convert PostgreSQL's printed form. Python truncates longer fractions and accepts
# offsets PostgreSQL rejects. Leave those literals to the server (S27).
_TIMESTAMPTZ_DEFAULT = re.compile(
    r"'(\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:\.\d{1,6})?"
    r"[+-](?:0\d|1[0-5])(?::[0-5]\d(?::[0-5]\d)?)?)'::timestamp with time zone",
    re.ASCII,
)


def _utc_timestamptz(match: re.Match[str]) -> str:
    try:
        value = datetime.datetime.fromisoformat(match.group(1)).astimezone(datetime.UTC)
    except (ValueError, OverflowError):
        return match.group(0)
    # Finite SQL dates at Python's limits are not the driver's infinity sentinels.
    if value.replace(tzinfo=None) in (datetime.datetime.min, datetime.datetime.max):
        return match.group(0)
    return f"'{temporal_text(value)}'"


# -- rendering ------------------------------------------------------------------------


def _columns(names: Sequence[str]) -> str:
    return ", ".join(quote(n) for n in names)


def _identity(identity: IdentitySnap, sql_type: str) -> str:
    text = f"GENERATED {'ALWAYS' if identity['always'] else 'BY DEFAULT'} AS IDENTITY"
    options = _sequence_options(identity, None, sql_type)
    return f"{text} ({' '.join(options)})" if options else text


def _sequence_options(new: IdentitySnap, old: IdentitySnap | None, sql_type: str) -> list[str]:
    """Options that differ from ``old`` (or from the database defaults)."""
    creating = old is None
    if old is None:  # what the database picks when nothing is given
        low, high = sequence_defaults(sql_type, new["increment"])
        old = IdentitySnap(
            always=new["always"],
            start=new.get("min_value", low) if new["increment"] > 0 else new.get("max_value", high),
            increment=1,
        )
    parts: list[str] = []
    if new["increment"] != old["increment"]:
        parts.append(f"INCREMENT BY {new['increment']}")
    # NO MINVALUE / NO MAXVALUE pick the bounds for the direction at that time.
    flipped = creating is False and (new["increment"] > 0) != (old["increment"] > 0)
    for option, word in (("min_value", "MINVALUE"), ("max_value", "MAXVALUE")):
        value = new.get(option)
        if value is not None and (value != old.get(option) or flipped):
            parts.append(f"{word} {value}")
        elif value is None and (option in old or flipped):  # back to the default
            parts.append(f"NO {word}")
    if new.get("cache", 1) != old.get("cache", 1):
        parts.append(f"CACHE {new.get('cache', 1)}")
    if new.get("cycle", False) != old.get("cycle", False):
        parts.append("CYCLE" if new.get("cycle") else "NO CYCLE")
    if new["start"] != old["start"]:
        parts.append(f"START WITH {new['start']}")
    return parts


def column_definition(column: ColumnSnap, not_null: str | None = None) -> str:
    """``not_null``: a name for the NOT NULL constraint (servers before 18 ignore it)."""
    parts = [quote(column["name"]), column["type"]]
    if collation := column.get("collation"):
        parts.append(f"COLLATE {quote_collation(collation)}")
    if generated := column.get("generated"):
        kind = "STORED" if generated["stored"] else "VIRTUAL"
        parts.append(f"GENERATED ALWAYS AS ({generated['expression']}) {kind}")
    if identity := column.get("identity"):
        parts.append(_identity(identity, column["type"]))
    if column["not_null"]:
        parts.append(f"CONSTRAINT {quote(not_null)} NOT NULL" if not_null else "NOT NULL")
    if column["default"] is not None:
        parts.append(f"DEFAULT {default_sql(column['default'])}")
    return " ".join(parts)


def default_sql(text: str) -> str:
    """``text`` ready for DEFAULT, which takes no AT TIME ZONE, AND, IS ... unless in
    parentheses (K11): any space outside quotes and brackets adds them."""
    depth, in_quote = 0, ""
    for ch in text:
        if in_quote:
            in_quote = "" if ch == in_quote else in_quote
        elif ch in "'\"":
            in_quote = ch
        elif ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        elif ch.isspace() and depth == 0:
            return f"({text})"
    return text


def _foreign_key(fk: ForeignKeySnap) -> str:
    text = (
        f"CONSTRAINT {quote(fk['name'])} FOREIGN KEY ({_columns(fk['columns'])}) "
        f"REFERENCES {qualified(fk['ref_schema'], fk['ref_table'])} ({_columns(fk['ref_columns'])})"
    )
    if fk["on_delete"]:
        text += f" ON DELETE {fk['on_delete'].upper()}"
    if fk["on_update"]:
        text += f" ON UPDATE {fk['on_update'].upper()}"
    text += _deferred(fk)
    if fk.get("not_valid"):
        text += " NOT VALID"
    return text


def _unique_fragment(u: UniqueSnap) -> str:
    return "UNIQUE NULLS NOT DISTINCT " if u.get("nulls_not_distinct") else "UNIQUE "


def _deferred(snap: Mapping[str, object]) -> str:
    if snap.get("initially_deferred"):
        return " DEFERRABLE INITIALLY DEFERRED"
    return " DEFERRABLE" if snap.get("deferrable") else ""


def _create_table(table: TableSnap) -> str:
    lines = [column_definition(c, not_null_name(table, n)) for n, c in table["columns"].items()]
    repeated = repeated_uniques(table)  # CREATE TABLE would leave them out
    if pk := table["primary_key"]:
        lines.append(
            f"CONSTRAINT {quote(pk['name'])} PRIMARY KEY ({_columns(pk['columns'])}){_deferred(pk)}"
        )
    lines += [
        f"CONSTRAINT {quote(u['name'])} {_unique_fragment(u)}({_columns(u['columns'])})"
        f"{_deferred(u)}"
        for u in table["uniques"].values()
        if u not in repeated
    ]
    lines += [
        f"CONSTRAINT {quote(c['name'])} CHECK ({c['expression']})"
        for c in table["checks"].values()
        if not c.get("not_valid")  # NOT VALID is only valid on ALTER TABLE ADD CONSTRAINT
    ]
    body = ",\n    ".join(lines)
    kind = "CREATE UNLOGGED TABLE" if table.get("unlogged") else "CREATE TABLE"
    text = f"{kind} {qualified(table['schema'], table['name'])} (\n    {body}\n)"
    if options := table.get("options"):
        text += " WITH (" + ", ".join(_storage_option(k, v) for k, v in options.items()) + ")"
    for unique in repeated:
        text += f";\n{render_step(AddUnique(table['schema'], table['name'], unique)).sql}"
    return text


def create_index(schema: str, table: str, index: IndexSnap) -> str:
    unique = "UNIQUE " if index["unique"] else ""
    keys = index.get("expression")
    if keys is None:
        opclasses = index.get("opclasses") or [None] * len(index["columns"])
        keys = ", ".join(
            quote(c) + (f" {op}" if op else "")
            for c, op in zip(index["columns"], opclasses, strict=True)
        )
    using = f" USING {index['method']}" if "method" in index else ""
    text = f"CREATE {unique}INDEX {quote(index['name'])} ON {qualified(schema, table)}{using}"
    text += f" ({keys})"
    if index["unique"] and index.get("nulls_not_distinct"):
        text += " NULLS NOT DISTINCT"
    if options := index.get("options"):
        text += (
            " WITH ("
            + ", ".join(f"{_option_key(k)} = {literal(v)}" for k, v in options.items())
            + ")"
        )
    return text + (f" WHERE {index['where']}" if index["where"] else "")


def _role_options(role: RoleSnap) -> str:
    return " ".join(
        word if on else f"NO{word}"
        for word, on in (
            ("LOGIN", role["login"]),
            ("CREATEDB", role["create_db"]),
            ("CREATEROLE", role["create_role"]),
            ("INHERIT", role["inherit"]),
        )
    )


def literal(text: str) -> str:
    """``text`` as an SQL string literal, read the same with standard_conforming_strings
    off. There a backslash in a plain '...' escapes the next character, so a name ending in
    one ran the rest of the statement as SQL (S7-2): such text is an E'...' string instead."""
    body = no_nul(text).replace("'", "''")
    return f"E'{_escaped(body)}'" if "\\" in body or "\r" in body else f"'{body}'"


def _escaped(body: str) -> str:
    """The inside of a '...' string for an E'...' one. A carriage return is written \\r: a
    migration file loses one before a newline, as git may add it."""
    return body.replace("\\", "\\\\").replace("\r", "\\r")


# What a statement's text holds, left to right: only a plain '...' string is rewritten.
# N'..' and a string continued on the next line ('a'<newline>'b') are kept as written: an
# E cannot go there (K9-2), so with standard_conforming_strings off their backslashes are
# still lost.
_LEXEME = re.compile(
    r"""(?P<keep>(?:[Ee]|[Uu]&)'(?:[^'\\]|\\.|'')*'"""  # E'..' / U&'..' (backslash escapes)
    r"""|[Nn]'(?:[^']|'')*'"""  # a national string
    r"""|'(?:[^']|'')*'(?:[ \t\f]*[\n\r]\s*'(?:[^']|'')*')+"""  # a continued string
    r"""|"(?:[^"]|"")*"|--[^\n]*|/\*.*?\*/"""  # a quoted name, a comment
    r"""|\$(?P<tag>[A-Za-z_][A-Za-z0-9_]*|)\$.*?\$(?P=tag)\$"""  # a dollar-quoted body
    r"""|[^\W\d][\w$]*)"""  # a word, so name'...' is not an E'' string
    r"""|'(?P<plain>(?:[^']|'')*)'""",
    re.DOTALL,
)


def escape_backslashes(sql: str) -> str:
    """``sql`` read the same with standard_conforming_strings off: each plain '...' string
    holding a backslash or a carriage return becomes E'...' (as literal() writes it, K8-3).
    Defaults, checks, views and policies are SQL text, compiled or printed by the server
    (pulled), where a backslash in '...' was lost or escaped the closing quote; other text
    is unchanged."""

    def one(match: re.Match[str]) -> str:
        plain = match["plain"]
        if plain is None or ("\\" not in plain and "\r" not in plain):
            return match[0]
        glued = re.fullmatch(r"[\w$]", sql[match.start() - 1 : match.start()]) is not None
        return (" E'" if glued else "E'") + _escaped(plain) + "'"

    return _LEXEME.sub(one, sql)


# Storage parameter names are identifiers, optionally in the toast namespace. Values are a
# number, a boolean or a quoted literal, so a value can never end the WITH (...) clause.
_OPTION_KEY = re.compile(r"(?:toast\.)?[a-z_][a-z0-9_]*\Z", re.IGNORECASE)
_OPTION_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?\Z")


def _option_key(name: str) -> str:
    if not _OPTION_KEY.fullmatch(str(name)):
        raise SchemaError(f"invalid storage parameter name {name!r}")
    return str(name)


def _storage_option(name: str, value: object) -> str:
    key = _option_key(name)
    text = "true" if value is True else "false" if value is False else str(value)
    if _OPTION_NUMBER.fullmatch(text) or text in ("true", "false"):
        return f"{key}={text}"
    return f"{key}={literal(text)}"


def _alter_identity(step: AlterColumnIdentity, sql_type: str) -> str:
    col = f"ALTER TABLE {qualified(step.schema, step.table)} ALTER COLUMN {quote(step.column)}"
    old, new = step.old, step.new
    if new is None:
        return f"{col} DROP IDENTITY"
    # Advance past existing IDs, staying on START + k * INCREMENT (S54).
    # div truncates toward zero. Count full steps from the value one step
    # before START, clamping empty tables and values behind START to zero.
    # Numeric arithmetic avoids overflow across the full bigint range.
    table = qualified(step.schema, step.table)
    name = quote(step.column)
    sequence = f"pg_catalog.pg_get_serial_sequence({literal(table)}, {literal(step.column)})"
    start, inc = new["start"], new["increment"]
    extreme = "max" if inc > 0 else "min"
    steps = (
        f"greatest(0, pg_catalog.div(pg_catalog.{extreme}({name})::pg_catalog.numeric "
        f"OPERATOR(pg_catalog.-) ({start - inc}), {inc}))"
    )
    past_rows = (
        f";\nSELECT pg_catalog.setval({sequence}, "
        f"({start} OPERATOR(pg_catalog.+) ({steps} OPERATOR(pg_catalog.*) ({inc})))"
        f"::pg_catalog.int8, false) FROM {table}"
    )
    if old is None:
        return f"{col} ADD {_identity(new, sql_type)}{past_rows}"
    actions: list[str] = []
    if old["always"] != new["always"]:
        actions.append(f"SET GENERATED {'ALWAYS' if new['always'] else 'BY DEFAULT'}")
    actions += [f"SET {option}" for option in _sequence_options(new, old, sql_type)]
    if not actions:  # only the bounds of a narrower type (H15): a no-op keeps it valid
        actions.append(f"SET GENERATED {'ALWAYS' if new['always'] else 'BY DEFAULT'}")

    def bounds(identity: IdentitySnap, sql_type: str) -> tuple[int, int]:
        low, high = sequence_defaults(sql_type, identity["increment"])
        return identity.get("min_value", low), identity.get("max_value", high)

    old_low, old_high = bounds(old, step.old_sql_type or sql_type)
    new_low, new_high = bounds(new, sql_type)
    keep = f"{col} {' '.join(actions)}"
    restart = f"{col} {' '.join([*actions, 'RESTART'])}"
    if (new["increment"] > 0) != (old["increment"] > 0):
        return f"{restart}{past_rows}"  # on the wrong side now: start over, past the rows
    if new_low > old_low or new_high < old_high:
        # F07: a current value outside the new bounds fails the ALTER, so start over, past
        # the rows. One still inside keeps counting: a restart would reuse deleted ids.
        # last_value from the sequence itself: pg_sequence_last_value() is NULL until the
        # next nextval after a setval(..., false) or RESTART, and the ALTER checks it (G37).
        setval = past_rows.removeprefix(";\nSELECT ")
        return (
            "DO $mizzle$ DECLARE current pg_catalog.int8; BEGIN\n"
            f"EXECUTE pg_catalog.format('SELECT last_value FROM %s', {sequence}{REGCLASS}) "
            "INTO current;\n"
            f"IF current OPERATOR(pg_catalog.<) {new_low} "
            f"OR current OPERATOR(pg_catalog.>) {new_high} THEN\n"
            f"  EXECUTE {literal(escape_backslashes(restart))};\n"
            f"  PERFORM {setval};\n"
            f"ELSE\n  EXECUTE {literal(escape_backslashes(keep))};\nEND IF;\nEND $mizzle$"
        )
    return keep


def _alter_generated(step: AlterColumnGenerated) -> str:
    col = f"ALTER TABLE {qualified(step.schema, step.table)} ALTER COLUMN {quote(step.column)}"
    old, new = step.old, step.new
    where = f"{step.table}.{step.column}"
    if old is None or (new is not None and old["stored"] != new["stored"]):
        raise MigrationError(
            f"making {where} a generated column, or switching STORED/VIRTUAL, needs a custom "
            "migration (drop the column and add it again)"
        )
    if new is None:
        if not old["stored"]:
            raise MigrationError(
                f"{where} is VIRTUAL: making it a plain column needs a custom migration"
            )
        return f"{col} DROP EXPRESSION"
    return _set_expression(step, new)


def _set_expression(step: AlterColumnGenerated, new: GeneratedSnap) -> str:
    """SET EXPRESSION needs PostgreSQL 17. Older servers drop the column and add it again
    (the values are computed, so nothing is lost), then restore the indexes and
    constraints that used it, and the foreign keys of other tables that reference it."""
    table = qualified(step.schema, step.table)
    if step.definition is None:
        raise MigrationError(f"{step.table}.{step.column}: the column's definition is missing")
    # EXECUTE reads them with the session's standard_conforming_strings too (K9-3).
    add = escape_backslashes(f"ALTER TABLE {table} ADD COLUMN {column_definition(step.definition)}")
    set_expression = escape_backslashes(
        f"ALTER TABLE {table} ALTER COLUMN {quote(step.column)} "
        f"SET EXPRESSION AS ({new['expression']})"
    )
    rel, att = literal(table), literal(step.column)
    reg = f"{rel}{REGCLASS}"
    return (
        f"DO $mizzle$ DECLARE {_WAS}defs pg_catalog.text[]; refs pg_catalog.text[]; "
        "def pg_catalog.text; r record; note pg_catalog.text; BEGIN\n"
        # SET EXPRESSION prints the column's checks and reads them again too.
        f"{_PIN}"
        "IF pg_catalog.current_setting('server_version_num')::int "
        "OPERATOR(pg_catalog.>=) 170000 THEN\n"
        f"  EXECUTE {literal(set_expression)};\n"
        "ELSE\n"
        # Constraints and indexes on the column are made again below; nothing else (K6-10).
        + _unmanaged_check(
            table,
            step.table,
            step.column,
            f" AND d.classid {NE} 'pg_catalog.pg_constraint'::pg_catalog.regclass "
            f"AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_class i WHERE d.classid {EQ} "
            f"{PG_CLASS} AND i.oid {EQ} d.objid "
            f"AND i.relkind {EQ} ANY ('{{i,I}}'::pg_catalog.\"char\"[]))",
        )
        + "  SELECT pg_catalog.array_agg(d) INTO defs FROM (\n"
        "    SELECT pg_catalog.format('ALTER TABLE %s ADD CONSTRAINT %I %s', "
        f"{rel}, conname, pg_catalog.pg_get_constraintdef(c.oid)) AS d\n"
        "    FROM pg_catalog.pg_constraint c JOIN pg_catalog.pg_attribute a "
        f"ON a.attrelid {EQ} c.conrelid\n"
        f"    WHERE c.conrelid {EQ} {reg} AND a.attname {EQ} {att} "
        f"AND a.attnum {EQ} ANY(c.conkey)\n"
        "    UNION ALL\n"
        "    SELECT DISTINCT pg_catalog.pg_get_indexdef(i.indexrelid) FROM pg_catalog.pg_index i\n"
        f"    JOIN pg_catalog.pg_depend dep ON dep.classid {EQ} {PG_CLASS} "
        f"AND dep.objid {EQ} i.indexrelid AND dep.refobjid {EQ} i.indrelid\n"
        f"    JOIN pg_catalog.pg_attribute a ON a.attrelid {EQ} i.indrelid "
        f"AND a.attnum {EQ} dep.refobjsubid\n"
        f"    WHERE i.indrelid {EQ} {reg} AND a.attname {EQ} {att}\n"
        "      AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_constraint c "
        f"WHERE c.conindid {EQ} i.indexrelid)\n"
        "  ) s;\n"
        f"  FOR r IN SELECT c.conrelid{REGCLASS} AS t, c.conname, "
        "pg_catalog.pg_get_constraintdef(c.oid) AS d\n"
        "    FROM pg_catalog.pg_constraint c JOIN pg_catalog.pg_attribute a "
        f"ON a.attrelid {EQ} c.confrelid\n"
        f"    WHERE c.contype {EQ} 'f' AND c.confrelid {EQ} {reg} AND a.attname {EQ} {att}\n"
        f"      AND a.attnum {EQ} ANY(c.confkey)\n"
        f"      AND NOT (c.conrelid {EQ} c.confrelid AND a.attnum {EQ} ANY(c.conkey)) LOOP\n"
        "    refs := pg_catalog.array_append(refs, "
        "pg_catalog.format('ALTER TABLE %s ADD CONSTRAINT %I %s', r.t, r.conname, r.d));\n"
        "    EXECUTE pg_catalog.format('ALTER TABLE %s DROP CONSTRAINT %I', r.t, r.conname);\n"
        "  END LOOP;\n"
        f"  note := pg_catalog.col_description({reg}, (SELECT attnum FROM "
        f"pg_catalog.pg_attribute WHERE attrelid {EQ} {reg} AND attname {EQ} {att}));\n"
        f"  EXECUTE {literal(f'ALTER TABLE {table} DROP COLUMN {quote(step.column)}')};\n"
        f"  EXECUTE {literal(add)};\n"
        # The comment goes with the column (K7-4).
        "  IF note IS NOT NULL THEN EXECUTE pg_catalog.format('COMMENT ON COLUMN %s.%I IS %L', "
        f"{rel}, {att}, note); END IF;\n"
        "  FOREACH def IN ARRAY coalesce(defs, '{}') LOOP EXECUTE def; END LOOP;\n"
        "  FOREACH def IN ARRAY coalesce(refs, '{}') LOOP EXECUTE def; END LOOP;\n"
        f"END IF;\n{_UNPIN}END $mizzle$"
    )


def _alter_type(step: AlterColumnType) -> str:
    if step.new_type in SERIAL_TYPES or step.old_type in SERIAL_TYPES:
        raise MigrationError(
            f"changing {step.table}.{step.column} to or from a serial type needs a custom migration"
        )
    col = quote(step.column)
    collate = f" COLLATE {quote_collation(step.collation)}" if step.collation else ""
    text = (
        f"ALTER TABLE {qualified(step.schema, step.table)} ALTER COLUMN {col} "
        f"SET DATA TYPE {step.new_type}{collate}"
    )
    cast = (
        f"{col}::pg_catalog.text::{step.new_type}" if step.via_text else f"{col}::{step.new_type}"
    )
    return text if step.generated else f"{text} USING {cast}"


def render_step(step: Step) -> Statement:
    def alter(schema: str, table: str, action: str) -> Statement:
        return Statement(f"ALTER TABLE {qualified(schema, table)} {action}")

    match step:
        case CreateSchema(name=name):
            # CREATE SCHEMA IF NOT EXISTS checks CREATE on the database even when the schema
            # exists: a role owning a schema a DBA made could not migrate (F12, G18).
            return Statement(
                "DO $mizzle$ BEGIN IF NOT EXISTS (SELECT FROM pg_catalog.pg_namespace WHERE "
                f"nspname {EQ} {literal(name)}) THEN CREATE SCHEMA {quote(name)}; END IF; "
                "END $mizzle$"
            )
        case CreateEnum(enum=enum):
            values = ", ".join(literal(v) for v in enum["values"])
            return Statement(
                f"CREATE TYPE {_enum_name(enum['schema'], enum['name'])} AS ENUM ({values})"
            )
        case AddEnumValue(schema=schema, name=name, value=value, after=after, before=before):
            # IF NOT EXISTS: it commits on its own, so a migration that fails later must
            # be able to run again (C22).
            text = f"ALTER TYPE {_enum_name(schema, name)} ADD VALUE IF NOT EXISTS {literal(value)}"
            if after is not None:
                text += f" AFTER {literal(after)}"
            elif before is not None:
                text += f" BEFORE {literal(before)}"
            # A new enum value cannot be used in the transaction that adds it.
            return Statement(text, transactional=False)
        case RenameEnum(schema=schema, name=name, new=new):
            return Statement(f"ALTER TYPE {_enum_name(schema, name)} RENAME TO {quote(new)}")
        case RenameEnumValue(schema=schema, name=name, old=old, new=new):
            values = f"{literal(old)} TO {literal(new)}"
            return Statement(f"ALTER TYPE {_enum_name(schema, name)} RENAME VALUE {values}")
        case ReplaceEnum(enum=enum, old_name=old_name):
            values = ", ".join(literal(v) for v in enum["values"])
            name = _enum_name(enum["schema"], enum["name"])
            return Statement(
                f"ALTER TYPE {name} RENAME TO {quote(old_name)};\n"
                f"CREATE TYPE {name} AS ENUM ({values})"
            )
        case DropEnum(schema=schema, name=name):
            return Statement(f"DROP TYPE {_enum_name(schema, name)}")
        case CreateTable(table=table):
            return Statement(_create_table(table))
        case DropTable(schema=schema, name=name):
            return Statement(f"DROP TABLE {qualified(schema, name)}")
        case RenameTable(schema=schema, old=old, new=new):
            return alter(schema, old, f"RENAME TO {quote(new)}")
        case SetTableSchema(schema=schema, name=name, new_schema=new_schema):
            return alter(schema, name, f"SET SCHEMA {quote(new_schema)}")
        case FreeName():
            return Statement(_free_name(step))
        case SetTableLogged(schema=schema, table=table, unlogged=unlogged):
            return alter(schema, table, "SET UNLOGGED" if unlogged else "SET LOGGED")
        case AlterTableStorage(
            schema=schema, table=table, set_options=set_options, reset_options=reset_options
        ):
            actions: list[str] = []
            if reset_options:
                actions.append("RESET (" + ", ".join(_option_key(k) for k in reset_options) + ")")
            if set_options:
                actions.append(
                    "SET (" + ", ".join(_storage_option(k, v) for k, v in set_options.items()) + ")"
                )
            return alter(schema, table, ", ".join(actions))
        case AddColumn(schema=schema, table=table, column=column, not_null_name=name):
            return alter(schema, table, f"ADD COLUMN {column_definition(column, name)}")
        case DropColumn(schema=schema, table=table, name=name):
            return alter(schema, table, f"DROP COLUMN {quote(name)}")
        case RenameColumn(schema=schema, table=table, old=old, new=new):
            return alter(schema, table, f"RENAME COLUMN {quote(old)} TO {quote(new)}")
        case AlterColumnType():
            return Statement(_alter_type(step))
        case AlterColumnNullability(schema=schema, table=table, column=column, not_null=not_null):
            action = "SET NOT NULL" if not_null else "DROP NOT NULL"
            return alter(schema, table, f"ALTER COLUMN {quote(column)} {action}")
        case AlterColumnCollation(
            schema=schema, table=table, column=column, sql_type=sql_type, collation=collation
        ):
            collate = f" COLLATE {quote_collation(collation)}" if collation else ""
            return alter(schema, table, f"ALTER COLUMN {quote(column)} TYPE {sql_type}{collate}")
        case AlterColumnIdentity():
            return Statement(_alter_identity(step, step.sql_type))
        case AlterColumnGenerated():
            return Statement(_alter_generated(step))
        case AlterColumnDefault(schema=schema, table=table, column=column, default=default):
            action = "DROP DEFAULT" if default is None else f"SET DEFAULT {default_sql(default)}"
            return alter(schema, table, f"ALTER COLUMN {quote(column)} {action}")
        case AddPrimaryKey(schema=schema, table=table, primary_key=pk):
            return alter(
                schema,
                table,
                f"ADD CONSTRAINT {quote(pk['name'])} PRIMARY KEY ({_columns(pk['columns'])})"
                f"{_deferred(pk)}",
            )
        case AddUnique(schema=schema, table=table, unique=u):
            return alter(
                schema,
                table,
                f"ADD CONSTRAINT {quote(u['name'])} {_unique_fragment(u)}"
                f"({_columns(u['columns'])}){_deferred(u)}",
            )
        case AddCheck(schema=schema, table=table, check=c):
            not_valid = " NOT VALID" if c.get("not_valid") else ""
            return alter(
                schema,
                table,
                f"ADD CONSTRAINT {quote(c['name'])} CHECK ({c['expression']}){not_valid}",
            )
        case AddForeignKey(schema=schema, table=table, foreign_key=fk):
            return alter(schema, table, f"ADD {_foreign_key(fk)}")
        case DropConstraint(schema=schema, table=table, name=name, if_exists=if_exists):
            maybe = "IF EXISTS " if if_exists else ""
            return alter(schema, table, f"DROP CONSTRAINT {maybe}{quote(name)}")
        case ValidateConstraint(schema=schema, table=table, name=name):
            return alter(schema, table, f"VALIDATE CONSTRAINT {quote(name)}")
        case RenameConstraint(schema=schema, table=table, old=old, new=new):
            return alter(schema, table, f"RENAME CONSTRAINT {quote(old)} TO {quote(new)}")
        case CreateIndex(schema=schema, table=table, index=index):
            return Statement(create_index(schema, table, index))
        case DropIndex(schema=schema, name=name):
            return Statement(f"DROP INDEX {qualified(schema, name)}")
        case RenameIndex(schema=schema, old=old, new=new):
            return Statement(f"ALTER INDEX {qualified(schema, old)} RENAME TO {quote(new)}")
        case CreateRole(role=role):
            # Roles are shared by all databases on the server: another database (or an
            # earlier run) may have made it already. ALTER then sets the options.
            name = quote(role["name"])
            return Statement(  # one statement, so migration files keep one per step
                "DO $mizzle$ BEGIN IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname "
                f"{EQ} {literal(role['name'])}) THEN CREATE ROLE {name}; END IF; "
                f"ALTER ROLE {name} {_role_options(role)}; END $mizzle$"
            )
        case AlterRole(role=role):
            return Statement(f"ALTER ROLE {quote(role['name'])} {_role_options(role)}")
        case DropRole(name=name):
            return Statement(f"DROP ROLE IF EXISTS {quote(name)}")
        case CreateView(view=view):
            kind = "MATERIALIZED VIEW" if view["materialized"] else "VIEW"
            name = qualified(view["schema"], view["name"])
            # Options and check option are written each time, so a re-create keeps them (K6).
            opts = [o for o in ("security_invoker", "security_barrier") if view.get(o)]
            with_ = f" WITH ({', '.join(f'{o}=true' for o in opts)})" if opts else ""
            check = view.get("check_option")
            tail = f"\nWITH {check.upper()} CHECK OPTION" if check else ""
            return Statement(f"CREATE {kind} {name}{with_} AS\n{view['definition']}{tail}")
        case DropView(schema=schema, name=name, materialized=materialized):
            kind = "MATERIALIZED VIEW" if materialized else "VIEW"
            return Statement(f"DROP {kind} {qualified(schema, name)}")
        case SetRowLevelSecurity(schema=schema, table=table, enabled=enabled, force=force):
            return alter(
                schema,
                table,
                f"{'ENABLE' if enabled else 'DISABLE'} ROW LEVEL SECURITY, "
                f"{'FORCE' if force else 'NO FORCE'} ROW LEVEL SECURITY",
            )
        case SetTableComment(schema=schema, table=table, comment=comment):
            value = "NULL" if comment is None else literal(comment)
            return Statement(f"COMMENT ON TABLE {qualified(schema, table)} IS {value}")
        case SetColumnComment(schema=schema, table=table, column=column, comment=comment):
            value = "NULL" if comment is None else literal(comment)
            target = f"{qualified(schema, table)}.{quote(column)}"
            return Statement(f"COMMENT ON COLUMN {target} IS {value}")
        case CreatePolicy(schema=schema, table=table, policy=policy):
            kind = "PERMISSIVE" if policy["permissive"] else "RESTRICTIVE"
            text = (
                f"CREATE POLICY {quote(policy['name'])} ON {qualified(schema, table)} "
                f"AS {kind} FOR {policy['command'].upper()}"
            )
            return Statement(text + _policy_body(policy))
        case AlterPolicy(schema=schema, table=table, policy=policy):
            return Statement(
                f"ALTER POLICY {quote(policy['name'])} ON {qualified(schema, table)}"
                + _policy_body(policy)
            )
        case DropPolicy(schema=schema, table=table, name=name):
            return Statement(f"DROP POLICY {quote(name)} ON {qualified(schema, table)}")
        case SaveGrants(schema=schema, name=name):
            return Statement(_save_grants(qualified(schema, name)))
        case RestoreGrants(schema=schema, name=name, materialized=materialized):
            kind = "MATERIALIZED VIEW" if materialized else "VIEW"
            return Statement(_restore_grants(qualified(schema, name), kind))
        case _:
            raise MigrationError(f"PostgreSQL cannot render {type(step).__name__}")


_SAVED = "pg_temp.__mizzle_saved"
_SAVED_SQL = "pg_temp.__mizzle_saved_sql"


def _save_grants(name: str) -> str:
    """Keep a relation's ACL, owner and comment in a temporary table for _restore_grants:
    a view that is dropped and created again would lose them. So would its column grants,
    triggers and rules (not managed, K6-1), column comments and defaults (K7-1): kept as the
    statements that make them again. A grant is made again by the role that made it, so
    grant option chains hold (K7-1)."""
    rel = literal(name)
    reg = f"{rel}{REGCLASS}"
    grantee = (
        f"CASE WHEN g.grantee {EQ} 0 THEN 'PUBLIC' "
        "ELSE pg_catalog.quote_ident(pg_catalog.pg_get_userbyid(g.grantee)) END"
    )
    return (
        f"DO $mizzle$ DECLARE {_WAS}BEGIN\n"
        # PostgreSQL has no statement to disable a view's trigger or rule (only a catalog
        # edit does it): it would come back enabled, so stop before the view is dropped (K6-11).
        f"IF EXISTS (SELECT 1 FROM pg_catalog.pg_trigger WHERE tgrelid {EQ} {reg} "
        f"AND NOT tgisinternal AND tgenabled {NE} 'O') OR EXISTS (SELECT 1 FROM "
        f"pg_catalog.pg_rewrite WHERE ev_class {EQ} {reg} AND rulename {NE} '_RETURN' "
        f"AND ev_enabled {NE} 'O') THEN\n"
        f"  RAISE EXCEPTION 'view % has a disabled trigger or rule, which would come back "
        f"enabled when it is created again; this needs a custom migration', {rel};\n"
        "END IF;\n"
        # PostgreSQL has no GRANTED BY another role for object privileges: SET ROLE to it,
        # which PostgreSQL 16+ allows only with the membership's SET option (K8-4).
        "IF EXISTS (SELECT 1 FROM pg_catalog.pg_class c, LATERAL (SELECT c.relacl UNION ALL "
        f"SELECT attacl FROM pg_catalog.pg_attribute WHERE attrelid {EQ} c.oid) x(acl), "
        f"pg_catalog.aclexplode(x.acl) g WHERE c.oid {EQ} {reg} AND g.grantor {NE} c.relowner "
        "AND NOT pg_catalog.pg_has_role(g.grantor, CASE WHEN "
        "pg_catalog.current_setting('server_version_num')::int OPERATOR(pg_catalog.>=) 160000 "
        "THEN 'SET' ELSE 'MEMBER' END)) THEN\n"
        f"  RAISE EXCEPTION 'view % has privileges granted by a role the current user cannot "
        f"SET ROLE to, so it cannot grant them again; this needs a custom migration', {rel};\n"
        "END IF;\n"
        "CREATE TEMP TABLE IF NOT EXISTS __mizzle_saved (rel pg_catalog.text PRIMARY KEY, "
        "acl pg_catalog.aclitem[], owner pg_catalog.oid, comment pg_catalog.text);\n"
        "CREATE TEMP TABLE IF NOT EXISTS __mizzle_saved_sql (id serial, rel pg_catalog.text, "
        "col pg_catalog.name, stmt pg_catalog.text, grantor pg_catalog.oid);\n"
        f"INSERT INTO {_SAVED} SELECT {rel}, c.relacl, c.relowner, "
        "pg_catalog.obj_description(c.oid, 'pg_class') FROM pg_catalog.pg_class c "
        f"WHERE c.oid {EQ} {reg}\n"
        "ON CONFLICT (rel) DO UPDATE SET acl = EXCLUDED.acl, owner = EXCLUDED.owner, "
        "comment = EXCLUDED.comment;\n"
        f"DELETE FROM {_SAVED_SQL} WHERE rel {EQ} {rel};\n"
        f"INSERT INTO {_SAVED_SQL} (rel, col, stmt, grantor) SELECT {rel}, a.attname, "
        "pg_catalog.format('GRANT %s (%I) ON %s TO %s%s', "
        f"g.privilege_type, a.attname, {rel}, {grantee}, "
        "CASE WHEN g.is_grantable THEN ' WITH GRANT OPTION' ELSE '' END), g.grantor "
        "FROM pg_catalog.pg_attribute a, pg_catalog.aclexplode(a.attacl) WITH ORDINALITY g "
        f"WHERE a.attrelid {EQ} {reg} AND a.attacl IS NOT NULL "
        "ORDER BY a.attnum, g.ordinality;\n"
        f"INSERT INTO {_SAVED_SQL} (rel, col, stmt) SELECT {rel}, a.attname, "
        f"pg_catalog.format('COMMENT ON COLUMN %s.%I IS %L', {rel}, a.attname, d.description) "
        "FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_description d "
        f"ON d.objoid {EQ} a.attrelid AND d.classoid {EQ} {PG_CLASS} "
        f"AND d.objsubid {EQ} a.attnum WHERE a.attrelid {EQ} {reg};\n"
        f"{_PIN}"
        f"INSERT INTO {_SAVED_SQL} (rel, col, stmt) SELECT {rel}, a.attname, "
        f"pg_catalog.format('ALTER VIEW %s ALTER COLUMN %I SET DEFAULT %s', {rel}, a.attname, "
        "pg_catalog.pg_get_expr(d.adbin, d.adrelid)) FROM pg_catalog.pg_attrdef d "
        f"JOIN pg_catalog.pg_attribute a ON a.attrelid {EQ} d.adrelid AND a.attnum {EQ} d.adnum "
        f"WHERE d.adrelid {EQ} {reg};\n"
        f"INSERT INTO {_SAVED_SQL} (rel, col, stmt) SELECT {rel}, NULL, "
        "pg_catalog.pg_get_triggerdef(t.oid) FROM pg_catalog.pg_trigger t "
        f"WHERE t.tgrelid {EQ} {reg} AND NOT t.tgisinternal;\n"
        f"INSERT INTO {_SAVED_SQL} (rel, col, stmt) SELECT {rel}, NULL, "
        "pg_catalog.rtrim(pg_catalog.pg_get_ruledef(r.oid), ';') FROM pg_catalog.pg_rewrite r "
        f"WHERE r.ev_class {EQ} {reg} AND r.rulename {NE} '_RETURN';\n"
        f"{_UNPIN}END $mizzle$"
    )


def _restore_grants(name: str, kind: str) -> str:
    rel = literal(name)
    reg = f"{rel}{REGCLASS}"
    grantee = (
        f"CASE WHEN a.grantee {EQ} 0 THEN 'PUBLIC' "
        "ELSE pg_catalog.quote_ident(pg_catalog.pg_get_userbyid(a.grantee)) END"
    )
    as_grantor = (
        f"  IF a.grantor {NE} s.owner THEN "
        "PERFORM pg_catalog.set_config('role', pg_catalog.pg_get_userbyid(a.grantor), true); "
        "END IF;\n"
    )
    return (
        "DO $mizzle$ DECLARE s record; a record; "
        "me pg_catalog.text := pg_catalog.current_setting('role'); BEGIN\n"
        "IF pg_catalog.to_regclass('pg_temp.__mizzle_saved') IS NULL THEN RETURN; END IF;\n"
        f"SELECT * INTO s FROM {_SAVED} WHERE rel {EQ} {rel};\n"
        "IF NOT FOUND THEN RETURN; END IF;\n"
        f"IF s.owner {NE} (SELECT relowner FROM pg_catalog.pg_class WHERE oid {EQ} {reg}) THEN\n"
        f"  EXECUTE pg_catalog.format('ALTER {kind} %s OWNER TO %I', {rel}, "
        "pg_catalog.pg_get_userbyid(s.owner));\n"
        "END IF;\n"
        # Exactly the saved ACL: the new view has the schema's default privileges (K5-1).
        "FOR a IN SELECT DISTINCT grantee FROM pg_catalog.pg_class, pg_catalog.aclexplode("
        f"coalesce(relacl, pg_catalog.acldefault('r', relowner))) WHERE oid {EQ} {reg} LOOP\n"
        f"  EXECUTE pg_catalog.format('REVOKE ALL ON %s FROM %s CASCADE', {rel}, {grantee});\n"
        "END LOOP;\n"
        # The owner's grants first, then those its grantees made, in the order they were.
        "FOR a IN SELECT * FROM pg_catalog.aclexplode(coalesce(s.acl, "
        "pg_catalog.acldefault('r', s.owner))) "
        f"WITH ORDINALITY g ORDER BY g.grantor {NE} s.owner, g.ordinality LOOP\n"
        + as_grantor
        + "  EXECUTE pg_catalog.format('GRANT %s ON %s TO %s%s', a.privilege_type, "
        f"{rel}, {grantee}, "
        "CASE WHEN a.is_grantable THEN ' WITH GRANT OPTION' ELSE '' END);\n"
        "  PERFORM pg_catalog.set_config('role', me, true);\n"
        "END LOOP;\n"
        "IF s.comment IS NOT NULL THEN\n"
        f"  EXECUTE pg_catalog.format('COMMENT ON {kind} %s IS %L', {rel}, s.comment);\n"
        "END IF;\n"
        # Column grants, comments and defaults on a column the view still has; triggers
        # and rules fail the migration if the new view cannot carry them, never vanish.
        f"FOR a IN SELECT stmt, grantor FROM {_SAVED_SQL} WHERE rel {EQ} {rel} AND (col IS NULL "
        f"OR EXISTS (SELECT 1 FROM pg_catalog.pg_attribute WHERE attrelid {EQ} {reg} "
        f"AND attname {EQ} col AND NOT attisdropped)) "
        f"ORDER BY coalesce(grantor {NE} s.owner, false), id LOOP\n"
        + as_grantor
        + "  EXECUTE a.stmt;\n"
        "  PERFORM pg_catalog.set_config('role', me, true);\n"
        "END LOOP;\n"
        f"DELETE FROM {_SAVED_SQL} WHERE rel {EQ} {rel};\n"
        f"DELETE FROM {_SAVED} WHERE rel {EQ} {rel};\n"
        "END $mizzle$"
    )


def _role(name: str) -> str:
    return "PUBLIC" if name == "public" else quote(name)


def _policy_body(policy: PolicySnap) -> str:
    text = f" TO {', '.join(_role(r) for r in policy['roles'])}"
    if policy["using"] is not None:
        text += f" USING ({policy['using']})"
    if policy["with_check"] is not None:
        text += f" WITH CHECK ({policy['with_check']})"
    return text


def _rebuild_guard(step: DropColumn) -> str:
    """Stop before a column is dropped to be added again if anything mizzle does not manage
    uses it (column grants, exclusion constraints, triggers...): the drop would take it
    silently (K6-7). What mizzle manages on it (keys, indexes, views) is gone by then."""
    table = qualified(step.schema, step.table)
    return f"DO $mizzle$ BEGIN\n{_unmanaged_check(table, step.table, step.name)}END $mizzle$"


def _free_name(step: FreeName) -> str:
    """Rename a column's own sequence, or a NOT NULL, to the first free name with a number. Not
    a sequence that was made by hand: the next statement then says that the name is taken."""
    name = literal(step.name)
    if step.table is None:
        found = (
            f"SELECT 1 FROM pg_catalog.pg_depend d WHERE d.classid {EQ} {PG_CLASS} "
            f"AND d.objid {EQ} pg_catalog.to_regclass({literal(qualified(step.schema, step.name))})"
            f" AND d.refclassid {EQ} {PG_CLASS} AND d.refobjsubid {NE} 0 AND EXISTS ("
            f"SELECT 1 FROM pg_catalog.pg_sequence s WHERE s.seqrelid {EQ} d.objid)"
        )
        schema = f"{quote(step.schema)}." if step.schema != DEFAULT_SCHEMA else ""
        taken = (
            f"pg_catalog.to_regclass(pg_catalog.concat({literal(schema)}, "
            f"pg_catalog.quote_ident(pg_catalog.concat({name}, n)))) IS NOT NULL"
        )
        change = f"ALTER SEQUENCE {qualified(step.schema, step.name)} RENAME TO"
    else:
        table = qualified(step.schema, step.table)
        own = (
            "SELECT 1 FROM pg_catalog.pg_constraint c "
            f"WHERE c.conrelid {EQ} {literal(table)}{REGCLASS}"
        )
        found = f"{own} AND c.contype {EQ} 'n' AND c.conname {EQ} {name}"
        taken = f"EXISTS ({own} AND c.conname {EQ} pg_catalog.concat({name}, n))"
        change = f"ALTER TABLE {table} RENAME CONSTRAINT {quote(step.name)} TO"
    return (
        "DO $mizzle$ DECLARE n pg_catalog.int4 := 1; BEGIN\n"
        f"IF EXISTS ({found}) THEN\n"
        f"  WHILE {taken} LOOP n := n OPERATOR(pg_catalog.+) 1; END LOOP;\n"
        f"  EXECUTE pg_catalog.concat({literal(change + ' ')}, "
        f"pg_catalog.quote_ident(pg_catalog.concat({name}, n)));\n"
        "END IF;\n"
        "END $mizzle$"
    )


def _unmanaged_check(table: str, name: str, column: str, restored: str = "") -> str:
    """The IF ... RAISE that refuses to drop a column something unmanaged depends on.
    `restored` is an extra SQL condition on the dependency `d` for what the caller
    makes again after the drop."""
    rel, col = literal(table), literal(column)
    reg = f"{rel}{REGCLASS}"
    what = literal(f"{name}.{column}")
    return (
        f"IF EXISTS (SELECT 1 FROM pg_catalog.pg_attribute a WHERE a.attrelid {EQ} "
        f"{reg} AND a.attname {EQ} {col} AND a.attacl IS NOT NULL)\n"
        "OR EXISTS (SELECT 1 FROM pg_catalog.pg_depend d JOIN pg_catalog.pg_attribute a "
        f"ON a.attrelid {EQ} d.refobjid AND a.attnum {EQ} d.refobjsubid "
        f"WHERE d.refclassid {EQ} {PG_CLASS} AND d.refobjid {EQ} {reg} "
        f"AND a.attname {EQ} {col} AND d.deptype {EQ} ANY ('{{a,n}}'::pg_catalog.\"char\"[]) "
        f"AND d.classid {NE} 'pg_catalog.pg_attrdef'::pg_catalog.regclass "
        "AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_class s "
        f"WHERE d.classid {EQ} {PG_CLASS} AND s.oid {EQ} d.objid AND s.relkind {EQ} 'S') "
        "AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_constraint n WHERE d.classid "
        f"{EQ} 'pg_catalog.pg_constraint'::pg_catalog.regclass AND n.oid {EQ} d.objid "
        f"AND n.contype {EQ} 'n'){restored}) THEN\n"
        f"  RAISE EXCEPTION 'column % is dropped and added again, which would drop the grants, "
        "constraints, views or triggers on it that mizzle does not manage; this needs a custom "
        f"migration', {what};\n"
        "END IF;\n"
    )


def render(steps: Sequence[Step], *, qualify: bool = False) -> list[Statement]:
    """``qualify`` names public tables and types as ``"public"."t"`` too."""
    token = _QUALIFY.set(qualify)
    try:
        out: list[Statement] = []
        for step in steps:
            if isinstance(step, DropColumn) and step.rebuilt:
                out.append(Statement(_rebuild_guard(step)))
            statement = render_step(step)
            out.append(Statement(escape_backslashes(statement.sql), statement.transactional))
        return out
    finally:
        _QUALIFY.reset(token)
