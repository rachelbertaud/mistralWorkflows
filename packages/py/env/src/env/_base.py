"""Shared ``BaseSettings`` base for the per-service ``env`` modules.

Loads the repo-root ``.env`` (non-overriding, so real process env wins) and applies it to every
settings class in this package. A setting marked ``WorkspaceSecret`` that neither sets is read from
the Mistral workspace secret of the same name when ``MISTRAL_SECRETS_ENABLED`` is true and
``MISTRAL_API_KEY`` is set (see :mod:`env._mistral_secrets`). The ``env`` package is a leaf that
needs only ``pydantic-settings`` and ``python-dotenv``.
"""

from pathlib import Path
from typing import Any

from dotenv import dotenv_values, load_dotenv
from pydantic import model_validator
from pydantic_settings import (
    BaseSettings,
    DotEnvSettingsSource,
    EnvSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from env._mistral_secrets import MistralSecretsSettingsSource


def _find_repo_root() -> Path:
    for parent in Path(__file__).resolve().parents:
        if (parent / "package.json").is_file() and (parent / "pyproject.toml").is_file():
            return parent
    return Path.cwd()


_ROOT_ENV_PATH = _find_repo_root() / ".env"

load_dotenv(dotenv_path=_ROOT_ENV_PATH, override=False)
# The root `.env` parsed once more, as the `.env` source of every instance: `load_dotenv` keeps a blank
# `KEY=` exported by the shell over `KEY=value` in the file, and only this source can still fill it.
_ROOT_DOTENV = dotenv_values(_ROOT_ENV_PATH)
# The `_env_file` an instance gets by default. It names no file, so pydantic-settings reads none, and
# `settings_customise_sources` hands the parsed `_ROOT_DOTENV` to the `.env` source instead.
_PARSED_ROOT_ENV_FILE: tuple[()] = ()


class BaseEnv(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(_ROOT_ENV_PATH),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    def __init__(self, **values: Any) -> None:
        """The root `.env` is parsed once, above, so an instance reads a file only when given its own
        `_env_file`. Every read made python-dotenv resolve each of the file's lines against the whole
        environment: across an app's settings classes, seconds of start-up for the API, the worker, the
        CLI and every test process."""
        values.setdefault("_env_file", _PARSED_ROOT_ENV_FILE)
        super().__init__(**values)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Workspace secrets rank below the environment and the `.env`, so a local value wins.

        A blank value, such as a `KEY=` line in the generated `.env` or a `KEY=` exported by the shell,
        is dropped before the sources merge, so it cannot hide the `.env` or the workspace secret below
        it. The `.env` is the root one parsed at import, unless the instance is given its own `_env_file`.
        """
        if isinstance(dotenv_settings, DotEnvSettingsSource) and dotenv_settings.env_file == _PARSED_ROOT_ENV_FILE:
            dotenv_settings.env_vars = (
                _ROOT_DOTENV
                if dotenv_settings.case_sensitive
                else {name.lower(): value for name, value in _ROOT_DOTENV.items()}
            )
        for source in (env_settings, dotenv_settings):
            if isinstance(source, EnvSettingsSource):
                source.env_vars = {
                    name: value for name, value in source.env_vars.items() if value is None or value.strip()
                }
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            MistralSecretsSettingsSource(settings_cls),
            file_secret_settings,
        )

    @model_validator(mode="before")
    @classmethod
    def _blank_is_unset(cls, values: Any) -> Any:
        """Treat a blank value in the environment as absent, so the field's default applies.

        Empty strings from the CLI-generated ``.env`` represent optional settings. Drop the key
        instead of mapping it to ``None``: this holds for every field shape and keeps ``''`` from
        passing an ``is not None`` readiness check.
        """
        if not isinstance(values, dict):
            return values
        return {key: value for key, value in values.items() if not (isinstance(value, str) and not value.strip())}
