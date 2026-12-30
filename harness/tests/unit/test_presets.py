"""Built-in and user presets (PBH-22)."""

from pathlib import Path

import pytest

from harness.config import load_config
from harness.config_store import InvalidChanges, load, save
from harness.presets import (
    Preset,
    PresetError,
    PresetExists,
    PresetStore,
    check_preset,
    preset_changes,
    user_presets_dir,
)

BUILTIN = ["API – balanced", "API – low cost", "Subscription – balanced"]
BUILTIN.append("Subscription – best quality")

CONFIG = """\
project: { name: a, root: ., requirements: requirements.md }
# keep me
models:
  concept: { provider: anthropic, model: claude-opus-4-8 }
  guidelines: { provider: anthropic, model: claude-sonnet-4-6 }
  tickets: { provider: anthropic, model: claude-opus-4-8 }
  implement: { agent: claude-code, model: claude-sonnet-4-6 }
  review: { agent: claude-code, model: claude-opus-4-8 }
  survey: { agent: claude-code, model: claude-haiku-4-5 }
gates:
  concept: auto_approve
"""


@pytest.fixture
def store(tmp_path: Path) -> PresetStore:
    return PresetStore(tmp_path / "presets")


def apply(path: Path, preset: Preset) -> None:
    document = load(path)
    save(path, preset_changes(preset, document.values), document.fingerprint)


def test_the_built_in_presets_exist(store: PresetStore) -> None:
    presets, broken = store.list()

    assert not broken
    assert sorted(p.name for p in presets) == sorted(BUILTIN)
    assert all(p.builtin and p.description for p in presets)


@pytest.mark.parametrize("name", BUILTIN)
def test_every_built_in_preset_is_a_valid_config(store: PresetStore, name: str) -> None:
    check_preset(store.get(name).config)


@pytest.mark.parametrize("name", BUILTIN)
def test_applying_a_preset_replaces_only_its_sections(
    tmp_path: Path, store: PresetStore, name: str
) -> None:
    path = tmp_path / "harness.config.yaml"
    path.write_text(CONFIG, encoding="utf-8")
    preset = store.get(name)

    apply(path, preset)

    config = load_config(path)
    assert config.models.survey is not None and config.models.requirements is not None
    assert config.gates.concept == "auto_approve"
    assert config.project.name == "a"
    assert "# keep me" in path.read_text(encoding="utf-8")
    assert load(path).values["models"] == preset.config["models"]
    assert preset_changes(preset, load(path).values) == []


def test_a_saved_preset_is_applied_in_another_project(tmp_path: Path, store: PresetStore) -> None:
    first = tmp_path / "harness.config.yaml"
    first.write_text(CONFIG, encoding="utf-8")
    store.save("Mine ünd/../yours", "text", load(first).values)
    other = tmp_path / "b" / "harness.config.yaml"
    other.parent.mkdir()
    other.write_text(CONFIG.replace("name: a", "name: b").replace("auto_approve", "interactive"))

    apply(other, PresetStore(store.user_dir).get("Mine ünd/../yours"))

    config = load_config(other)
    assert config.project.name == "b"
    assert config.gates.concept == "auto_approve"
    (file,) = store.user_dir.iterdir()
    assert "project:" not in file.read_text(encoding="utf-8")


@pytest.mark.parametrize("name", ["../../etc/passwd", "CON", "...", "Ü" * 80])
def test_a_name_never_leads_out_of_the_folder(store: PresetStore, name: str) -> None:
    store.save(name, "", {})

    (file,) = store.user_dir.iterdir()
    assert file.parent == store.user_dir and file.suffix == ".yaml"
    assert store.get(name).name == name
    store.delete(name)
    assert not list(store.user_dir.iterdir())


def test_overwriting_must_be_requested(store: PresetStore) -> None:
    store.save("x", "one", {})
    with pytest.raises(PresetExists):
        store.save("x", "two", {})

    store.save("x", "two", {}, overwrite=True)

    assert store.get("x").description == "two"
    assert len(list(store.user_dir.iterdir())) == 1


@pytest.mark.parametrize("name", ["", "  ", "a" * 81, "a\nb"])
def test_a_preset_needs_a_usable_name(store: PresetStore, name: str) -> None:
    with pytest.raises(PresetError):
        store.save(name, "", {})


def test_built_ins_cannot_be_overwritten_or_deleted(store: PresetStore) -> None:
    with pytest.raises(PresetError, match="built-in"):
        store.save(BUILTIN[0], "", {}, overwrite=True)
    with pytest.raises(PresetError, match="built-in"):
        store.delete(BUILTIN[0])
    with pytest.raises(PresetError, match="no preset"):
        store.delete("nothing")
    with pytest.raises(PresetError, match="no preset"):
        store.get("nothing")


def test_an_invalid_combination_is_not_saved(store: PresetStore) -> None:
    with pytest.raises(InvalidChanges):
        store.save("bad", "", {"budget": {"max_usd_per_run": -1}})
    assert not store.user_dir.exists()


@pytest.mark.parametrize(
    "content",
    [
        "[",
        "- a\n",
        "description: x\n",
        "name: a\nconfig: 3\n",
        "name: a\nconfig: { project: {} }\n",
        "name: a\nconfig: { budget: 3 }\n",
    ],
)
def test_a_broken_file_is_reported_and_hides_nothing(store: PresetStore, content: str) -> None:
    store.save("good", "", {})
    (store.user_dir / "broken.yaml").write_text(content, encoding="utf-8")

    presets, broken = store.list()

    assert "good" in [p.name for p in presets]
    assert [b.file for b in broken] == ["broken.yaml"]
    store.delete("good")


def test_a_second_file_with_the_same_name_is_reported(store: PresetStore) -> None:
    store.save("x", "", {})
    (store.user_dir / "zz.yaml").write_text("name: x\nconfig: {}\n", encoding="utf-8")

    assert [b.file for b in store.list()[1]] == ["zz.yaml"]


def test_the_user_folder_is_in_the_app_folder() -> None:
    assert user_presets_dir().name == "presets"
    assert "harness" in str(user_presets_dir().parent).lower()


@pytest.mark.parametrize(
    "config",
    [
        "{ brainstorm: { max_round: 2 } }",
        "{ budget: { model_rates: { 1: { input_per_mtok_usd: 1, output_per_mtok_usd: 1 } } } }",
    ],
)
def test_a_mistyped_or_unusable_name_is_reported(store: PresetStore, config: str) -> None:
    store.user_dir.mkdir()
    (store.user_dir / "t.yaml").write_text(f"name: t\nconfig: {config}\n", encoding="utf-8")

    assert [b.file for b in store.list()[1]] == ["t.yaml"]


def test_a_subscription_preset_without_models_is_usable(store: PresetStore) -> None:
    store.save("s", "", {"runtime": {"backend": "claude_subscription"}})

    assert store.get("s").config and not store.list()[1]
