"""The root `.env` fills a setting the process environment leaves unset or blank; a set value wins.

Each case runs in a fresh interpreter over a copy of the `env` package placed in a throwaway repo,
because the package reads the root `.env` once, at import.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_PACKAGE = Path(__file__).resolve().parents[1] / "src" / "env"
_READ_KEY = "from env.mistral import Env; print(Env({}).mistral_api_key)"


def _read_key(tmp_path: Path, exported: str | None, init_args: str = "") -> str:
    source_root = tmp_path / "packages" / "py" / "env" / "src"
    shutil.copytree(_PACKAGE, source_root / "env")
    (tmp_path / "package.json").write_text("{}")
    (tmp_path / "pyproject.toml").write_text("")
    (tmp_path / ".env").write_text("MISTRAL_API_KEY=key-from-dotenv\n")
    environ = {name: value for name, value in os.environ.items() if name != "MISTRAL_API_KEY"}
    environ |= {"MISTRAL_SECRETS_ENABLED": "false", "PYTHONPATH": str(source_root)}
    if exported is not None:
        environ["MISTRAL_API_KEY"] = exported
    result = subprocess.run(
        [sys.executable, "-c", _READ_KEY.format(init_args)],
        cwd=tmp_path,
        env=environ,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


@pytest.mark.parametrize(
    ("exported", "expected"),
    [
        (None, "key-from-dotenv"),
        ("", "key-from-dotenv"),
        ("   ", "key-from-dotenv"),
        ("key-from-shell", "key-from-shell"),
    ],
)
def test_the_root_dotenv_ranks_below_the_environment(tmp_path: Path, exported: str | None, expected: str) -> None:
    assert _read_key(tmp_path, exported) == expected


def test_an_explicit_env_file_of_none_reads_no_dotenv(tmp_path: Path) -> None:
    assert _read_key(tmp_path, "", init_args="_env_file=None") == "None"
