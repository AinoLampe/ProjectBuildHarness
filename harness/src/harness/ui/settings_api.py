"""The API of the settings page: settings, documents and presets."""

from dataclasses import asdict
from pathlib import Path
from typing import cast

from harness import config_store
from harness.config_store import Change
from harness.core.errors import HarnessError
from harness.file_store import write_unchanged_since
from harness.folder import ProjectFolder
from harness.journal import (
    read_increment,
)
from harness.models_catalog import CLAUDE_CODE_ALIASES, MODELS, newest_model
from harness.presets import (
    BACKENDS,
    PresetStore,
    balanced_models,
    preset_changes,
)
from harness.ui import documents
from harness.ui.bodies import (
    ApplyBody,
    ChangesBody,
    DeleteBody,
    PreviewBody,
    SaveBody,
    SavePresetBody,
)
from harness.ui.failures import PartialSave, issues_of
from harness.ui.form import form_definition
from harness.ui.runs import RunManager

CONFIG_FILE = "harness.config.yaml"


class SettingsApi:
    def __init__(self, project: Path, presets: PresetStore, runs: RunManager) -> None:
        self.project = project
        self.path = project / CONFIG_FILE
        self.presets = presets
        self.runs = runs

    def sent(self, body: ChangesBody) -> list[Change]:
        changes = [Change(tuple(c.path), c.value, c.unset) for c in body.changes]
        if any(not change.path for change in changes):
            raise HarnessError("a change needs the path of a field")
        return changes

    def changes(self, body: ChangesBody) -> list[Change]:
        """The changes to write: for a new file with the fields it must have."""
        changes = self.sent(body)
        if changes:
            # required by the config, unused by the harness, so never asked for
            project = config_store.load(self.path).values.get("project")
            there = cast("dict[str, object]", project if isinstance(project, dict) else {})
            given = {change.path for change in changes} | {("project", key) for key in there}
            fixed = (("root", "."), ("requirements", "requirements.md"))
            changes = [
                Change(("project", key), value)
                for key, value in fixed
                if ("project", key) not in given
            ] + changes
        return changes

    def values(self, changes: list[Change]) -> dict[str, object]:
        """What the file would set after `changes`."""
        return config_store.values_after(self.path, changes)

    def form(self) -> object:
        return form_definition()

    def models(self) -> object:
        return {
            "models": [
                {
                    "id": m.id,
                    "name": m.name,
                    "input_per_mtok_usd": m.input_per_mtok_usd,
                    "output_per_mtok_usd": m.output_per_mtok_usd,
                    "effort_levels": list(m.effort_levels),
                }
                for m in MODELS
            ],
            "aliases": list(CLAUDE_CODE_ALIASES),
            # the full name to offer for a name without a version
            "newest": {
                alias: model.id
                for alias in CLAUDE_CODE_ALIASES
                if (model := newest_model(alias)) is not None
            },
            "defaults": {
                backend: balanced_models(backend).config["models"] for backend in BACKENDS
            },
        }

    def config(self) -> object:
        document = config_store.load(self.path)
        return {
            "project": str(self.project),
            "exists": document.exists,
            "fingerprint": document.fingerprint,
            "values": document.values,
            "effective": document.effective,
            "issues": issues_of(document.issues),
            "yaml_error": document.yaml_error,
            "locked": self.runs.holder(),
        }

    def validate(self, body: ChangesBody) -> object:
        return {"issues": issues_of(config_store.preview(self.path, self.changes(body)).issues)}

    def edits(self, body: PreviewBody) -> list[documents.Edit]:
        return [documents.Edit(d.name, d.text, d.fingerprint) for d in body.documents]

    def documents(self) -> object:
        increment = read_increment(ProjectFolder(self.project))
        return {
            "documents": [asdict(documents.load(self.project, n)) for n in documents.NAMES],
            "increment": increment.id if increment else None,
        }

    def preview(self, body: PreviewBody) -> object:
        """What saving would change. Writes nothing."""
        diff, issues = "", []
        if body.changes:
            result = config_store.preview(self.path, self.changes(body))
            diff, issues = result.diff, issues_of(result.issues)
        edits = self.edits(body)
        texts = [(e.name, documents.diff(self.project, e)) for e in edits]
        return {
            "diff": diff,
            "issues": issues,
            "documents": [{"name": name, "diff": text} for name, text in texts if text],
            "new_increment": any(documents.starts_new_increment(self.project, e) for e in edits),
        }

    def save(self, body: SaveBody) -> object:
        with self.runs.unlocked():
            return self._save(body)

    def _save(self, body: SaveBody) -> object:
        # every file is checked before the first one is written
        edits = self.edits(body)
        contents = [(e, documents.new_content(self.project, e)) for e in edits]
        result: dict[str, object] = {}
        if body.changes:
            changes = self.changes(body)
            result["fingerprint"] = config_store.save(self.path, changes, body.fingerprint)
        for edit, content in contents:
            if content is not None:
                path = documents.path_of(self.project, edit.name)
                try:
                    write_unchanged_since(path, content, edit.expected)
                except (HarnessError, OSError) as exc:
                    if not result:
                        raise
                    raise PartialSave(
                        f"the settings were saved, but not {path.name}: {exc}"
                    ) from exc
        return result

    def list_presets(self) -> object:
        presets, broken = self.presets.list()
        return {
            "presets": [
                {"name": p.name, "description": p.description, "builtin": p.builtin}
                for p in presets
            ],
            "broken": [{"file": b.file, "message": b.message} for b in broken],
        }

    def apply_preset(self, body: ApplyBody) -> object:
        """The page's changes after applying a preset: the preset replaces the
        sections it contains, pending changes elsewhere stay. Writes nothing."""
        if body.name is None:
            runtime = self.values(self.sent(body)).get("runtime")
            backend = cast("dict[str, object]", runtime if isinstance(runtime, dict) else {})
            preset = balanced_models(str(backend.get("backend", "api")))
        else:
            preset = self.presets.get(body.name)
        kept = [c for c in self.sent(body) if c.path[0] not in preset.config]
        result = kept + preset_changes(preset, self.values([]))
        return {
            "sections": list(preset.config),
            "changes": [
                {"path": list(c.path), "unset": True}
                if c.unset
                else {"path": list(c.path), "value": c.value}
                for c in result
            ],
        }

    def save_preset(self, body: SavePresetBody) -> object:
        with self.runs.unlocked():
            config = self.values(self.changes(body))
            preset = self.presets.save(
                body.name, body.description, config, overwrite=body.overwrite
            )
        return {"name": preset.name}

    def delete_preset(self, body: DeleteBody) -> object:
        with self.runs.unlocked():
            self.presets.delete(body.name)
        return {}
