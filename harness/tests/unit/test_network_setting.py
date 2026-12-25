"""PBH-63: the container is offline or has full access; no list of addresses."""

from pathlib import Path

import pytest

from harness.config import load_config
from harness.core.errors import ConfigError
from harness.sandbox import NetworkAccess, Sandbox

EXAMPLE = Path(__file__).parents[2] / "examples" / "harness.config.subscription.yaml"
SETTINGS = ["network", "agent_network"]


def _config(tmp_path: Path, sandbox_lines: str) -> Path:
    base = EXAMPLE.read_text(encoding="utf-8").split("\nsandbox:")[0]
    path = tmp_path / "harness.config.yaml"
    path.write_text(f"{base}\nsandbox:\n{sandbox_lines}", encoding="utf-8")
    return path


@pytest.mark.parametrize("setting", SETTINGS)
@pytest.mark.parametrize("value", ["offline", "full"])
def test_both_settings_take_both_values(tmp_path: Path, setting: str, value: str) -> None:
    config = load_config(_config(tmp_path, f"  {setting}: {value}\n"))

    assert getattr(config.sandbox, setting) == value


@pytest.mark.parametrize("setting", SETTINGS)
def test_an_old_list_of_addresses_is_refused_with_the_new_values(
    tmp_path: Path, setting: str
) -> None:
    with pytest.raises(ConfigError) as raised:
        load_config(_config(tmp_path, f"  {setting}: [pypi.org]\n"))

    message = str(raised.value)
    assert f"sandbox.{setting}" in message
    assert "offline" in message and "full" in message


@pytest.mark.parametrize("setting", SETTINGS)
def test_an_old_empty_list_still_means_offline(tmp_path: Path, setting: str) -> None:
    config = load_config(_config(tmp_path, f"  {setting}: []\n"))

    assert getattr(config.sandbox, setting) == "offline"


def test_the_defaults_are_offline_tests_and_an_online_agent(tmp_path: Path) -> None:
    sandbox = load_config(_config(tmp_path, "  user: host\n")).sandbox

    assert (sandbox.network, sandbox.agent_network) == ("offline", "full")


@pytest.mark.parametrize(("value", "offline"), [("offline", True), ("full", False)])
def test_the_docker_command_follows_the_value(
    tmp_path: Path, value: NetworkAccess, offline: bool
) -> None:
    command = Sandbox(root=tmp_path, network=value).build_docker_command(["x"])

    assert ("--network" in command) is offline
