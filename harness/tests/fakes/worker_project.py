"""A project for tests that run a worker process (PBH-96)."""

from pathlib import Path

from tests.fakes.configs import CONFIG_YAML

ROOT = Path(__file__).parents[2]


WAIT_S = 60.0


INTERACTIVE = CONFIG_YAML.replace("concept: auto_approve", "concept: interactive")


def project(tmp_path: Path, config: str = CONFIG_YAML) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "harness.config.yaml").write_text(config, encoding="utf-8")
    (root / "requirements.md").write_text("build a project API", encoding="utf-8")
    return root
