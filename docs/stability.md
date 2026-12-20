# Stability

mizzle is in beta. This page says what you can rely on between releases, and what
must be true before 1.0.

## What is public

- The Python API in the [API reference](reference/mizzle.md): `mizzle`, `mizzle.pg`,
  `mizzle.pydantic` and `mizzle.supabase`. A name that starts with `_`, and every other
  module, is internal.
- The CLI: its commands, flags and exit codes.
- The `.mizzle` schema language.
- Files mizzle writes: `mizzle.toml`, migrations and their snapshots.

Error messages and the exact SQL mizzle sends are not public. They can change in any
release.

## Versions

mizzle uses `MAJOR.MINOR.PATCH`.

- **Patch** (0.4.1 to 0.4.2): bug fixes only.
- **Minor** (0.4 to 0.5): new features. Before 1.0, a minor release can also break
  things, but only after a deprecation (below), and the [changelog](changelog.md) says
  how to upgrade.
- **Major** (1.x to 2.0): after 1.0, only a major release breaks things.

A bug fix can change behavior that was wrong. The changelog lists it.

## Deprecation

Before something public is removed or changed:

1. It still works for at least one minor release, and it emits a `DeprecationWarning`
   that names the replacement.
2. The changelog lists it under **Deprecated**.
3. The next minor release (or later) removes it, under **Removed**.

## Files stay readable

A newer mizzle always reads migrations, snapshots and `mizzle.toml` written by an older
one. You never have to edit or regenerate them to upgrade. An older mizzle may refuse
files written by a newer one.

## Supported versions

- Python 3.12, 3.13 and 3.14.
- PostgreSQL 15 to 19.

CI tests every PostgreSQL version on Python 3.14, and Python 3.12 and 3.13 on
PostgreSQL 18. A Python or PostgreSQL version is dropped only in a minor release, and the
changelog says so.

## Before 1.0

1.0 ships when all of these are true:

- [ ] mizzle has run in real apps, with real migrations, for at least two months.
- [ ] Two review rounds in a row found no serious bug.
- [ ] The public API above has no open "this name is wrong" questions.
- [ ] Every item in [Known gaps](gaps.md) is either fixed or a documented choice.
- [ ] A release candidate (`1.0.0rc1`) has been out for at least two weeks with no
      breaking change.
