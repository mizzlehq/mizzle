"""A newer mizzle reads the files an older one wrote (docs/stability.md): the migrations
of a release, with that release's schema, need no new migration and pass ``check``."""

import shutil
from pathlib import Path

import pytest

from mizzle.kit.cli import main

COMPAT = Path(__file__).resolve().parent.parent / "compat"


@pytest.mark.parametrize("release", sorted(p.name for p in COMPAT.iterdir() if p.is_dir()))
def test_migrations_of_an_older_release_need_no_change(
    release: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    project = tmp_path / release
    shutil.copytree(COMPAT / release, project, ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.chdir(project)
    monkeypatch.syspath_prepend(str(project))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert main(["check"]) == 0, capsys.readouterr()
    assert main(["generate", "--sql"]) == 0
    assert capsys.readouterr().out.strip().endswith("No schema changes.")
