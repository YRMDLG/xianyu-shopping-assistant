from __future__ import annotations

import inspect
import json
import logging
from copy import deepcopy
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any, cast

import pytest

from xianyu_shopping_assistant.config import (
    ALLOWED_IMAGE_HOSTS,
    ALLOWED_NAVIGATION_HOSTS,
    APP_DIRECTORY_NAME,
    DEFAULT_SAFETY_POLICY,
    AppConfig,
    ConfigurationError,
    is_allowed_image_host,
    is_allowed_navigation_host,
    load_config,
)
from xianyu_shopping_assistant.logging import (
    REDACTED_TEXT,
    configure_logging,
    log_event,
    redact_for_logging,
    redact_text,
)


def test_runtime_paths_are_fixed_under_local_app_data(tmp_path: Path) -> None:
    config = load_config(
        {
            "LOCALAPPDATA": str(tmp_path),
            "XIANYU_SEARCH_DAILY_LIMIT": "9999",
            "XIANYU_MIN_INTERVAL_SECONDS": "0",
        }
    )
    expected_root = (tmp_path / APP_DIRECTORY_NAME).resolve()

    assert config.paths.root == expected_root
    assert config.paths.database_path == expected_root / "data" / "research.sqlite3"
    assert config.paths.encrypted_session_path == expected_root / "data" / "storage-state.dpapi"
    assert config.paths.companion_auth_path == expected_root / "data" / "companion-auth.dpapi"
    assert config.paths.log_file == expected_root / "logs" / "assistant.log"
    assert config.paths.companion_log_file == expected_root / "logs" / "companion.log"
    assert config.paths.lifecycle_lock_path == tmp_path / "XianyuShoppingAssistant.lifecycle.lock"
    for path in (
        config.paths.data_dir,
        config.paths.logs_dir,
        config.paths.exports_dir,
        config.paths.images_dir,
        config.paths.database_path,
        config.paths.encrypted_session_path,
        config.paths.companion_auth_path,
        config.paths.log_file,
        config.paths.companion_log_file,
    ):
        assert path.is_relative_to(expected_root)

    config.paths.ensure_directories()
    assert all(
        directory.is_dir()
        for directory in (
            config.paths.root,
            config.paths.data_dir,
            config.paths.logs_dir,
            config.paths.exports_dir,
            config.paths.images_dir,
        )
    )

    with pytest.raises(ConfigurationError, match="LOCALAPPDATA"):
        load_config({})
    with pytest.raises(ConfigurationError, match="绝对路径"):
        load_config({"LOCALAPPDATA": "relative"})


def test_safety_defaults_and_host_allowlists_match_plan(tmp_path: Path) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path), "XIANYU_SEARCH_DAILY_LIMIT": "9999"})
    safety = config.safety

    assert (
        safety.search.min_interval_seconds,
        safety.search.max_interval_seconds,
        safety.search.cooldown_after,
        safety.search.cooldown_seconds,
        safety.search.two_hour_limit,
        safety.search.daily_limit,
    ) == (15, 30, 10, 300, 20, 60)
    assert (
        safety.detail.min_interval_seconds,
        safety.detail.max_interval_seconds,
        safety.detail.cooldown_after,
        safety.detail.cooldown_seconds,
        safety.detail.two_hour_limit,
        safety.detail.daily_limit,
    ) == (12, 24, 20, 300, 60, 180)
    assert (
        safety.seller.min_interval_seconds,
        safety.seller.max_interval_seconds,
        safety.seller.cooldown_after,
        safety.seller.cooldown_seconds,
        safety.seller.two_hour_limit,
        safety.seller.per_task_limit,
    ) == (20, 40, 5, 300, 10, 20)
    assert safety.max_query_variants == 2
    assert safety.max_concurrent_platform_tasks == 1
    assert safety.max_pages_per_keyword == 200
    assert safety.cache_ttl_seconds == 600
    assert safety.snapshot_retention_days == 30
    assert (safety.max_seller_candidates, safety.max_image_candidates, safety.max_images_per_candidate) == (20, 10, 5)
    assert (safety.max_image_bytes, safety.max_image_edge_pixels) == (5 * 1024 * 1024, 1600)
    assert safety is DEFAULT_SAFETY_POLICY
    assert config.navigation_hosts == ALLOWED_NAVIGATION_HOSTS
    assert config.image_hosts == ALLOWED_IMAGE_HOSTS

    with pytest.raises(FrozenInstanceError):
        cast(Any, safety).max_pages_per_keyword = 999
    assert set(inspect.signature(AppConfig).parameters) == {"paths"}

    assert is_allowed_navigation_host("WWW.GOOFISH.COM")
    assert is_allowed_navigation_host("passport.goofish.com")
    assert not is_allowed_navigation_host("www.goofish.com.")
    assert not is_allowed_navigation_host("www.goofish.com:443")
    assert not is_allowed_navigation_host("evil.goofish.com")
    assert not is_allowed_navigation_host("www.goofish.com.example.org")
    assert is_allowed_image_host("GW.ALICDN.COM")
    assert is_allowed_image_host("img.alicdn.com")
    assert is_allowed_image_host("g-search1.alicdn.com")
    assert not is_allowed_image_host("evil.alicdn.com")

    manifest = json.loads(Path("generated/tool_manifest.json").read_text(encoding="utf-8"))
    input_names = {name for tool in manifest["tools"] for name in tool["inputSchema"]["properties"]}
    assert input_names.isdisjoint(
        {
            "min_interval_seconds",
            "max_interval_seconds",
            "cooldown_seconds",
            "two_hour_limit",
            "daily_limit",
            "max_pages_per_keyword",
            "navigation_hosts",
            "image_hosts",
            "runtime_path",
            "resume_risk",
        }
    )


def test_redaction_removes_sensitive_names_values_and_full_responses() -> None:
    source = {
        "keyword": "小米7sPRO12+256",
        "Cookie": "cookie-secret",
        "nested": {
            "access_token": "token-secret",
            "Authorization": "Bearer authorization-secret",
            "storage_state": {"cookies": ["state-secret"]},
            "response_body": "full-response-secret",
            "public": "保留字段",
        },
        "binary": b"binary-secret",
    }
    original = deepcopy(source)
    redacted = redact_for_logging(source)
    rendered = repr(redacted).lower()

    for forbidden in (
        "cookie",
        "token",
        "authorization",
        "storage_state",
        "response_body",
        "cookie-secret",
        "token-secret",
        "authorization-secret",
        "state-secret",
        "full-response-secret",
        "binary-secret",
    ):
        assert forbidden not in rendered
    assert "小米7spro12+256" in rendered
    assert "保留字段" in rendered
    assert "已脱敏字段数" in rendered
    assert "二进制内容已隐藏" in rendered
    assert source == original

    text = redact_text(
        "请求 Cookie: a=1; b=2\n"
        'Authorization=Bearer direct-secret token="quoted-secret" password=plain-secret '
        "https://example.invalid/?api_key=query-secret&session=session-secret"
    )
    lowered = text.lower()
    assert REDACTED_TEXT in text
    for forbidden in (
        "cookie",
        "authorization",
        "token",
        "password",
        "api_key",
        "session",
        "direct-secret",
        "quoted-secret",
        "plain-secret",
        "query-secret",
        "session-secret",
    ):
        assert forbidden not in lowered


def test_file_logger_writes_utf8_chinese_without_secrets_or_exception_text(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    logger_name = f"xianyu_test_{id(tmp_path)}"
    configure_logging(config.paths, logger_name=logger_name)
    logger = configure_logging(config.paths, logger_name=logger_name)
    assert len(logger.handlers) == 2

    log_event(
        logger,
        logging.INFO,
        "完成关键词采集测试。",
        keyword="小米7sPRO12+256",
        token="event-secret",
        response={"title": "不应记录完整响应"},
    )
    logger.warning("请求头 Authorization: Bearer direct-secret")
    try:
        raise RuntimeError("Cookie: exception-secret")
    except RuntimeError:
        logger.exception("发生受控测试异常。")
    for handler in logger.handlers:
        handler.flush()

    output = config.paths.log_file.read_text(encoding="utf-8")
    captured = capsys.readouterr()
    lowered = output.lower()
    assert "完成关键词采集测试" in output
    assert "小米7sPRO12+256" in output
    assert "异常类型：RuntimeError" in output
    assert REDACTED_TEXT in output
    assert output.count("完成关键词采集测试") == 1
    assert captured.out == ""
    assert "完成关键词采集测试" in captured.err
    for forbidden in (
        "cookie",
        "token",
        "authorization",
        "event-secret",
        "direct-secret",
        "exception-secret",
        "不应记录完整响应",
    ):
        assert forbidden not in lowered
        assert forbidden not in captured.err.lower()

    with pytest.raises(ValueError, match="中文"):
        log_event(logger, logging.INFO, "english only")

    for handler in logger.handlers[:]:
        logger.removeHandler(handler)
        handler.close()


def test_companion_logger_uses_a_separate_fixed_file(tmp_path: Path) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    logger = configure_logging(
        config.paths,
        logger_name=f"xianyu_companion_test_{id(tmp_path)}",
        log_file=config.paths.companion_log_file,
    )
    log_event(logger, logging.INFO, "记录脱敏 companion 阶段。", stage="response_selection")
    for handler in logger.handlers:
        handler.flush()

    assert "response_selection" in config.paths.companion_log_file.read_text(encoding="utf-8")
    assert not config.paths.log_file.exists()
    with pytest.raises(ValueError, match="固定运行路径"):
        configure_logging(config.paths, log_file=tmp_path / "outside.log")

    for handler in logger.handlers[:]:
        logger.removeHandler(handler)
        handler.close()
