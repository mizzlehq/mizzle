# Contributing to mizzle

## Setup

```bash
uv sync                                   # Python 3.12+, dev tools and optional extras
docker compose up -d                      # PostgreSQL on localhost:54329
export MIZZLE_TEST_URL=postgresql://mizzle:mizzle@localhost:54329/mizzle
```

## Checks (CI runs all of these)

```bash
uv run pytest                             # integration tests skip when MIZZLE_TEST_URL is unset
uv run basedpyright                       # strict; also run with --pythonversion 3.14
uv run mypy
uv run ruff check && uv run ruff format --check
uv run python benchmarks/regression.py    # mizzle vs asyncpg speed check (needs Postgres)
```

`benchmarks/bench.py` is the full comparison table across libraries; `benchmarks/regression.py`
is a quick speed check to run by hand (fails when mizzle drops below a fraction of
asyncpg). CI does not run it: shared CI machines are too noisy for it.

### Mutation testing

The suite can pass while asserting the wrong thing. Mutation testing mutates the source and
checks that a test fails for each change. It is slow, so CI runs it weekly
(`.github/workflows/mutation.yml`), not on every pull request:

```bash
uv run --group mutation mutmut run "mizzle.core.compiler*"  # limit to one module while iterating
uv run --group mutation mutmut export-cicd-stats
uv run python scripts/mutation_score.py --min 70
```

`tool.mutmut` in `pyproject.toml` mutates `src/mizzle` against `tests/unit` (no Postgres
needed). CI runs a curated set of core modules and fails below a 70% score. A surviving mutant
is a test worth writing, not necessarily a bug: browse them with `mutmut browse`.

## Studio UI (`studio-ui/`)

React + Tailwind + Base UI/shadcn, managed with pnpm and Biome.

```bash
cd studio-ui
pnpm install && pnpm build                # builds into src/mizzle/studio/static (gitignored)
pnpm dev                                  # dev server; proxies /api to `mizzle studio --port 4983`
pnpm check                                # Biome: format, lint, sort imports
```

Releases do not ship the UI inside the wheel: `mizzle studio` downloads it on first run from
the GitHub Release and verifies its SHA-256.

## Releasing

1. Bump `__version__` in `src/mizzle/__init__.py`. That is the single source of truth:
   `pyproject.toml` reads it through `[tool.hatch.version]`.
2. Add a `## X.Y.Z` section to `CHANGELOG.md`. It becomes the GitHub Release notes, and the
   release stops early if it is missing.
3. Push a tag: `git tag -a vX.Y.Z -m "mizzle X.Y.Z" && git push origin vX.Y.Z`.

`.github/workflows/release.yml` builds the UI archive, attaches it to a GitHub Release, and
publishes the wheel to PyPI with trusted publishing.
