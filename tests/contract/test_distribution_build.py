from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tarfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
README_PATH = ROOT / "README.md"
SAFETY_PATH = ROOT / "docs" / "SAFETY.md"
CHANGELOG_PATH = ROOT / "CHANGELOG.md"
THIRD_PARTY_NOTICES_PATH = ROOT / "THIRD_PARTY_NOTICES.md"
PLUGIN_MANIFEST_PATH = ROOT / "plugin" / "xianyu-shopping-assistant" / ".codex-plugin" / "plugin.json"
RELEASE_VERSION = "0.2.1"
SDIST_SOURCE_DIRECTORIES = ("src", "generated")
SDIST_SOURCE_FILES = (
    "pyproject.toml",
    "README.md",
    "CHANGELOG.md",
    "THIRD_PARTY_NOTICES.md",
    "LICENSE",
    "NOTICE",
)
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


def test_v02_release_metadata_and_materials_are_consistent() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    manifest = json.loads(PLUGIN_MANIFEST_PATH.read_text(encoding="utf-8"))
    readme = README_PATH.read_text(encoding="utf-8")
    changelog = CHANGELOG_PATH.read_text(encoding="utf-8")
    third_party_notices = THIRD_PARTY_NOTICES_PATH.read_text(encoding="utf-8")

    assert project["version"] == RELEASE_VERSION
    assert manifest["name"] == project["name"] == "xianyu-shopping-assistant"
    assert manifest["version"] == RELEASE_VERSION
    assert f'component.version -ne "{RELEASE_VERSION}"' in readme
    assert f"## [{RELEASE_VERSION}] - 2026-08-08" in changelog
    assert all(term in changelog for term in ("升级与回滚", "已知限制", "部分覆盖", "v0.1 非终态任务"))
    assert all(
        term in third_party_notices
        for term in (
            "dd65adff42b31aaa6271069445d9d798dd3f61bd",
            "125614626f122606a7b3441aca65a59f4d5b039f",
            "c2e8b05b1a73ce9902b34c547565bebb879adc5b",
            "XianYuApis",
            "CycloneDX SBOM",
        )
    )


def test_readme_documents_v02_background_and_combination_workflow() -> None:
    readme = README_PATH.read_text(encoding="utf-8")

    assert all(
        term in readme
        for term in (
            "xianyu_preview_research",
            "最多三次",
            "FA506IV",
            "16GB × 2",
            "companion",
            "MCP stdio",
            "Named Pipe",
            "heartbeat",
            "resume_at",
            "电脑睡眠",
            "系统重启",
            "专用可见 Chrome",
        )
    )
    assert all(
        term in readme
        for term in (
            "status=complete",
            "compatibility_status=pass",
            "total_price_min",
            "total_price_max",
            "页面最低单条价",
            "条件备选",
            "推荐 0 个",
            "建议购买全新",
        )
    )
    assert all(term in readme for term in ("不是 Windows 服务", "不注册开机启动", "电脑和 Codex 应保持运行"))
    assert all(term in readme for term in ("不是闲鱼平台数据库全量", "不能保证账号零风险"))
    assert "只在当前 Codex 任务的 MCP 运行时活动期间执行" not in readme
    assert "MCP 仍活动时会到期恢复" not in readme


def test_safety_documents_companion_lifecycle_and_evidence_downgrades() -> None:
    safety = SAFETY_PATH.read_text(encoding="utf-8")

    assert all(
        term in safety
        for term in (
            "最多三次预览",
            "自动修正最多两次",
            "新增导航为 0",
            "Companion 与自动回话边界",
            "当前 Windows 用户",
            "Named Pipe",
            "唯一一套系统可见 Chrome",
            "同一 `job_id` 最多绑定一个",
            "waiting_budget",
            "resume_at",
            "睡眠",
            "系统重启",
        )
    )
    assert all(
        term in safety
        for term in (
            "组合购买证据边界",
            "status=complete",
            "compatibility_status=pass",
            "total_price_min",
            "total_price_max",
            "页面最低单条价",
            "只能标为 `conditional`",
            "推荐 0 个",
            "不能由 AI 补写市场价",
        )
    )
    assert all(term in safety for term in ("不能包装成“基本全量”", "不能保证账号不会被限制"))
    assert "停止 Codex/MCP 后，检查点会保留，但不会由独立服务在后台继续" not in safety
    assert "关闭 Codex/MCP 会停止推进，不存在独立后台守护进程" not in safety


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
    assert archives[0].name == f"xianyu_shopping_assistant-{RELEASE_VERSION}.tar.gz"
    with tarfile.open(archives[0], mode="r:gz") as archive:
        relative_names = {
            member.name.partition("/")[2] for member in archive.getmembers() if member.name.partition("/")[2]
        }

    assert "pyproject.toml" in relative_names
    assert "src/xianyu_shopping_assistant/__init__.py" in relative_names
    assert "CHANGELOG.md" in relative_names
    assert "THIRD_PARTY_NOTICES.md" in relative_names
    for directory in FORBIDDEN_SDIST_DIRECTORIES:
        assert not any(name == directory or name.startswith(f"{directory}/") for name in relative_names)
