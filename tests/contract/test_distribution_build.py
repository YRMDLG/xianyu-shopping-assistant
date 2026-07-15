from __future__ import annotations

import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SDIST_SOURCE_DIRECTORIES = ("src", "generated")
SDIST_SOURCE_FILES = ("pyproject.toml", "README.md", "LICENSE", "NOTICE")
FORBIDDEN_SDIST_DIRECTORIES = (
    ".runtime",
    ".test-tmp",
    ".venv",
    "build",
    "data",
    "dist",
    "exports",
    "images",
    "logs",
    "sbom",
    "state",
)


def test_sdist_excludes_runtime_directories_without_git_metadata(tmp_path: Path) -> None:
    source_root = tmp_path / "source"
    source_root.mkdir()
    for directory in SDIST_SOURCE_DIRECTORIES:
        shutil.copytree(ROOT / directory, source_root / directory)
    for filename in SDIST_SOURCE_FILES:
        shutil.copy2(ROOT / filename, source_root / filename)

    for directory in FORBIDDEN_SDIST_DIRECTORIES:
        sentinel = source_root / directory / "不得进入源码包.txt"
        sentinel.parent.mkdir(parents=True)
        sentinel.write_text("本地运行态", encoding="utf-8")

    output_dir = tmp_path / "artifacts"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "build",
            "--sdist",
            "--no-isolation",
            "--outdir",
            str(output_dir),
            str(source_root),
        ],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    archives = tuple(output_dir.glob("*.tar.gz"))
    assert len(archives) == 1
    with tarfile.open(archives[0], mode="r:gz") as archive:
        relative_names = {
            member.name.partition("/")[2] for member in archive.getmembers() if member.name.partition("/")[2]
        }

    assert "pyproject.toml" in relative_names
    assert "src/xianyu_shopping_assistant/__init__.py" in relative_names
    for directory in FORBIDDEN_SDIST_DIRECTORIES:
        assert not any(name == directory or name.startswith(f"{directory}/") for name in relative_names)
