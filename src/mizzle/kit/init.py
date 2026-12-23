"""``mizzle init``: create the config, a starter schema module and the migrations folder."""

from __future__ import annotations

import json
import keyword
import os
from pathlib import Path
from typing import cast

from mizzle.core.errors import MigrationError
from mizzle.kit.config import load_toml

STARTER_SCHEMA = '''"""Database schema. Edit it, then run `mizzle generate` and `mizzle migrate`."""

from typing import final

from mizzle import Table, sql
from mizzle.pg import serial, text, timestamp, varchar


@final  # tables are never subclassed; also lets strict type checkers skip annotations
class Users(Table, name="users"):
    id = serial().primary_key()
    email = varchar(255).not_null().unique()
    name = text()
    created_at = timestamp(tz=True).not_null().default(sql("now()"))
'''


SQLITE_STARTER = '''"""Database schema. Edit it, then run `mizzle generate` and `mizzle migrate`."""

from typing import final

from mizzle import Table, sql
from mizzle.sqlite import integer, text, timestamp


@final  # tables are never subclassed; also lets strict type checkers skip annotations
class Users(Table, name="users"):
    id = integer().primary_key()
    email = text().not_null().unique()
    name = text()
    created_at = timestamp(tz=True).not_null().default(sql("CURRENT_TIMESTAMP"))
'''


MYSQL_STARTER = '''"""Database schema. Edit it, then run `mizzle generate` and `mizzle migrate`."""

from typing import final

from mizzle import Table, now
from mizzle.mysql import serial, timestamp, varchar


@final  # tables are never subclassed; also lets strict type checkers skip annotations
class Users(Table, name="users"):
    id = serial().primary_key()
    email = varchar(255).not_null().unique()
    name = varchar(255)
    created_at = timestamp().not_null().default(now())
'''


def _mizzle_starter(dialect: str) -> str:
    email = "text" if dialect == "sqlite" else "varchar(255)"
    name = "varchar(255)?" if dialect == "mysql" else "text?"
    key = "integer" if dialect == "sqlite" else "serial"
    return f"""// Database schema. After each change, run `mizzle schema` with this file:
// it writes the Python module next to it.

table users {{
  id         {key} @id
  email      {email} @unique
  name       {name} // ? = may be NULL
  created_at timestamptz @default(now())
}}
"""


def _check_folder(path: Path, root: Path) -> None:
    if path.exists() and not path.is_dir():
        raise MigrationError(f"{os.path.relpath(path, root)} is a file, not a folder")


def module_name(schema_file: Path, root: Path) -> str:
    """``app/db/schema.py`` -> ``app.db.schema`` (must be importable from the project root)."""
    if schema_file.suffix not in (".py", ".mizzle"):
        raise MigrationError(f"--schema must be a .py or .mizzle file, got {schema_file}")
    try:
        relative = schema_file.resolve().relative_to(root.resolve())
    except ValueError as exc:
        raise MigrationError(f"{schema_file} must be inside the project folder {root}") from exc
    parts = relative.with_suffix("").parts
    if not parts or any(not p.isidentifier() or keyword.iskeyword(p) for p in parts):
        raise MigrationError(f"{relative} is not an importable module path")
    base = root.resolve()
    for file in (relative.with_suffix(".py"), relative.with_suffix(".mizzle")):
        if (base / file).is_dir():
            raise MigrationError(f"{file} is a folder")
    for folder in relative.parents:
        _check_folder(base / folder, base)
    return ".".join(parts)


def _toml_str(value: str) -> str:
    """A TOML basic string: json.dumps escapes a backslash, quote and C0 control (F17);
    ensure_ascii=False keeps non-BMP characters out of surrogate escapes, and DEL is a
    control TOML needs escaped too (G21)."""
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _toml_settings(module: str, out: str, url_env: str) -> str:
    return (
        "# Module(s) with your Table classes.\n"
        f"schema = {_toml_str(module)}\n"
        "# Migrations folder. Commit it.\n"
        f"out = {_toml_str(out)}\n"
        "# Environment variable holding the database URL (never put the URL in this file).\n"
        f"url_env = {_toml_str(url_env)}\n"
    )


def check_new(root: Path, force: bool) -> bool:
    """Refuse a project that has a config, unless ``force``. Whether the config is in
    pyproject.toml."""
    own = root / "mizzle.toml"
    pyproject = root / "pyproject.toml"
    has_tool_section = pyproject.exists() and "mizzle" in cast(
        "dict[str, object]", load_toml(pyproject).get("tool", {})
    )
    if (own.exists() or has_tool_section) and not force:
        where = own.name if own.exists() else "pyproject.toml [tool.mizzle]"
        raise MigrationError(f"mizzle is already set up ({where}); pass --force to replace it")
    return has_tool_section


def init_project(
    root: Path,
    *,
    schema_file: Path,
    out: str = "migrations",
    url_env: str = "DATABASE_URL",
    in_pyproject: bool = False,
    force: bool = False,
    dialect: str = "postgresql",
) -> list[str]:
    """Create the mizzle files under ``root``. Returns human-readable lines of what happened.
    For a ``.mizzle`` schema file, its Python module is written too.

    Never overwrites a schema file. Refuses to replace an existing config unless ``force``.
    """
    done: list[str] = []
    if not schema_file.is_absolute():
        schema_file = root / schema_file
    module = module_name(schema_file, root)
    _check_folder(root / out, root)
    settings = _toml_settings(module, out, url_env)

    starter = STARTER_SCHEMA
    if dialect == "sqlite":
        settings = 'dialect = "sqlite"\n' + settings
        starter = SQLITE_STARTER
    elif dialect == "mysql":
        settings = 'dialect = "mysql"\n' + settings
        starter = MYSQL_STARTER
    own = root / "mizzle.toml"
    pyproject = root / "pyproject.toml"
    has_tool_section = check_new(root, force)
    source, schema_file = schema_file, schema_file.with_suffix(".py")
    text = ""
    if source != schema_file:
        if schema_file.exists() and not source.exists():  # `mizzle schema` would replace it
            raise MigrationError(
                f"{schema_file.relative_to(root)} exists already: `mizzle schema` would replace it "
                f"with the tables of {source.name}. Choose another name"
            )
        from mizzle.kit.dsl import format_mizzle, to_python

        name = str(source.relative_to(root))
        if source.exists():
            text = source.read_text(encoding="utf-8")
        else:
            text = format_mizzle(_mizzle_starter(dialect), name, dialect=dialect)
        starter = to_python(text, name, dialect=dialect)

    if in_pyproject:
        if has_tool_section:
            raise MigrationError("edit [tool.mizzle] in pyproject.toml by hand; --force won't")
        text = pyproject.read_text(encoding="utf-8") if pyproject.exists() else ""
        separator = (
            "" if not text or text.endswith("\n\n") else ("\n" if text.endswith("\n") else "\n\n")
        )
        pyproject.write_text(
            f"{text}{separator}[tool.mizzle]\n{settings}", encoding="utf-8", newline="\n"
        )
        done.append("added [tool.mizzle] to pyproject.toml")
    else:
        own.write_text(settings, encoding="utf-8", newline="\n")
        done.append("wrote mizzle.toml")

    if source != schema_file:
        if source.exists():
            done.append(f"kept existing {source.relative_to(root)}")
        else:
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text(text, encoding="utf-8", newline="\n")
            done.append(f"wrote starter schema {source.relative_to(root)}")
    if schema_file.exists():
        done.append(f"kept existing {schema_file.relative_to(root)}")
    else:
        schema_file.parent.mkdir(parents=True, exist_ok=True)
        schema_file.write_text(starter, encoding="utf-8", newline="\n")
        what = "starter schema" if source == schema_file else "its Python module"
        done.append(f"wrote {what} {schema_file.relative_to(root)}")

    migrations = root / out
    if not migrations.exists():
        migrations.mkdir(parents=True)
        done.append(f"created {out}/")
    return done
