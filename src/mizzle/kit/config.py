"""Kit configuration: ``mizzle.toml``, or ``[tool.mizzle]`` in ``pyproject.toml``.

schema = "app.db.schema"      # module(s) holding Table classes
out = "migrations"
dialect = "postgresql"
url_env = "DATABASE_URL"      # the URL is read from the environment, never the file
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from mizzle.core.errors import MigrationError
from mizzle.core.naming import Casing
from mizzle.core.schema.column import ColumnBase
from mizzle.core.schema.constraints import Role
from mizzle.core.schema.table import Table
from mizzle.core.sql.alias import TableAlias
from mizzle.dialects.base import Dialect
from mizzle.dialects.postgres import PostgresDialect

# A module-level pg_enum(...) column declares an enum type no table uses (K4-5).
type SchemaObject = Role | ColumnBase

_KEYS = {
    "schema",
    "out",
    "dialect",
    "url_env",
    "casing",
    "schema_filter",
    "migrations_schema",
    "seed",
}


@dataclass(frozen=True)
class Config:
    root: Path
    schema: list[str]
    out: Path
    dialect_name: str = "postgresql"
    url_env: str = "DATABASE_URL"
    casing: Casing | None = None
    schema_filter: list[str] = field(default_factory=lambda: ["public"])
    migrations_schema: str = "public"
    seed: Path = field(default_factory=lambda: Path("seeds"))

    def dialect(self) -> Dialect:
        if self.dialect_name == "postgresql":
            return PostgresDialect()
        if self.dialect_name == "sqlite":
            from mizzle.dialects.sqlite import SQLiteDialect

            return SQLiteDialect()
        if self.dialect_name == "mysql":
            from mizzle.dialects.mysql import MySQLDialect

            return MySQLDialect()
        raise MigrationError(f"unsupported dialect {self.dialect_name!r}")

    def url(self) -> str:
        load_dotenv(self.root / ".env")
        url = os.environ.get(self.url_env)
        if not url:
            raise MigrationError(f"set the {self.url_env} environment variable to the database URL")
        return url

    def schema_file(self) -> Path:
        """The file of the first schema module, even if it does not exist yet."""
        module = self.schema[0]
        if str(self.root) not in sys.path:
            sys.path.insert(0, str(self.root))
        try:
            spec = importlib.util.find_spec(module)
        except ModuleNotFoundError:  # a parent package is missing too
            spec = None
        if spec is not None and spec.origin not in (None, "namespace"):
            return Path(spec.origin)
        return self.root.joinpath(*module.split(".")).with_suffix(".py")

    def _members(self) -> list[object]:
        if str(self.root) not in sys.path:
            sys.path.insert(0, str(self.root))
        members: list[object] = []
        for module_name in self.schema:
            try:
                module = importlib.import_module(module_name)
            except (ImportError, SyntaxError) as exc:  # no traceback for a typo (G25)
                why = (
                    f"{exc.msg} ({exc.filename}:{exc.lineno})"
                    if isinstance(exc, SyntaxError)
                    else str(exc)
                )
                raise MigrationError(f"cannot import schema module {module_name!r}: {why}") from exc
            members += cast(dict[str, object], vars(module)).values()
        return members

    def load_tables(self) -> list[type[Table]]:
        """Import the schema modules and collect every Table (and View) subclass they
        expose."""
        tables: list[type[Table]] = []
        for value in self._members():
            if (
                isinstance(value, type)
                and issubclass(value, Table)
                and not issubclass(value, TableAlias)
                and "__table__" in vars(value)  # not Table or View themselves
                and value not in tables
            ):
                tables.append(value)
        # A pulled schema can consist entirely of standalone enum types (S31).
        if not tables and not any(isinstance(obj, ColumnBase) for obj in self.load_objects()):
            raise MigrationError(f"no Table classes found in {self.schema}")
        return tables

    def load_objects(self) -> list[SchemaObject]:
        """The roles and standalone ``pg_enum(...)`` enum types the schema modules expose,
        also inside a top-level list or tuple (``roles = [role("reader"), ...]``)."""
        candidates: list[object] = []
        for value in self._members():
            if isinstance(value, list | tuple):
                candidates += cast("list[object] | tuple[object, ...]", value)
            else:
                candidates.append(value)
        objects: list[SchemaObject] = []
        enums: list[ColumnBase] = []  # pg_enum(...) on its own (K4-5); == builds SQL, so `is`
        for value in candidates:
            if isinstance(value, ColumnBase):
                if value.enum is not None and all(value is not e for e in enums):
                    enums.append(value)
            elif isinstance(value, Role) and value not in objects:
                objects.append(value)
        return [*objects, *enums]


def load_toml(path: Path) -> dict[str, object]:
    """A TOML file; a broken one is a clean MigrationError naming it (C27)."""
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise MigrationError(f"{path} is not valid TOML: {exc}") from None


def _str(data: dict[str, object], name: str, default: str, source: Path) -> str:
    value = data.get(name, default)
    if not isinstance(value, str):
        raise MigrationError(f"{source}: {name!r} must be a string")
    return value


def _str_list(data: dict[str, object], name: str, default: list[str], source: Path) -> list[str]:
    value = data.get(name, default)
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(v, str) for v in cast(list[object], value)):
        return list(cast(list[str], value))
    raise MigrationError(f"{source}: {name!r} must be a string or a list of strings")


def _table(value: object, source: Path) -> dict[str, object]:
    if not isinstance(value, dict):
        raise MigrationError(f"{source}: [tool.mizzle] must be a table")
    return cast(dict[str, object], value)  # TOML tables have string keys


def load_dotenv(path: Path) -> None:
    """Load ``KEY=value`` lines from a ``.env`` file. Variables already set in the
    environment win, so ``export DATABASE_URL=...`` overrides the file."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8-sig").splitlines():  # a BOM is not a key (G24)
        line = raw.strip().removeprefix("export ").strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or not key.isidentifier():
            continue
        if value[:1] in ("'", '"') and (end := value.find(value[0], 1)) > 0:
            value = value[1:end]  # what follows the closing quote is a comment (F18)
        else:
            value = value.split(" #", 1)[0].rstrip()  # unquoted values may end in a comment
        os.environ.setdefault(key, value)


def _from_mapping(root: Path, data: dict[str, object], source: Path) -> Config:
    if unknown := set(data) - _KEYS:
        raise MigrationError(f"{source}: unknown settings {sorted(unknown)}")
    if "schema" not in data:
        raise MigrationError(f"{source}: 'schema' is required (the module with your tables)")
    schema = _str_list(data, "schema", [], source)
    if not schema:  # (F19)
        raise MigrationError(f"{source}: 'schema' must name at least one module")
    casing = data.get("casing")
    if casing not in (None, "snake_case"):
        raise MigrationError(f"{source}: casing must be 'snake_case'")
    dialect = _str(data, "dialect", "postgresql", source)
    default_schema = {"sqlite": "main", "mysql": "default"}.get(dialect, "public")
    return Config(
        root=root,
        schema=schema,
        out=root / _str(data, "out", "migrations", source),
        dialect_name=dialect,
        url_env=_str(data, "url_env", "DATABASE_URL", source),
        casing=None if casing is None else "snake_case",
        schema_filter=_str_list(data, "schema_filter", [default_schema], source),
        migrations_schema=_str(data, "migrations_schema", default_schema, source),
        seed=root / _str(data, "seed", "seeds", source),
    )


def load_config(path: Path | None = None, cwd: Path | None = None) -> Config:
    """Read ``path``, else ``mizzle.toml``, else ``pyproject.toml [tool.mizzle]`` in ``cwd``.

    Only ``cwd`` is searched, never parent folders: loading a config imports (runs) the
    schema modules it names, so a config planted in a shared parent must not be picked up.
    """
    cwd = cwd or Path.cwd()
    if path is not None:
        data: dict[str, object] = load_toml(path)
        if path.name == "pyproject.toml":
            data = _table(_table(data.get("tool", {}), path).get("mizzle", {}), path)
        return _from_mapping(path.parent.resolve(), data, path)
    for directory in [cwd]:
        own = directory / "mizzle.toml"
        if own.exists():
            return _from_mapping(directory, load_toml(own), own)
        pyproject = directory / "pyproject.toml"
        if pyproject.exists():
            document: dict[str, object] = load_toml(pyproject)
            tool = _table(document.get("tool", {}), pyproject)
            if "mizzle" in tool:
                return _from_mapping(directory, _table(tool["mizzle"], pyproject), pyproject)
    raise MigrationError(
        f"no mizzle.toml or [tool.mizzle] in {cwd}; run from the project root or pass --config"
    )
