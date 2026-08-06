from __future__ import annotations

import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
README_PATH = ROOT / "README.md"
SAFETY_PATH = ROOT / "docs" / "SAFETY.md"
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
    with tarfile.open(archives[0], mode="r:gz") as archive:
        relative_names = {
            member.name.partition("/")[2] for member in archive.getmembers() if member.name.partition("/")[2]
        }

    assert "pyproject.toml" in relative_names
    assert "src/xianyu_shopping_assistant/__init__.py" in relative_names
    for directory in FORBIDDEN_SDIST_DIRECTORIES:
        assert not any(name == directory or name.startswith(f"{directory}/") for name in relative_names)
