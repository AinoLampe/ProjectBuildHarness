import pytest

from harness.sandbox import Sandbox


@pytest.fixture(autouse=True)
def _no_docker_preflight(monkeypatch: pytest.MonkeyPatch) -> None:  # pyright: ignore[reportUnusedFunction]
    """`harness run` checks Docker and the container image before it starts
    (PBH-40). Tests must not depend on the machine's Docker; the preflight
    itself is tested in `unit/test_docker_errors.py`."""

    def _ok(self: Sandbox) -> None:
        return None

    monkeypatch.setattr(Sandbox, "preflight", _ok)
