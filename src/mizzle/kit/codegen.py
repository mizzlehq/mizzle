"""Source generation: ``pull`` (snapshot -> schema module) and ``typegen`` (TypedDicts)."""

from __future__ import annotations

import builtins
import datetime
import decimal
import ipaddress
import keyword
import re
import unicodedata
import uuid
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence

import mizzle
from mizzle import pg
from mizzle.core.naming import Casing, snake_case
from mizzle.core.schema.column import ColumnBase
from mizzle.core.schema.table import Table
from mizzle.core.schema.view import View
from mizzle.core.snapshot import (
    ColumnSnap,
    IndexSnap,
    PolicySnap,
    Snapshot,
    TableSnap,
    sequence_defaults,
)
from mizzle.dialects.postgres.ddl import enum_type

# Names a class body calls (text(), sql(...), one(...)): an attribute of the same name would
# shadow them for the rest of the class, so such columns get a trailing "_" (and name=).
# The decorators of config()/query() and View.query too (K4-15), and the list of
# config()'s annotation, which Python before 3.14 evaluates in the class body.
_RESERVED_ATTRS = {
    *("config", "from_db", "sql", "one", "many", "Column", "Any", *pg.__all__),
    *("classmethod", "override", "query", "blob", "list"),
}

_SIMPLE_TYPES = {
    "integer": "integer",
    "bigint": "bigint",
    "smallint": "smallint",
    "text": "text",
    "boolean": "boolean",
    "real": "real",
    "double precision": "double_precision",
    "date": "date",
    "uuid": "uuid",
    "tsvector": "tsvector",
    "tsquery": "tsquery",
    "bytea": "bytea",
    "inet": "inet",
    "interval": "interval",
    "serial": "serial",
    "bigserial": "bigserial",
    "smallserial": "smallserial",
    "numeric": "numeric",
    "character varying": "varchar",
    "character": "char",
    "cidr": "cidr",
    "macaddr": "macaddr",
    "macaddr8": "macaddr8",
    "bit": "bit",
    "bit varying": "varbit",
    "point": "point",
    "line": "line",
    "vector": "vector",
    "halfvec": "halfvec",
    "sparsevec": "sparsevec",
}


def _identifier(name: str) -> str:
    # Python reads identifiers NFKC-normalized; some \w characters cannot start/continue one.
    ident = re.sub(r"\W", "_", unicodedata.normalize("NFKC", name))
    if not f"a{ident}".isidentifier():
        ident = re.sub(r"[^a-zA-Z0-9_]", "_", ident)
    # __x in a class body is name-mangled to _T__x, and __x__ is Python's (K4-14).
    if not ident or ident[0].isdigit() or ident.startswith("__"):
        ident = f"c_{ident}"
    if keyword.iskeyword(ident) or ident in _RESERVED_ATTRS:
        ident += "_"
    return ident


# Every name the generated module may import, and the builtins: a module-level variable of
# that name (a role named "policy") would shadow it for the code below (K7-8).
_MODULE_NAMES = frozenset(
    {*mizzle.__all__, *pg.__all__, "enum", "final", "override", "Any", *dir(builtins)}
)

# Capitalized names the generated module imports; a class must not shadow them (K9).
_RESERVED_CLASSES = {"Table", "View", "QueryBuilder", "Column", "Constraint", "Any"}


def _class_name(name: str) -> str:
    # Upper-case only the first letter of each part: NotificationStatus stays as it is.
    parts = re.split(r"[^a-zA-Z0-9]+", name)
    ident = "".join(part[0].upper() + part[1:] for part in parts if part) or "T"
    # A leading digit ("2e") or a capitalized keyword ("None") is not a class name (C26).
    if ident[0].isdigit():
        ident = f"T{ident}"
    reserved = keyword.iskeyword(ident) or ident in _RESERVED_CLASSES  # "table" (K9)
    return f"{ident}_" if reserved else ident


def _unique(cls: str, taken: Collection[str]) -> str:
    """``cls``, or ``cls2``, ``cls3``... if taken: T, t and t_ all map to T (K9)."""
    base, n = cls, 2
    while cls in taken:
        cls, n = f"{base}{n}", n + 1
    return cls


def _idents(
    names: Iterable[str], taken: set[str], ident: Callable[[str], str] = _identifier
) -> dict[str, str]:
    """name -> ``ident(name)`` made unique in ``taken`` (which it extends); a name that is
    already its identifier keeps it, so a_b stays a_b and "a-b" gets a_b2 (K4-6, K4-15)."""
    names = list(names)
    out: dict[str, str] = {}
    for exact in (True, False):
        for name in names:
            if name not in out and (ident(name) == name) == exact:
                out[name] = _unique(ident(name), taken)
                taken.add(out[name])
    return {name: out[name] for name in names}


def _member(value: str) -> str:
    """An enum member name: upper case, and never _sunder_ or __private (K4-6)."""
    name = _identifier(value.upper()).upper()
    return f"M{name}" if name.startswith("_") else name


def _words(name: str) -> list[str]:
    """``teamMember``, ``team_member`` and ``TeamMember`` -> ``["team", "member"]``."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name)
    # Letters of any script (S10: a table named 用户 had no ASCII words: IndexError).
    return [w.lower() for w in re.split(r"[\W_]+", spaced) if w] or ["related"]


def _styled(words: list[str], camel: bool) -> str:
    if not camel:
        return "_".join(words)
    return words[0] + "".join(w.capitalize() for w in words[1:]) if words else ""


def _plural(word: str) -> str:
    """Simple English plural; names that already end in s are kept (users, posts)."""
    if word.endswith("s"):
        return word
    if re.search(r"[^aeiou]y$", word):
        return word[:-1] + "ies"
    if re.search(r"(x|z|ch|sh)$", word):
        return word + "es"
    return word + "s"


def _singular(word: str) -> str:
    """Undo _plural for table names (users -> user, categories -> category, status kept)."""
    if word.endswith("ies") and len(word) > 3:
        return word[:-3] + "y"
    if re.search(r"(x|z|ch|sh)es$", word):
        return word[:-2]
    if word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def _is_camel(columns: Sequence[str]) -> bool:
    """Whether a table names its columns in camelCase (createdAt) rather than snake_case."""
    return any(re.search(r"[a-z][A-Z]", c) for c in columns) and not any("_" in c for c in columns)


# A foreign key column named after what it points to: userId, user_id, userID -> "user".
_FK_SUFFIX = re.compile(r"^(.*[a-zA-Z0-9])(?:_id|Id|ID)$")


def _sql(text: str) -> str:
    """A ``sql("...")`` call; without values, sql() takes its text literally."""
    return f"sql({text!r})"


class _SchemaWriter:
    def __init__(
        self, snapshot: Snapshot, source: str = "`mizzle pull`", casing: Casing | None = None
    ) -> None:
        self.source: str = source
        self.casing: Casing | None = casing
        self.snapshot: Snapshot = snapshot
        self.default_schema: str = {"sqlite": "main", "mysql": "default"}.get(
            snapshot["dialect"], "public"
        )
        self.pg_imports: set[str] = set()
        self.given_names: Mapping[str, str] = {}
        self.uuids: Collection[tuple[str, str, str]] = ()
        self.enum_classes: dict[str, str] = {}  # db type name -> class name
        self.enum_values: dict[str, list[str]] = {}  # db type name -> values
        self.enum_names: dict[str, tuple[str, str]] = {}  # db type name -> (schema, name)
        self.enum_members: dict[str, dict[str, str]] = {}  # db type name -> value -> member
        self.used_enums: set[str] = set()  # db type names a column uses (K4-5)
        self.taken: set[str] = set()  # module-level names: classes and variables (K4-12)
        self.table_classes: dict[str, str] = {}  # "schema.table" -> class name
        self.attrs: dict[str, dict[str, str]] = {}  # "schema.table" -> column -> attribute
        self.uses_any: bool = False
        self.uses_relations: set[str] = set()
        self.relations: dict[str, list[str]] = {}  # "schema.table" -> relation lines

    def attr(self, column: str) -> str:
        """A column's attribute name; an enum class used in the class body is not shadowed."""
        name = _identifier(column)
        # Keep SQLite's untyped() builder and the builtin in json[object]() visible.
        if name in ("object", "untyped") and self.snapshot["dialect"] == "sqlite":
            return f"{name}_"
        return f"{name}_" if name in self.enum_classes.values() else name

    def attrs_of(self, columns: Iterable[str]) -> dict[str, str]:
        """Column -> attribute, unique in the class (K4-15)."""
        return _idents(columns, {*self.enum_classes.values(), *_RESERVED_ATTRS}, self.attr)

    def name_kwarg(self, attr: str, column: str) -> str:
        """``name=`` when the attribute, under the config's casing, is not the column (F13)."""
        named = snake_case(attr) if self.casing == "snake_case" else attr
        return f"name={column!r}" if named != column else ""

    def var(self, name: str) -> str:
        """A module-level variable for an object, unique in the module (K4-12)."""
        var = _unique(_identifier(name), self.taken | _MODULE_NAMES)
        self.taken.add(var)
        return var

    def factory(self, sql_type: str, kwargs: str, *, custom: bool = False) -> str:
        if self.snapshot["dialect"] == "mysql":
            return self.mysql_factory(sql_type, kwargs)
        if self.snapshot["dialect"] == "sqlite":
            from mizzle.dialects.sqlite.types import builder_name

            builder = builder_name(sql_type)
            if builder is None:
                self.pg_imports.add("custom")
                return f"custom({sql_type!r}{', ' + kwargs if kwargs else ''})"
            if builder == "timestamptz":
                builder = "timestamp"
                kwargs = "tz=True" + (", " + kwargs if kwargs else "")
            self.pg_imports.add(builder)
            if builder == "json":
                builder = "json[object]"
            return f"{builder}({kwargs})"
        if custom:
            self.pg_imports.add("custom")
            return f"custom({sql_type!r}{', ' + kwargs if kwargs else ''})"
        if sql_type.endswith("[]"):
            item = self.factory(sql_type[:-2], "")
            if item.startswith("custom("):  # an array of another type: custom() as a whole
                return self.factory(sql_type[:-2] + "[]", kwargs, custom=True)
            self.pg_imports.add("array")
            return f"array({item}{', ' + kwargs if kwargs else ''})"
        if sql_type in self.enum_classes:
            self.used_enums.add(sql_type)
            self.pg_imports.add("pg_enum")
            cls = self.enum_classes[sql_type]
            schema, name = self.enum_names[sql_type]
            extra = f", schema={schema!r}" if schema != "public" else ""
            extra += f", {kwargs}" if kwargs else ""
            return f"pg_enum({cls}, type_name={name!r}{extra})"
        if sql_type in ("jsonb", "json"):
            self.pg_imports.add(sql_type)
            self.uses_any = True
            return f"{sql_type}[Any]({kwargs})"
        if match := re.fullmatch(
            r"(timestamp|time)(?:\((\d+)\))? (with|without) time zone", sql_type
        ):
            fn = match.group(1)
            self.pg_imports.add(fn)
            args = ["tz=True"] if match.group(3) == "with" else []
            if match.group(2) is not None:
                args.append(f"precision={match.group(2)}")
            return f"{fn}({', '.join([*args, kwargs] if kwargs else args)})"
        if match := re.fullmatch(
            r"(character varying|character|numeric|vector|halfvec|sparsevec|bit|varbit|bit varying)"
            r"\((\d+(?:,-?\d+)?)\)",
            sql_type,
        ):
            fn = _SIMPLE_TYPES[match.group(1)]
            self.pg_imports.add(fn)
            numbers = match.group(2).replace(",", ", ")
            return f"{fn}({numbers}{', ' + kwargs if kwargs else ''})"
        # A vector type without a size has no builder call (S11): custom() below.
        if sql_type in _SIMPLE_TYPES and sql_type not in ("vector", "halfvec", "sparsevec"):
            fn = _SIMPLE_TYPES[sql_type]
            self.pg_imports.add(fn)
            return f"{fn}({kwargs})"
        # Domains, composites, ranges, extension types...: the type as the database prints it.
        return self.factory(sql_type, kwargs, custom=True)

    def mysql_factory(self, sql_type: str, kwargs: str) -> str:
        from mizzle.dialects.mysql.types import builder

        if sql_type in self.enum_classes:
            name, args = "mysql_enum", [self.enum_classes[sql_type]]
        else:
            name, args = builder(sql_type)
        self.pg_imports.add(name)
        call = "json[object]" if name == "json" else name
        return f"{call}({', '.join([*args, kwargs] if kwargs else args)})"

    def mysql_enums(self) -> list[str]:
        """A class for each list of ENUM labels. MySQL has no name for it: the first column
        that uses it gives one."""
        from mizzle.dialects.mysql.migrations import enum_labels

        code: list[str] = []
        for table in self.snapshot["tables"].values():
            for column in table["columns"].values():
                sql_type = column["type"]
                labels = enum_labels(sql_type)
                if labels is None or sql_type in self.enum_classes:
                    continue
                owner = _singular(_words(table["name"])[-1])
                name = self.given_names.get(sql_type, f"{owner}_{column['name']}")
                cls = _unique(_class_name(name), self.taken)
                self.taken.add(cls)
                self.enum_classes[sql_type] = cls
                self.used_enums.add(sql_type)
                self.enum_values[sql_type] = labels
                names = self.enum_members[sql_type] = _idents(labels, set(), _member)
                members = "\n".join(f"    {names[v]} = {v!r}" for v in labels)
                code.append(f"class {cls}(enum.StrEnum):\n{members}")
        return code

    def column(self, table: TableSnap, column: ColumnSnap, attr: str) -> str:
        kwargs = self.name_kwarg(attr, column["name"])
        if (table["schema"], table["name"], column["name"]) in self.uuids:
            self.pg_imports.add("uuid")
            code = f"uuid({kwargs})"
        else:
            code = self.factory(column["type"], kwargs)
        if collation := column.get("collation"):
            code += f".collate({collation!r})"
        if comment := column.get("comment"):
            code += f".comment({comment!r})"
        tname, cname = table["name"], column["name"]
        pk = table["primary_key"]
        is_pk = pk is not None and pk["columns"] == [cname] and pk["name"] == f"{tname}_pkey"
        identity = column.get("identity")
        if is_pk and pk is not None and column["not_null"]:
            pk_opts = ", ".join(
                f"{opt}=True" for opt in ("deferrable", "initially_deferred") if pk.get(opt)
            )
            code += f".primary_key({pk_opts})" if pk_opts else ".primary_key()"
        elif (
            column["not_null"]
            and identity is None
            and column["type"] not in ("serial", "bigserial", "smallserial")
            and not column["type"].endswith(" auto_increment")
        ):
            code += ".not_null()"
        if identity is not None:
            fn = "always" if identity["always"] else "by_default"
            seq: list[str] = []
            increment = identity["increment"]
            if increment != 1:
                seq.append(f"increment={increment}")
            low, high = sequence_defaults(column["type"], increment)
            low, high = identity.get("min_value", low), identity.get("max_value", high)
            if identity["start"] != (low if increment > 0 else high):
                seq.append(f"start={identity['start']}")
            for option, value in (
                ("min_value", identity.get("min_value")),
                ("max_value", identity.get("max_value")),
                ("cache", identity.get("cache")),
                ("cycle", identity.get("cycle")),
            ):
                if value is not None:
                    seq.append(f"{option}={value!r}")
            code += f".generated_{fn}_as_identity({', '.join(seq)})"
        if generated := column.get("generated"):
            stored = "" if generated["stored"] else ", stored=False"
            code += f".generated_always_as({_sql(generated['expression'])}{stored})"
        unique = table["uniques"].get(f"{tname}_{cname}_key")
        if unique is not None and unique["columns"] == [cname]:
            u_opts: list[str] = []
            if unique.get("nulls_not_distinct"):
                u_opts.append("nulls_not_distinct=True")
            u_opts += [
                f"{opt}=True" for opt in ("deferrable", "initially_deferred") if unique.get(opt)
            ]
            code += f".unique({', '.join(u_opts)})" if u_opts else ".unique()"
        if column["default"] is not None:
            code += f".default({self.default(column)})"
        if column.get("on_update"):
            code += ".on_update_now()"
        fk = table["foreign_keys"].get(f"{tname}_{cname}_fkey")
        if fk is not None and fk["columns"] == [cname] and len(fk["ref_columns"]) == 1:
            target = self.table_classes.get(f"{fk['ref_schema']}.{fk['ref_table']}")
            if target is not None:
                ref_attr = self.attrs[f"{fk['ref_schema']}.{fk['ref_table']}"][fk["ref_columns"][0]]
                options = "".join(
                    f", {opt}={fk[opt]!r}" for opt in ("on_delete", "on_update") if fk[opt]
                )
                options += "".join(
                    f", {opt}=True"
                    for opt in ("deferrable", "initially_deferred", "not_valid")
                    if fk.get(opt)
                )
                code += f".references(lambda: {target}.{ref_attr}{options})"
        return code

    def default(self, column: ColumnSnap) -> str:
        """An enum member for a literal enum default ('UNREAD'), else raw SQL."""
        default = column["default"]
        assert default is not None
        cls = self.enum_classes.get(column["type"])
        if self.snapshot["dialect"] == "mysql":
            from mizzle.dialects.mysql.text import one_form, skip, unquote

            text = one_form(default)
            if text.startswith("'") and skip(text, 0) == len(text):
                value = unquote(text)
                if cls is not None and value in self.enum_values[column["type"]]:
                    return f"{cls}.{self.enum_members[column['type']][value]}"
                if column["type"] == "tinyint(1)" and value in ("0", "1"):
                    return repr(value == "1")
                if column["type"].startswith(("int", "bigint", "smallint")) and value.isdigit():
                    return value
                if re.match(r"(var)?char|(tiny|medium|long)?text", column["type"]):
                    return repr(value)
            return _sql(text)
        match = re.fullmatch(r"'((?:[^']|'')*)'(?:::(.+))?", default)
        # A label alone or cast right to this enum; 'abc'::varchar(1)::status is 'a' (S23).
        # A cast to integer differs from one to the enum "integer" (S32).
        if cls is not None and match is not None and match.group(2) in (None, column["type"]):
            value = match.group(1).replace("''", "'")
            if value in self.enum_values[column["type"]]:
                return f"{cls}.{self.enum_members[column['type']][value]}"
        return _sql(default)

    def add_relations(self) -> None:
        """``one()`` for every foreign key to a pulled table, and the reverse ``many()``
        (or ``one()`` when the key columns are unique) on the table it points to.

        Names are guesses from the key column (userId -> user) and the referencing table
        (comment -> comments); rename freely, queries only depend on the columns."""
        tables = self.snapshot["tables"]
        taken = {k: {*self.attrs[k].values(), *_RESERVED_ATTRS} for k in tables}
        camel = {k: _is_camel(list(t["columns"])) for k, t in tables.items()}

        def claim(key: str, name: str, fallback: str) -> str:
            name = _identifier(name)
            for candidate in (
                name,
                _identifier(
                    f"{name}_{fallback}"
                    if not camel[key]
                    else name + fallback[:1].upper() + fallback[1:]
                ),
            ):
                if candidate not in taken[key]:
                    taken[key].add(candidate)
                    return candidate
            n = 2
            while f"{name}{n}" in taken[key]:
                n += 1
            taken[key].add(f"{name}{n}")
            return f"{name}{n}"

        links = [
            (k, fk)
            for k, t in tables.items()
            for fk in t["foreign_keys"].values()
            if f"{fk['ref_schema']}.{fk['ref_table']}" in self.table_classes
        ]
        pair_count: dict[tuple[str, str], int] = {}
        for k, fk in links:
            pair = (k, f"{fk['ref_schema']}.{fk['ref_table']}")
            pair_count[pair] = pair_count.get(pair, 0) + 1

        for k, fk in links:
            target = f"{fk['ref_schema']}.{fk['ref_table']}"
            source_cls, target_cls = self.table_classes[k], self.table_classes[target]
            source_words = _words(tables[k]["name"])
            source_words[-1] = _singular(source_words[-1])
            target_words = _words(tables[target]["name"])
            target_words[-1] = _singular(target_words[-1])
            single = fk["columns"][0] if len(fk["columns"]) == 1 else None
            stem = _FK_SUFFIX.match(single) if single else None
            # userId -> user; a key column without an Id suffix (author) is itself a column
            # name, so claim() falls back to author_user.
            one_name = claim(
                k,
                stem.group(1) if stem else (single or _styled(target_words, camel[k])),
                _styled(target_words, camel[k]),
            )
            ambiguous = pair_count[(k, target)] > 1 or k == target
            rel = f", relation_name={one_name!r}" if ambiguous else ""
            fields = ", ".join(f"{source_cls}.{self.attrs[k][c]}" for c in fk["columns"])
            refs = ", ".join(f"{target_cls}.{self.attrs[target][c]}" for c in fk["ref_columns"])
            self.relations.setdefault(k, []).append(
                f"{one_name} = one(lambda: {target_cls}, fields=lambda: [{fields}], "
                f"references=lambda: [{refs}]{rel})"
            )

            key_columns = sorted(fk["columns"])
            table = tables[k]
            pk = table["primary_key"]
            unique = (
                (pk is not None and sorted(pk["columns"]) == key_columns)
                or any(sorted(u["columns"]) == key_columns for u in table["uniques"].values())
                or any(
                    i["unique"]
                    and not i["where"]
                    and "expression" not in i
                    and sorted(i["columns"]) == key_columns
                    for i in table["indexes"].values()
                )
            )
            back = source_words if unique else [*source_words[:-1], _plural(source_words[-1])]
            if ambiguous:
                back = [*back, "by", *_words(one_name)]
            back_name = claim(
                target, _styled(back, camel[target]), _styled(source_words, camel[target])
            )
            kind = "one" if unique else "many"
            self.uses_relations |= {"one", kind}
            self.relations.setdefault(target, []).append(
                f"{back_name} = {kind}(lambda: {source_cls}{rel})"
            )

    def config_items(self, table: TableSnap, attrs: dict[str, str]) -> list[str]:
        tname = table["name"]
        items: list[str] = []

        def cols(names: Sequence[str]) -> str:
            return ", ".join(f"cls.{attrs[n]}" for n in names)

        def flags(snap: Mapping[str, object], names: Sequence[str]) -> str:
            return "".join(f", {n}=True" for n in names if snap.get(n))

        pk = table["primary_key"]
        if pk is not None and not (
            len(pk["columns"]) == 1
            and pk["name"] == f"{tname}_pkey"
            and table["columns"][pk["columns"][0]]["not_null"]
        ):
            defer = flags(pk, ("deferrable", "initially_deferred"))
            items.append(f"primary_key({cols(pk['columns'])}, name={pk['name']!r}{defer})")
        for u in table["uniques"].values():
            if not (len(u["columns"]) == 1 and u["name"] == f"{tname}_{u['columns'][0]}_key"):
                flag = ", nulls_not_distinct=True" if u.get("nulls_not_distinct") else ""
                flag += flags(u, ("deferrable", "initially_deferred"))
                items.append(f"unique({cols(u['columns'])}, name={u['name']!r}{flag})")
        for fk in table["foreign_keys"].values():
            col = fk["columns"][0]
            if len(fk["columns"]) == 1 and fk["name"] == f"{tname}_{col}_fkey":
                continue  # written as .references()
            ref_key = f"{fk['ref_schema']}.{fk['ref_table']}"
            target = self.table_classes.get(ref_key)
            if target is None:
                # Names come from the database: repr() keeps them on one escaped line.
                items.append(f"# foreign key {fk['name']!r} references {ref_key!r}, not pulled")
                continue
            refs = ", ".join(f"{target}.{self.attrs[ref_key][c]}" for c in fk["ref_columns"])
            options = "".join(f", {o}={fk[o]!r}" for o in ("on_delete", "on_update") if fk[o])
            options += flags(fk, ("deferrable", "initially_deferred", "not_valid"))
            items.append(
                f"foreign_key([{cols(fk['columns'])}], lambda: [{refs}], "
                f"name={fk['name']!r}{options})"
            )
        for c in table["checks"].values():
            not_valid = ", not_valid=True" if c.get("not_valid") else ""
            items.append(f"check({c['name']!r}, {_sql(c['expression'])}{not_valid})")
        make = _mysql_index_item if self.snapshot["dialect"] == "mysql" else _index_item
        items += [make(i, attrs) for i in table["indexes"].values()]
        if rls := table.get("rls"):
            args = [] if rls["enabled"] else ["enabled=False"]
            items.append(f"rls({', '.join([*args, 'force=True'] if rls['force'] else args)})")
        items += [_policy_item(p) for p in table.get("policies", {}).values()]
        return items

    def view(self, k: str, cls: str) -> str:
        view = self.snapshot.get("views", {})[k]
        kw = f"name={view['name']!r}"
        if view["schema"] != "public":
            kw += f", schema={view['schema']!r}"
        if view["materialized"]:
            kw += ", materialized=True"
        for option in ("security_invoker", "security_barrier"):  # (K6)
            if view.get(option):
                kw += f", {option}=True"
        if check := view.get("check_option"):
            kw += f", check_option={check!r}"
        attrs = self.attrs_of(view["columns"])
        lines = ["@final", f"class {cls}(View, {kw}):"]
        for cname, column in view["columns"].items():
            kwargs = self.name_kwarg(attrs[cname], cname)
            not_null = ".not_null()" if column["not_null"] else ""
            lines.append(f"    {attrs[cname]} = {self.factory(column['type'], kwargs)}{not_null}")
        lines += [
            "",
            "    @classmethod",
            "    @override",
            "    def query(cls, db: QueryBuilder):",
            f"        return {_sql(view['definition'])}",
        ]
        items = [_index_item(i, attrs) for i in view.get("indexes", {}).values()]
        if items:
            body = "".join(f"            {i},\n" for i in items)
            lines += [
                "",
                "    @classmethod",
                "    @override",
                "    def config(cls) -> list[Constraint]:",
                "        return [\n" + body + "        ]",
            ]
        return "\n".join(lines)

    def render(self) -> str:
        enums_code = self.mysql_enums() if self.snapshot["dialect"] == "mysql" else []
        for enum in self.snapshot["enums"].values():
            cls = _class_name(enum["name"])
            if cls in self.enum_classes.values():
                cls = _class_name(f"{enum['schema']}_{enum['name']}")
            cls = _unique(cls, self.taken)
            self.taken.add(cls)
            sql_type = enum_type(enum["schema"], enum["name"])
            self.enum_classes[sql_type] = cls
            self.enum_values[sql_type] = list(enum["values"])
            self.enum_names[sql_type] = (enum["schema"], enum["name"])
            names = self.enum_members[sql_type] = _idents(enum["values"], set(), _member)
            members = [f"    {names[v]} = {v!r}" for v in enum["values"]]
            enums_code.append(f"class {cls}(enum.StrEnum):\n" + "\n".join(members or ["    pass"]))

        for k, table in self.snapshot["tables"].items():
            name = _class_name(table["name"])
            if name in self.table_classes.values() or name in self.enum_classes.values():
                name = _class_name(f"{table['schema']}_{table['name']}")
            name = _unique(name, self.taken)
            self.taken.add(name)
            self.table_classes[k] = name
            self.attrs[k] = self.attrs_of(table["columns"])
        self.add_relations()

        tables_code: list[str] = []
        uses_config: set[str] = set()
        has_config = False
        for k, table in self.snapshot["tables"].items():
            attrs = self.attrs[k]
            kw = f"name={table['name']!r}"
            if table["schema"] != self.default_schema:
                kw += f", schema={table['schema']!r}"
            if comment := table.get("comment"):
                kw += f", comment={comment!r}"
            if table.get("unlogged"):
                kw += ", unlogged=True"
            if options := table.get("options"):
                kw += f", storage={options!r}"
            lines = ["@final", f"class {self.table_classes[k]}(Table, {kw}):"]
            for cname, column in table["columns"].items():
                lines.append(f"    {attrs[cname]} = {self.column(table, column, attrs[cname])}")
            if relations := self.relations.get(k):
                # Forward one(..., fields=...) first, then the reverse sides.
                relations = sorted(relations, key=lambda r: "fields=" not in r)
                lines += ["", *(f"    {r}" for r in relations)]
            items = self.config_items(table, attrs)
            if items:
                for maker in (
                    "primary_key",
                    "unique",
                    "foreign_key",
                    "check",
                    "unique_index",
                    "index",
                    "rls",
                    "policy",
                ):
                    if any(i.startswith(f"{maker}(") for i in items):
                        uses_config.add(maker)
                body = "".join(
                    f"            {i}\n" if i.startswith("#") else f"            {i},\n"
                    for i in items
                )
                has_config = True
                lines += [
                    "",
                    "    @classmethod",
                    "    @override",
                    "    def config(cls) -> list[Constraint]:",
                    "        return [\n" + body + "        ]",
                ]
            tables_code.append("\n".join(lines))

        for k, view in self.snapshot.get("views", {}).items():
            cls = _class_name(view["name"])
            if cls in self.taken:
                cls = _class_name(f"{view['schema']}_{view['name']}_view")
            cls = _unique(cls, self.taken)
            self.taken.add(cls)
            tables_code.append(self.view(k, cls))
            for i in view.get("indexes", {}).values():
                uses_config.add("unique_index" if i["unique"] else "index")
                has_config = True

        # An enum no column uses is declared on its own, or generate drops it (K4-5).
        unused_enums: list[str] = []
        for sql_type, cls in self.enum_classes.items():
            if sql_type not in self.used_enums:
                schema, name = self.enum_names[sql_type]
                extra = f", schema={schema!r}" if schema != "public" else ""
                self.pg_imports.add("pg_enum")
                unused_enums.append(
                    f"{self.var(f'e_{name}')} = pg_enum({cls}, type_name={name!r}{extra})"
                )

        # The roles the schema manages (pull --update reads them), or generate drops them (K6-8).
        roles_code: list[str] = []
        for r in self.snapshot.get("roles", {}).values():
            flags = [
                ("login", r["login"], False),
                ("create_db", r["create_db"], False),
                ("create_role", r["create_role"], False),
                ("inherit", r["inherit"], True),
            ]
            opts = "".join(f", {o}={v!r}" for o, v, default in flags if v != default)
            roles_code.append(f"{self.var(r['name'])} = role({r['name']!r}{opts})")

        # The source names a file: only plain characters, so it cannot end the docstring.
        source = re.sub(r"[^\w .`/-]", "_", self.source)
        header = [f'"""Generated by {source}. Review before committing."""', ""]
        if enums_code:
            header.append("import enum")
        typing_names: set[str] = {"final"}
        views = bool(self.snapshot.get("views"))
        if self.uses_any:
            typing_names.add("Any")
        if has_config or views:  # config() and query() methods are marked @override
            typing_names.add("override")
        header.append(f"from typing import {', '.join(sorted(typing_names))}")
        header.append("")
        blocks = [
            *roles_code,
            *enums_code,
            *unused_enums,
            *tables_code,
        ]
        body = "\n\n\n".join(blocks)
        mizzle_names: set[str] = {
            "Table",
            *(["desc"] if re.search(r"\bdesc\(", body) else []),
            *(["sql"] if re.search(r"\bsql\(", body) else []),  # unused imports fail strict checks
            *uses_config,
            *self.uses_relations,
            *(["role"] if roles_code else []),
        }
        if views:
            mizzle_names |= {"View", "QueryBuilder"}
        if has_config:
            mizzle_names.add("Constraint")
        header.append(f"from mizzle import {', '.join(sorted(mizzle_names))}")
        if self.pg_imports:
            module = {"sqlite": "sqlite", "mysql": "mysql"}.get(self.snapshot["dialect"], "pg")
            header.append(f"from mizzle.{module} import {', '.join(sorted(self.pg_imports))}")
        return "\n".join(header) + "\n\n\n" + body + "\n"


def _index_item(i: IndexSnap, attrs: dict[str, str]) -> str:
    fn = "unique_index" if i["unique"] else "index"
    flag = ", nulls_not_distinct=True" if i.get("nulls_not_distinct") else ""
    keys = (
        _sql(i["expression"])
        if "expression" in i
        else ", ".join(f"cls.{attrs[n]}" for n in i["columns"])
    )
    code = f"{fn}({i['name']!r}{flag})"
    opclasses = i.get("opclasses", [])
    opclass: str | list[str | None] | None = opclasses[0] if opclasses else None
    if len(set(opclasses)) > 1:
        opclass = opclasses
    if "method" in i or opclass:
        method = i.get("method", "btree")
        code += f".using({method!r}{f', {opclass!r}' if opclass else ''})"
    code += f".on({keys})"
    if storage := i.get("options"):
        plain = not any(map(keyword.iskeyword, storage))
        given = ", ".join(f"{k}={v!r}" for k, v in storage.items())
        code += f".with_({given if plain else f'**{dict(storage)!r}'})"
    if i["where"]:
        code += f".where({_sql(i['where'])})"
    return code


def _mysql_index_item(i: IndexSnap, attrs: dict[str, str]) -> str:
    from mizzle.dialects.mysql.introspect import index_parts

    if "expression" not in i:
        return _index_item(i, attrs)
    keys: list[str] = []
    for text, plain, descending in index_parts(i["expression"]):
        item = f"cls.{attrs[text]}" if plain else _sql(text)
        keys.append(f"desc({item})" if descending else item)
    return f"{'unique_index' if i['unique'] else 'index'}({i['name']!r}).on({', '.join(keys)})"


def _policy_item(p: PolicySnap) -> str:
    args = [repr(p["name"])]
    if p["command"] != "all":
        args.append(f"for_={p['command']!r}")
    if p["roles"] != ["public"]:
        args.append(f"to={p['roles']!r}")
    if p["using"] is not None:
        args.append(f"using={_sql(p['using'])}")
    if p["with_check"] is not None:
        args.append(f"with_check={_sql(p['with_check'])}")
    if not p["permissive"]:
        args.append('as_="restrictive"')
    return f"policy({', '.join(args)})"


def render_schema_module(
    snapshot: Snapshot,
    source: str = "`mizzle pull`",
    casing: Casing | None = None,
    enum_names: Mapping[str, str] | None = None,
    uuids: Collection[tuple[str, str, str]] = (),
) -> str:
    """``enum_names`` and ``uuids`` (schema, table, column): the names of MySQL's ENUM types
    and its uuid() columns, which the database does not keep."""
    writer = _SchemaWriter(snapshot, source, casing)
    writer.uuids = uuids
    writer.given_names = enum_names or {}
    return writer.render()


# -- typegen --------------------------------------------------------------------------

_PY_TYPES: dict[type[object], str] = {
    object: "object",  # custom() without py_type
    int: "int",
    str: "str",
    bool: "bool",
    float: "float",
    bytes: "bytes",
    decimal.Decimal: "decimal.Decimal",
    datetime.datetime: "datetime.datetime",
    datetime.date: "datetime.date",
    datetime.time: "datetime.time",
    datetime.timedelta: "datetime.timedelta",
    uuid.UUID: "uuid.UUID",
    ipaddress.IPv4Address: "ipaddress.IPv4Address",
    ipaddress.IPv6Address: "ipaddress.IPv6Address",
    ipaddress.IPv4Interface: "ipaddress.IPv4Interface",
    ipaddress.IPv6Interface: "ipaddress.IPv6Interface",
    ipaddress.IPv4Network: "ipaddress.IPv4Network",
    ipaddress.IPv6Network: "ipaddress.IPv6Network",
}


# What a type of these modules can start with.
_TYPE_NAMES = {
    *(name.partition(".")[0] for name in _PY_TYPES.values()),
    *("Any", "NotRequired", "dict", "list"),
}
_VECTOR = re.compile(r"(?:vector|halfvec)\(\d+\)")


def _py_type(column: ColumnBase, imports: set[str], enum_name: Callable[[type], str]) -> str:
    if column.item is not None:
        base = f"list[{_py_type(column.item, imports, enum_name)}]"
    elif column.enum is not None:
        base = enum_name(column.enum)
    elif _VECTOR.fullmatch(column.sql_type):
        base = "list[float]"
    elif column.sql_type.startswith("sparsevec("):
        base = "dict[int, float]"
    elif column.accepts is None or list in column.accepts:
        base = "list[Any]" if column.accepts else "Any"
    else:
        # The first accepted type is the column's own; extra ones (int for float) are leniency.
        # inet and cidr hold any of their address types, of both IP versions (C37).
        kinds = (
            column.accepts if column.accepts[0].__module__ == "ipaddress" else column.accepts[:1]
        )
        base = " | ".join(_PY_TYPES.get(kind, "Any") for kind in kinds)
    for module in ("decimal", "datetime", "uuid", "ipaddress"):
        if base.startswith(f"{module}."):
            imports.add(f"import {module}")
    return f"{base} | None" if column.nullable else base


def render_types_module(tables: Sequence[type[Table]]) -> str:
    """TypedDicts for a table's values: ``<Name>Row`` for a full selected row (including
    generated columns), and ``<Name>Insert`` / ``<Name>Update`` for writes. Use them with
    ``db.insert(Users).values(UsersInsert(...))`` and
    ``select({...}).as_rows(UsersRow)`` to name the shape a select returns.

    Views are left out: read them through queries, never write them."""
    imports: set[str] = set()
    blocks: list[str] = []
    names = Counter(t.__name__ for t in tables if not issubclass(t, View))
    taken = set(names)
    models: list[tuple[type[Table], str]] = []
    for table in tables:
        if issubclass(table, View):  # read through queries, never written
            continue
        name = table.__name__
        if names[name] > 1:
            schema = table.__table__.schema or "public"
            name = _unique(_class_name(schema) + name, taken)
            taken.add(name)
        models.append((table, name))

    # Both imported names and generated classes live in one module (S53).
    reserved = {name + suffix for _, name in models for suffix in ("Row", "Insert", "Update")}
    reserved.update({"Any", "NotRequired", "TypedDict", "decimal", "datetime", "uuid", "ipaddress"})
    # In a class body, a column hides a type of the same name for the lines after it.
    attrs = {attr for table, _ in models for attr in table.__table__.columns}
    reserved |= attrs
    hidden = {name: _unique(name, reserved) for name in sorted(attrs & _TYPE_NAMES)}
    reserved.update(hidden.values())
    hides = re.compile(rf"(?<![\w.])(?:{'|'.join(hidden)})(?!\w)")
    used: set[str] = set()

    def visible(written: str) -> str:
        def alias(match: re.Match[str]) -> str:
            used.add(match[0])
            return hidden[match[0]]

        return hides.sub(alias, written) if hidden else written

    aliases: dict[tuple[str, str], str] = {}

    def enum_name(cls: type) -> str:
        # Nested enums share the import of their outer class (C37).
        top, dot, rest = cls.__qualname__.partition(".")
        key = (cls.__module__, top)
        if key not in aliases:
            alias = aliases[key] = _unique(top, reserved)
            reserved.add(alias)
            suffix = f" as {alias}" if alias != top else ""
            imports.add(f"from {cls.__module__} import {top}{suffix}")
        return aliases[key] + dot + rest

    for table, name in models:
        columns = table.__table__.columns
        row = [f"class {name}Row(TypedDict):"]
        insert = [f"class {name}Insert(TypedDict):"]
        update = [f"class {name}Update(TypedDict, total=False):"]
        for attr, column in columns.items():
            py = visible(_py_type(column, imports, enum_name))
            row.append(f"    {attr}: {py}")
            if column.read_only:  # generated columns: the database writes them
                continue
            value = py if column.required_on_insert else f"{visible('NotRequired')}[{py}]"
            insert.append(f"    {attr}: {value}")
            update.append(f"    {attr}: {py}")
        if len(insert) == 1:  # a table made entirely of generated columns
            insert.append("    pass")
            update.append("    pass")
        blocks += ["\n".join(row), "\n".join(insert), "\n".join(update)]
    body = "\n\n\n".join(blocks)
    # Only what the body uses: strict checkers flag unused imports.
    typing = [
        f"{n} as {hidden[n]}" if n in used else n
        for n in ("Any", "NotRequired")
        if n in used or re.search(rf"\b{n}\b(?!:)", body)
    ]
    modules = {i.removeprefix("import ") for i in imports if i.startswith("import ")}
    head = [
        '"""Generated by `mizzle typegen`. Do not edit; rerun `mizzle typegen` instead."""',
        "",
        *(f"import {m} as {hidden[m]}" if m in used else f"import {m}" for m in sorted(modules)),
        f"from typing import {', '.join([*typing, 'TypedDict'])}",
        *sorted(i for i in imports if i.startswith("from ")),
    ]
    if builtin := sorted(used - modules - {"Any", "NotRequired"}):
        head += ["", *(f"{hidden[n]} = {n}" for n in builtin)]
    return "\n".join(head) + "\n\n\n" + body + "\n"
