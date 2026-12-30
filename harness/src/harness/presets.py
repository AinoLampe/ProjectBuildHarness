"""Named combinations of models and settings, usable across projects (PBH-22).

A preset is a YAML file with a `name`, a `description` and a partial `config`
without the `project` section. Built-in presets ship with the package and are
read-only; the user's own are stored in the user's config folder.
"""

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import typer
import yaml

from harness.config import HarnessConfig, validate_config
from harness.config_store import Change, InvalidChanges
from harness.core.errors import HarnessError
from harness.file_store import fingerprint, read_bytes, write_unchanged_since

BUILTIN_DIR = Path(__file__).parent / "builtin_presets"
MAX_NAME_LENGTH = 80
# the built-in presets whose models a project without a preset starts with
_BALANCED = {"api": "api-balanced.yaml", "claude_subscription": "subscription-balanced.yaml"}
BACKENDS = tuple(_BALANCED)
_SECTIONS = frozenset(HarnessConfig.model_fields) - {"project"}
_TEXT_STAGE = {"provider": "anthropic", "model": "claude-sonnet-5-6"}
_AGENT_STAGE = {"agent": "claude-code", "model": "claude-sonnet-5-6"}
_ANY_MODELS = {
    **{stage: _TEXT_STAGE for stage in ("concept", "guidelines", "tickets")},
    **{stage: _AGENT_STAGE for stage in ("implement", "review")},
}


class PresetError(HarnessError):
    pass


class PresetExists(PresetError):  # noqa: N818 -- reads as what happened
    """A user preset of this name exists and overwriting was not requested."""


@dataclass(frozen=True)
class Preset:
    name: str
    description: str
    config: dict[str, object]
    builtin: bool


@dataclass(frozen=True)
class BrokenPreset:
    file: str
    message: str


def user_presets_dir() -> Path:
    return Path(typer.get_app_dir("harness")) / "presets"


def _read(path: Path, *, builtin: bool) -> Preset:
    loaded: object = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError("it must contain `name`, `description` and `config`")
    data = cast("dict[str, object]", loaded)
    name, description = data.get("name"), data.get("description", "")
    config = data.get("config")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("`name` is missing")
    if not isinstance(description, str) or not isinstance(config, dict):
        raise ValueError("`description` must be text and `config` a mapping of sections")
    sections = cast("dict[object, object]", config)
    unknown = [str(k) for k, v in sections.items() if k not in _SECTIONS or not isinstance(v, dict)]
    if unknown:
        raise ValueError(f"`config` has unknown or unusable sections: {', '.join(unknown)}")
    try:
        json.dumps(cast("object", config), allow_nan=False)
        if json.loads(json.dumps(cast("object", config))) != config:
            raise ValueError("names must be text")
        check_preset(cast("dict[str, object]", config))  # also finds mistyped names
    except (TypeError, ValueError, InvalidChanges) as exc:
        raise ValueError(f"`config` holds a value that is no setting: {exc}") from exc
    return Preset(name, description, cast("dict[str, object]", config), builtin)


def balanced_models(backend: str) -> Preset:
    """The default models for this way to reach Claude, as a preset that holds
    nothing else: what "No preset" applies (PBH-89)."""
    balanced = _read(BUILTIN_DIR / _BALANCED.get(backend, _BALANCED["api"]), builtin=True)
    return Preset("", "", {"models": balanced.config["models"]}, True)


class PresetStore:
    def __init__(self, user_dir: Path | None = None) -> None:
        self.user_dir = user_dir if user_dir is not None else user_presets_dir()

    def _files(self) -> list[tuple[Path, bool]]:
        builtin = [(path, True) for path in sorted(BUILTIN_DIR.glob("*.yaml"))]
        own = sorted(self.user_dir.glob("*.yaml")) if self.user_dir.is_dir() else []
        return builtin + [(path, False) for path in own]

    def list(self) -> tuple[list[Preset], list[BrokenPreset]]:
        """All presets, built-in first; a broken file is reported by name."""
        presets: dict[str, Preset] = {}
        broken: list[BrokenPreset] = []
        for path, builtin in self._files():
            try:
                preset = _read(path, builtin=builtin)
            except (OSError, ValueError, yaml.YAMLError, RecursionError) as exc:
                broken.append(BrokenPreset(path.name, str(exc)))
                continue
            if preset.name in presets:
                broken.append(BrokenPreset(path.name, f"a preset {preset.name!r} already exists"))
                continue
            presets[preset.name] = preset
        return list(presets.values()), broken

    def get(self, name: str) -> Preset:
        for preset in self.list()[0]:
            if preset.name == name:
                return preset
        raise PresetError(f"there is no preset {name!r}")

    def _own_path(self, name: str) -> Path | None:
        for path, builtin in self._files():
            if builtin:
                continue
            try:
                if _read(path, builtin=False).name == name:
                    return path
            except (OSError, ValueError, yaml.YAMLError, RecursionError):
                continue
        return None

    def _refuse_builtin(self, name: str) -> None:
        if any(p.builtin and p.name == name for p in self.list()[0]):
            raise PresetError(f"{name!r} is a built-in preset; it cannot be changed or deleted")

    def save(
        self,
        name: str,
        description: str,
        config: dict[str, object],
        *,
        overwrite: bool = False,
    ) -> Preset:
        """Store `config` as a user preset, without its `project` section."""
        name = name.strip()
        if not name or len(name) > MAX_NAME_LENGTH or not name.isprintable():
            raise PresetError(f"a preset needs a name of 1 to {MAX_NAME_LENGTH} characters")
        self._refuse_builtin(name)
        kept = {key: value for key, value in config.items() if key != "project"}
        check_preset(kept)
        existing = self._own_path(name)
        if existing is not None and not overwrite:
            raise PresetExists(f"a preset {name!r} already exists")
        path = existing if existing is not None else self.user_dir / _file_name(name)
        text = yaml.safe_dump(
            {"name": name, "description": description, "config": kept},
            sort_keys=False,
            allow_unicode=True,
        )
        try:
            self.user_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise PresetError(f"could not create {self.user_dir}: {exc}") from exc
        write_unchanged_since(path, text.encode("utf-8"), fingerprint(read_bytes(path)))
        return Preset(name, description, kept, False)

    def delete(self, name: str) -> None:
        self._refuse_builtin(name)
        path = self._own_path(name)
        if path is None:
            raise PresetError(f"there is no preset {name!r}")
        try:
            path.unlink()
        except OSError as exc:
            raise PresetError(f"could not delete {path}: {exc}") from exc


def _file_name(name: str) -> str:
    """A safe file name: it can never lead out of the presets folder, and two
    names never share one."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "preset"
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:8]
    return f"{slug}-{digest}.yaml"


def check_preset(config: dict[str, object]) -> None:
    """Raise unless `config`, together with a minimal project, is valid.

    A preset without a `models` section is checked against a minimal one."""
    runtime = config.get("runtime")
    models = _ANY_MODELS
    if runtime == {"backend": "claude_subscription"}:
        models = {
            stage: {key: value for key, value in route.items() if key != "provider"}
            for stage, route in _ANY_MODELS.items()
        }
    project = {"name": "preset", "root": ".", "requirements": "requirements.md"}
    _, issues = validate_config({"models": models, **config, "project": project}, Path("."))
    if issues:
        raise InvalidChanges(issues)


def preset_changes(preset: Preset, current: dict[str, object]) -> list[Change]:
    """The changes that make each section the preset contains equal to it,
    given the values `current` sets. Nothing is written."""
    changes: list[Change] = []

    def compare(path: tuple[str, ...], old: object, new: dict[str, object]) -> None:
        before = cast("dict[str, object]", old) if isinstance(old, dict) else {}
        changes.extend(Change((*path, key), unset=True) for key in before if key not in new)
        for key, value in new.items():
            old_value = before.get(key)
            # key by key also into a new section, so each value can be reset alone
            if isinstance(value, dict) and value:
                compare((*path, key), cast("object", old_value), cast("dict[str, object]", value))
            elif key not in before or old_value != value:
                changes.append(Change((*path, key), cast("object", value)))

    for section, content in preset.config.items():
        if section != "project":
            compare((section,), current.get(section), cast("dict[str, object]", content))
    return changes
