"""The built package carries the files the code reads (PBH-26)."""

import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

SOURCE = Path(__file__).parents[2]


def test_the_wheel_contains_the_page_and_the_presets(tmp_path: Path) -> None:
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not installed")
    subprocess.run([uv, "build", "--wheel", "--out-dir", str(tmp_path)], cwd=SOURCE, check=True)

    (wheel,) = tmp_path.glob("*.whl")
    with zipfile.ZipFile(wheel) as archive:
        packed = set(archive.namelist())

    expected = [
        path.relative_to(SOURCE / "src").as_posix()
        for folder in ("harness/ui/static", "harness/builtin_presets")
        for path in (SOURCE / "src" / folder).rglob("*")
        if path.is_file()
    ]
    assert "harness/ui/static/run/start.js" in expected and set(expected) <= packed
