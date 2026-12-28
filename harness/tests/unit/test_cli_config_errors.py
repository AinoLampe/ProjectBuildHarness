"""A mistake in `harness.config.yaml` ends a command with a message naming the
file, the field and the reason, not with a traceback (PBH-79)."""

import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from harness.cli import app
from harness.config import load_config
from harness.core.errors import ConfigError

runner = CliRunner()

VALID = """
project:
  name: demo
  root: .
  requirements: requirements.md
models:
  concept:    { provider: anthropic, model: claude-opus-4-8 }
  guidelines: { provider: anthropic, model: claude-sonnet-4-6 }
  tickets:    { provider: anthropic, model: claude-opus-4-8 }
  implement:  { agent: claude-code,  model: claude-sonnet-4-6 }
  review:     { agent: claude-code,  model: claude-opus-4-8 }
"""

# every command that reads the config
COMMANDS = [
    ["run"],
    ["status"],
    ["survey"],
    ["gate", "--stage", "concept", "--approve"],
    ["phase", "--next"],
]


def _project(tmp_path: Path, config: str | bytes) -> Path:
    data = config if isinstance(config, bytes) else config.encode("utf-8")
    (tmp_path / "harness.config.yaml").write_bytes(data)
    (tmp_path / "spec").mkdir()
    # `gate` reads the config only once it has a concept to approve
    (tmp_path / "spec" / "concept.md").write_text("# Concept\n", encoding="utf-8")
    return tmp_path


def _invoke(project: Path, command: list[str]) -> str:
    result = runner.invoke(app, [*command, "--project", str(project)])
    # a `SystemExit` is a command ending itself; anything else is a traceback
    assert isinstance(result.exception, SystemExit), result.exception
    assert result.exit_code == 1
    return result.stderr


@pytest.mark.parametrize("command", COMMANDS)
def test_invalid_field_is_reported_with_file_field_and_reason(
    tmp_path: Path, command: list[str]
) -> None:
    project = _project(tmp_path, VALID + "budget:\n  max_usd_per_run: lots\n")

    message = _invoke(project, command)

    assert str(project / "harness.config.yaml") in message
    assert "budget.max_usd_per_run" in message
    assert "valid number" in message


@pytest.mark.parametrize("command", COMMANDS)
def test_broken_yaml_is_reported_with_its_line(tmp_path: Path, command: list[str]) -> None:
    project = _project(tmp_path, "project:\n  name: demo\n root: .\n")

    message = _invoke(project, command)

    assert str(project / "harness.config.yaml") in message
    assert "not valid YAML at line 3" in message


@pytest.mark.parametrize("command", [["run"], ["status"]])
def test_missing_config_file_is_reported(tmp_path: Path, command: list[str]) -> None:
    message = _invoke(tmp_path, command)

    assert "could not read config file" in message


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ("", "must contain settings"),
        ("- a\n- b\n", "must contain settings"),
        (b"project:\n  name: caf\xe9\n", "could not read config file"),
        ("a: 1\nnote: 2024-13-45\n", "at line 2, column 7: invalid value"),
        ("x: !!bool foo\n", "at line 1, column 4: invalid value"),
        ("x: !!timestamp foo\n", "at line 1, column 4: invalid value"),
        ("a: 1\nx: [!!int '']\n", "at line 2, column 5: invalid value"),
        ("x: " + "[" * 3000, "nested too deeply"),
        ('project:\n  name: "demo\n', "starting at line 2"),
        ("project:\n  name: \x07\n", "not valid YAML at line 2"),
        (VALID + 'prompts:\n  template_dir: "a\\0b"\n', "prompts.template_dir"),
    ],
)
def test_other_unreadable_files_are_reported(
    tmp_path: Path, config: str | bytes, expected: str
) -> None:
    project = _project(tmp_path, config)

    message = _invoke(project, ["status"])

    assert str(project / "harness.config.yaml") in message
    assert expected in message


def test_a_surrogate_in_template_dir_never_ends_in_a_traceback(tmp_path: Path) -> None:
    project = _project(tmp_path, VALID + 'prompts:\n  template_dir: "\\ud800"\n')

    result = runner.invoke(app, ["status", "--project", str(project)])

    if sys.platform == "win32":  # a file name may hold a lone surrogate there
        assert result.exit_code == 0, result.exception
    else:
        assert isinstance(result.exception, SystemExit), result.exception
        assert "prompts.template_dir" in result.stderr


def test_a_rule_across_sections_names_its_field(tmp_path: Path) -> None:
    path = tmp_path / "harness.config.yaml"
    path.write_text(
        VALID.replace("model: claude-sonnet-4-6 }", "model: no-such-model }", 1),
        encoding="utf-8",
    )

    with pytest.raises(ConfigError) as raised:
        load_config(path)

    assert str(raised.value).startswith(f"{path}: models.guidelines.model: models.guidelines")
