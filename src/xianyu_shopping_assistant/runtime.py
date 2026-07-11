from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol, cast

from xianyu_shopping_assistant.analysis import ResearchAnalyzer
from xianyu_shopping_assistant.collector import CollectorPlatform, ResearchCollector
from xianyu_shopping_assistant.config import AppConfig, load_config
from xianyu_shopping_assistant.enrichment import (
    HttpxImageFetcher,
    ImageFetcher,
    ImageStore,
    ResearchEnricher,
    ResearchPipeline,
    SellerProfilePlatform,
)
from xianyu_shopping_assistant.platform import GoofishPagePlatform, PageSession
from xianyu_shopping_assistant.safety import SafetyRepository
from xianyu_shopping_assistant.service import AssistantService, LoginSession
from xianyu_shopping_assistant.session import (
    LoginState,
    create_authenticated_page_session,
    create_chrome_login_session,
)
from xianyu_shopping_assistant.storage import initialize_database
from xianyu_shopping_assistant.worker import ResearchWorker


class RuntimeErrorBase(RuntimeError):
    """表示 MCP 前台运行时无法安全启动或收尾。"""


class RuntimeStateError(RuntimeErrorBase):
    """表示运行时生命周期调用顺序无效。"""


class RuntimeWorkerError(RuntimeErrorBase):
    """表示后台 worker 意外退出，MCP 不应继续接受新任务。"""


class ConnectionFactory(Protocol):
    """为同一个固定数据库建立互不共享的 SQLite 连接。"""

    def __call__(self, database_path: Path) -> sqlite3.Connection: ...


class RuntimePlatform(CollectorPlatform, SellerProfilePlatform, Protocol):
    """生产 worker 所需的搜索、详情和卖家公开页面端口。"""

    async def aclose(self) -> None: ...


@dataclass(frozen=True, slots=True)
class RuntimeDependencies:
    """仅供离线集成测试替换 I/O 边界，不允许覆盖安全预算。"""

    page_session: PageSession | None = None
    login_session: LoginSession | None = None
    platform: RuntimePlatform | None = None
    image_fetcher: ImageFetcher | None = None
    connection_factory: ConnectionFactory = initialize_database
    clock: Callable[[], datetime] | None = None
    poll_interval_seconds: float = 1.0

    def __post_init__(self) -> None:
        if self.poll_interval_seconds <= 0:
            raise RuntimeStateError("worker 轮询间隔必须大于零。")


class AssistantRuntime:
    """统一管理一个 MCP 服务连接、一个 worker 连接及其前台协程。"""

    def __init__(
        self,
        service: AssistantService,
        worker: ResearchWorker,
        platform: RuntimePlatform,
        *,
        service_connection: sqlite3.Connection,
        worker_connection: sqlite3.Connection,
        poll_interval_seconds: float,
    ) -> None:
        if service_connection is worker_connection:
            raise RuntimeStateError("MCP 服务与 worker 必须使用独立 SQLite 连接。")
        self.service = service
        self._worker = worker
        self._platform = platform
        self._service_connection = service_connection
        self._worker_connection = worker_connection
        self._poll_interval_seconds = poll_interval_seconds
        self._stop_event = asyncio.Event()
        self._worker_task: asyncio.Task[None] | None = None
        self._worker_failure: BaseException | None = None
        self._lifecycle_lock = asyncio.Lock()
        self._cleanup_task: asyncio.Task[None] | None = None
        self._closed = False

    @property
    def is_running(self) -> bool:
        """仅在 worker 协程已经启动且尚未结束时返回真。"""
        task = self._worker_task
        return not self._stop_event.is_set() and not self._closed and task is not None and not task.done()

    async def start(self) -> None:
        """幂等启动唯一后台 worker，不注册服务或自启动项。"""
        async with self._lifecycle_lock:
            if self._closed or self._stop_event.is_set():
                raise RuntimeStateError("运行时已经关闭，不能重新启动。")
            if self._worker_task is not None:
                if self._worker_task.done():
                    try:
                        self._worker_failure = self._worker_task.exception()
                    except asyncio.CancelledError as error:
                        self._worker_failure = error
                    raise RuntimeWorkerError("后台 worker 已经退出，不能静默重新启动。") from None
                return
            self._worker_task = asyncio.create_task(
                self._worker.run_until_stopped(
                    self._stop_event,
                    poll_interval_seconds=self._poll_interval_seconds,
                ),
                name="xianyu-research-worker",
            )
            self._worker_task.add_done_callback(self._capture_worker_result)
        await asyncio.sleep(0)

    async def wait_failed(self) -> None:
        """等待 worker 意外退出；正常关闭不会被报告为故障。"""
        task = self._worker_task
        if task is None:
            raise RuntimeStateError("运行时尚未启动。")
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            raise
        except Exception:
            raise RuntimeWorkerError("后台 worker 异常退出，MCP 已停止继续接收任务。") from None
        if self._stop_event.is_set():
            return
        raise RuntimeWorkerError("后台 worker 意外退出，MCP 已停止继续接收任务。") from None

    async def stop(self) -> None:
        """幂等停止 worker，等待页面清理后依次关闭两个数据库连接。"""
        async with self._lifecycle_lock:
            if self._closed:
                return
            if self._cleanup_task is not None and self._cleanup_task.done():
                try:
                    cleanup_error = self._cleanup_task.exception()
                except asyncio.CancelledError:
                    cleanup_error = RuntimeStateError("运行时清理任务被取消。")
                if cleanup_error is not None:
                    self._cleanup_task = None
            if self._cleanup_task is None:
                self._stop_event.set()
                self._cleanup_task = asyncio.create_task(
                    self._cleanup(),
                    name="xianyu-runtime-cleanup",
                )
            cleanup_task = self._cleanup_task
        try:
            await asyncio.shield(cleanup_task)
        except asyncio.CancelledError:
            await cleanup_task
            raise

    async def __aenter__(self) -> AssistantRuntime:
        await self.start()
        return self

    async def __aexit__(self, _type: object, _value: object, _traceback: object) -> None:
        await self.stop()

    def _capture_worker_result(self, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        try:
            self._worker_failure = task.exception()
        except asyncio.CancelledError:
            return

    async def _cleanup(self) -> None:
        await self.service.begin_shutdown()
        task = self._worker_task
        if task is not None:
            try:
                await task
            except BaseException as error:
                self._worker_failure = error
        await self._platform.aclose()
        self._worker_connection.close()
        self.service.close()
        self._closed = True


def create_runtime(
    config: AppConfig | None = None,
    *,
    dependencies: RuntimeDependencies | None = None,
) -> AssistantRuntime:
    """装配生产服务和 worker；构造过程不启动 Chrome 或访问平台。"""
    runtime_config = load_config() if config is None else config
    runtime_config.paths.ensure_directories()
    resolved = RuntimeDependencies() if dependencies is None else dependencies
    service_connection: sqlite3.Connection | None = None
    worker_connection: sqlite3.Connection | None = None
    try:
        service_connection = resolved.connection_factory(runtime_config.paths.database_path)
        worker_connection = resolved.connection_factory(runtime_config.paths.database_path)
        if service_connection is worker_connection:
            raise RuntimeStateError("连接工厂返回了同一个 SQLite 连接。")

        login_session, page_session = _create_sessions(
            runtime_config,
            service_connection,
            dependencies=resolved,
        )
        platform: RuntimePlatform
        if resolved.platform is not None:
            platform = resolved.platform
        else:
            platform = cast(RuntimePlatform, GoofishPagePlatform(page_session))
        image_fetcher = resolved.image_fetcher or HttpxImageFetcher()
        clock = resolved.clock or (lambda: datetime.now(UTC))

        def login_available() -> bool:
            return login_session.status() is LoginState.SAVED

        service_enrichment = ResearchEnricher(
            service_connection,
            platform,
            image_fetcher,
            ImageStore(runtime_config.paths.images_dir),
            clock=clock,
            login_available=login_available,
        )
        service = AssistantService(
            service_connection,
            login_session,
            exports_dir=runtime_config.paths.exports_dir,
            images_dir=runtime_config.paths.images_dir,
            enrichment_submitter=service_enrichment,
        )

        collector = ResearchCollector(
            worker_connection,
            platform,
            clock=clock,
            login_available=login_available,
        )
        enricher = ResearchEnricher(
            worker_connection,
            platform,
            image_fetcher,
            ImageStore(runtime_config.paths.images_dir),
            clock=clock,
            login_available=login_available,
        )
        analyzer = ResearchAnalyzer(worker_connection)
        pipeline = ResearchPipeline(collector, enricher, finalizer=analyzer)
        worker = ResearchWorker(
            worker_connection,
            SafetyRepository(worker_connection),
            pipeline,
            clock=clock,
        )
        return AssistantRuntime(
            service,
            worker,
            platform,
            service_connection=service_connection,
            worker_connection=worker_connection,
            poll_interval_seconds=resolved.poll_interval_seconds,
        )
    except Exception:
        if worker_connection is not None:
            worker_connection.close()
        if service_connection is not None:
            service_connection.close()
        raise


def _create_sessions(
    config: AppConfig,
    service_connection: sqlite3.Connection,
    *,
    dependencies: RuntimeDependencies,
) -> tuple[LoginSession, PageSession]:
    page_session = dependencies.page_session
    login_session = dependencies.login_session
    if page_session is None:
        page_session = create_authenticated_page_session(config)
    if login_session is None:
        if dependencies.page_session is not None:
            login_session = cast(LoginSession, dependencies.page_session)
        else:
            login_session = create_chrome_login_session(config, SafetyRepository(service_connection))
    return login_session, page_session
