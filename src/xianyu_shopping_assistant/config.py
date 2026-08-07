from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit, urlunsplit

APP_DIRECTORY_NAME: Final = "XianyuShoppingAssistant"
_MAX_IMAGE_URL_LENGTH: Final = 4096
ALLOWED_NAVIGATION_HOSTS: Final = frozenset(
    {
        "www.goofish.com",
        "passport.goofish.com",
    }
)
ALLOWED_IMAGE_HOSTS: Final = frozenset(
    {
        "gw.alicdn.com",
        "img.alicdn.com",
        "g-search1.alicdn.com",
    }
)


class ConfigurationError(ValueError):
    """表示本地固定配置无法安全建立。"""


@dataclass(frozen=True, slots=True)
class NavigationPolicy:
    """一种平台导航的不可变间隔、冷却和滚动预算。"""

    min_interval_seconds: int
    max_interval_seconds: int
    cooldown_after: int
    cooldown_seconds: int
    two_hour_limit: int
    daily_limit: int | None = None
    per_task_limit: int | None = None

    def __post_init__(self) -> None:
        if self.min_interval_seconds <= 0 or self.max_interval_seconds < self.min_interval_seconds:
            raise ConfigurationError("导航间隔必须为递增的正整数范围。")
        if self.cooldown_after <= 0 or self.cooldown_seconds <= 0:
            raise ConfigurationError("冷却批次和冷却时间必须为正整数。")
        if self.two_hour_limit <= 0:
            raise ConfigurationError("两小时预算必须为正整数。")
        if self.daily_limit is not None and self.daily_limit < self.two_hour_limit:
            raise ConfigurationError("每日预算不能小于两小时预算。")
        if self.per_task_limit is not None and self.per_task_limit <= 0:
            raise ConfigurationError("单任务预算必须为正整数。")


@dataclass(frozen=True, slots=True)
class SafetyPolicy:
    """所有采集任务共享且不能由 MCP 降低的安全下限。"""

    search: NavigationPolicy
    detail: NavigationPolicy
    seller: NavigationPolicy
    max_concurrent_platform_tasks: int = 1
    max_query_variants: int = 2
    max_pages_per_keyword: int = 200
    cache_ttl_seconds: int = 10 * 60
    snapshot_retention_days: int = 30
    max_seller_candidates: int = 20
    max_image_candidates: int = 10
    max_images_per_candidate: int = 5
    max_image_bytes: int = 5 * 1024 * 1024
    max_image_edge_pixels: int = 1600


DEFAULT_SAFETY_POLICY: Final = SafetyPolicy(
    search=NavigationPolicy(
        min_interval_seconds=15,
        max_interval_seconds=30,
        cooldown_after=10,
        cooldown_seconds=5 * 60,
        two_hour_limit=20,
        daily_limit=60,
    ),
    detail=NavigationPolicy(
        min_interval_seconds=12,
        max_interval_seconds=24,
        cooldown_after=20,
        cooldown_seconds=5 * 60,
        two_hour_limit=60,
        daily_limit=180,
    ),
    seller=NavigationPolicy(
        min_interval_seconds=20,
        max_interval_seconds=40,
        cooldown_after=5,
        cooldown_seconds=5 * 60,
        two_hour_limit=10,
        per_task_limit=20,
    ),
)


@dataclass(frozen=True, slots=True)
class RuntimePaths:
    """从当前用户 LOCALAPPDATA 派生的固定运行路径。"""

    root: Path
    data_dir: Path
    logs_dir: Path
    exports_dir: Path
    images_dir: Path
    database_path: Path
    encrypted_session_path: Path
    companion_auth_path: Path
    log_file: Path
    companion_log_file: Path
    lifecycle_lock_path: Path

    @classmethod
    def from_local_app_data(cls, local_app_data: str | Path) -> RuntimePaths:
        """在 LOCALAPPDATA 下建立固定且不可越界的路径集合。"""
        base = Path(local_app_data).expanduser()
        if not base.is_absolute():
            raise ConfigurationError("LOCALAPPDATA 必须是绝对路径。")
        base = Path(os.path.abspath(base))
        root = base / APP_DIRECTORY_NAME
        data_dir = _fixed_child(root, "data")
        logs_dir = _fixed_child(root, "logs")
        exports_dir = _fixed_child(root, "exports")
        images_dir = _fixed_child(root, "images")
        return cls(
            root=root,
            data_dir=data_dir,
            logs_dir=logs_dir,
            exports_dir=exports_dir,
            images_dir=images_dir,
            database_path=data_dir / "research.sqlite3",
            encrypted_session_path=data_dir / "storage-state.dpapi",
            companion_auth_path=data_dir / "companion-auth.dpapi",
            log_file=logs_dir / "assistant.log",
            companion_log_file=logs_dir / "companion.log",
            lifecycle_lock_path=base / f"{APP_DIRECTORY_NAME}.lifecycle.lock",
        )

    def ensure_directories(self) -> None:
        """逐级创建固定运行目录，并拒绝路径链中的重解析点。"""
        for directory in (self.root, self.data_dir, self.logs_dir, self.exports_dir, self.images_dir):
            _assert_safe_runtime_path(directory)
            try:
                directory.mkdir(exist_ok=True)
            except OSError:
                raise ConfigurationError("固定运行目录无法安全创建。") from None
            _assert_safe_runtime_path(directory)
            try:
                resolved = directory.resolve(strict=True)
            except OSError:
                raise ConfigurationError("固定运行目录无法安全解析。") from None
            if not directory.is_dir() or not _same_lexical_path(directory, resolved):
                raise ConfigurationError("固定运行目录越过词法路径或不是目录。")


@dataclass(frozen=True, slots=True)
class AppConfig:
    """应用运行路径和不可变安全默认的组合。"""

    paths: RuntimePaths
    safety: SafetyPolicy = field(default=DEFAULT_SAFETY_POLICY, init=False)
    navigation_hosts: frozenset[str] = field(default=ALLOWED_NAVIGATION_HOSTS, init=False)
    image_hosts: frozenset[str] = field(default=ALLOWED_IMAGE_HOSTS, init=False)


def load_config(environment: Mapping[str, str] | None = None) -> AppConfig:
    """只从环境读取 LOCALAPPDATA，拒绝用环境变量覆盖安全预算。"""
    source = os.environ if environment is None else environment
    local_app_data = source.get("LOCALAPPDATA")
    if not local_app_data:
        raise ConfigurationError("缺少 LOCALAPPDATA，无法确定固定运行目录。")
    return AppConfig(paths=RuntimePaths.from_local_app_data(local_app_data))


def is_allowed_navigation_host(host: str) -> bool:
    """判断规范化后的主机是否为允许的平台页面主机。"""
    return _normalize_host(host) in ALLOWED_NAVIGATION_HOSTS


def is_allowed_image_host(host: str) -> bool:
    """判断规范化后的主机是否为允许的图片 CDN 主机。"""
    return _normalize_host(host) in ALLOWED_IMAGE_HOSTS


def normalize_allowed_image_url(value: object) -> str | None:
    """把精确白名单 CDN 的默认端口 HTTP/HTTPS 地址规范为 HTTPS。"""
    if not isinstance(value, str) or not value or len(value) > _MAX_IMAGE_URL_LENGTH:
        return None
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if (
        scheme not in {"http", "https"}
        or host not in ALLOWED_IMAGE_HOSTS
        or parsed.username is not None
        or parsed.password is not None
        or not parsed.path
        or parsed.fragment
        or (scheme == "http" and port is not None)
        or (scheme == "https" and port not in {None, 443})
    ):
        return None
    normalized = urlunsplit(("https", host, parsed.path, parsed.query, ""))
    return normalized if len(normalized) <= _MAX_IMAGE_URL_LENGTH else None


def _fixed_child(root: Path, name: str) -> Path:
    candidate = root / name
    if candidate.parent != root or candidate.name != name:
        raise ConfigurationError("固定运行路径越过了应用目录。")
    return candidate


def _assert_safe_runtime_path(path: Path) -> None:
    for candidate in (path, *path.parents):
        try:
            metadata = os.lstat(candidate)
        except FileNotFoundError:
            continue
        except OSError:
            raise ConfigurationError("固定运行路径无法安全检查。") from None
        attributes = int(getattr(metadata, "st_file_attributes", 0))
        if stat.S_ISLNK(metadata.st_mode) or attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ConfigurationError("固定运行路径包含重解析点，已拒绝启动。")


def _same_lexical_path(left: Path, right: Path) -> bool:
    return os.path.normcase(os.path.abspath(left)) == os.path.normcase(os.path.abspath(right))


def _normalize_host(host: str) -> str:
    return host.lower()
