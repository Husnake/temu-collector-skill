"""Background pipeline orchestrator coordinating Taobao collection and AI processing."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Literal

from app.collectors.base import BaseTaobaoCollector
from app.collectors.taobao_chrome import VerificationAbortError
from app.config import AppSettings, SettingsStore
from app.models import NO_MATCH_MESSAGE, RunStatus
from app.processors.base import BaseImageProcessor, record_regenerate_item_failure
from app.state import RunStore

logger = logging.getLogger(__name__)

_ACTIVE_STATUSES = {
    RunStatus.COLLECTING,
    RunStatus.AWAITING_HUMAN_VERIFICATION,
    RunStatus.PROCESSING_AI,
}
_TERMINAL_STATUSES = {
    RunStatus.COMPLETED,
    RunStatus.NO_MATCH,
    RunStatus.FAILED,
    RunStatus.CANCELLED,
}
_VALID_REGEN_KINDS = {"cleaned", "temu"}


class RunActiveError(RuntimeError):
    """Raised when an operation cannot proceed because the run already has an active task."""


class PipelineOrchestrator:
    """Runs Stage 1 collection and Stage 2 AI processing as tracked asyncio tasks."""

    def __init__(
        self,
        store: RunStore,
        settings_store: SettingsStore,
        collector_factory: Callable[[RunStore, bool], BaseTaobaoCollector],
        processor_factory: Callable[[RunStore, AppSettings], BaseImageProcessor],
    ) -> None:
        self.store = store
        self.settings_store = settings_store
        self.collector_factory = collector_factory
        self.processor_factory = processor_factory
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._chrome_lock = asyncio.Lock()

    def is_run_active(self, run_id: str) -> bool:
        """Return True if a background task is currently running for ``run_id``."""
        task = self._tasks.get(run_id)
        return task is not None and not task.done()

    def _register_task(self, run_id: str, task: asyncio.Task[None]) -> asyncio.Task[None]:
        self._tasks[run_id] = task

        def _cleanup(done_task: asyncio.Task[None]) -> None:
            if self._tasks.get(run_id) is done_task:
                self._tasks.pop(run_id, None)

        task.add_done_callback(_cleanup)
        return task

    def start_run(self, run_id: str) -> asyncio.Task[None]:
        """Spawn a background task executing collection and optional AI processing."""
        if self.is_run_active(run_id):
            raise RunActiveError(f"任务 {run_id} 正在运行中")
        self.store.load_manifest(run_id)
        task = asyncio.create_task(
            self._run_full_pipeline(run_id),
            name=f"temu-run-{run_id}",
        )
        return self._register_task(run_id, task)

    def regenerate_item(
        self,
        run_id: str,
        kind: Literal["cleaned", "temu"],
        item_id: str,
    ) -> asyncio.Task[None]:
        """Validate target item and spawn a background single-item regeneration task."""
        if kind not in _VALID_REGEN_KINDS:
            raise ValueError(f"不支持的重生成类型：{kind!r}")
        if self.is_run_active(run_id):
            raise RunActiveError(f"任务 {run_id} 正在运行中，请等待完成或先取消")

        manifest = self.store.load_manifest(run_id)
        if manifest.status in _ACTIVE_STATUSES:
            raise RunActiveError(f"任务 {run_id} 当前状态为 {manifest.status.value}，无法重生成")

        items = manifest.cleaned_items if kind == "cleaned" else manifest.temu_items
        if not any(item.item_id == item_id for item in items):
            raise LookupError(f"未找到 {kind} 项：{item_id}")

        prior_status = manifest.status
        self.store.clear_cancelled(run_id)
        task = asyncio.create_task(
            self._run_regenerate(run_id, kind, item_id, prior_status),
            name=f"temu-regen-{run_id}-{kind}-{item_id}",
        )
        return self._register_task(run_id, task)

    def cancel_run(self, run_id: str) -> bool:
        """Persist cancellation state and cancel any active task for ``run_id``."""
        found = self.store.cancel_run(run_id)
        task = self._tasks.get(run_id)
        if task is not None and not task.done():
            task.cancel()
        return found

    async def shutdown(self) -> None:
        """Cancel all active background tasks and wait for clean termination."""
        tasks = [task for task in self._tasks.values() if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _mark_cancelled_if_not_terminal(self, run_id: str) -> None:
        try:
            manifest = self.store.load_manifest(run_id)
        except FileNotFoundError:
            return
        if manifest.status not in _TERMINAL_STATUSES:
            manifest.status = RunStatus.CANCELLED
            manifest.sub_stage = None
            manifest.verification_reason = None
            self.store.save_manifest(manifest)

    def _mark_failed(self, run_id: str, message: str) -> None:
        try:
            manifest = self.store.load_manifest(run_id)
        except FileNotFoundError:
            return
        if manifest.status == RunStatus.CANCELLED:
            return
        manifest.status = RunStatus.FAILED
        manifest.sub_stage = None
        manifest.verification_reason = None
        manifest.error_message = message
        self.store.save_manifest(manifest)

    async def _run_full_pipeline(self, run_id: str) -> None:
        try:
            manifest = self.store.load_manifest(run_id)
            if self.store.is_cancelled(run_id):
                self._mark_cancelled_if_not_terminal(run_id)
                return

            settings = self.settings_store.load()
            if self._chrome_lock.locked():
                manifest.status = RunStatus.COLLECTING
                manifest.sub_stage = "waiting_for_chrome"
                manifest.error_message = None
                self.store.save_manifest(manifest)

            async with self._chrome_lock:
                if self.store.is_cancelled(run_id):
                    raise asyncio.CancelledError()
                manifest = self.store.load_manifest(run_id)
                manifest.status = RunStatus.COLLECTING
                manifest.sub_stage = "collecting_taobao"
                manifest.error_message = None
                self.store.save_manifest(manifest)

                collector = self.collector_factory(self.store, manifest.is_manual_links)
                candidates = await collector.collect_for_run(
                    run_id,
                    max_shops=settings.max_shops,
                    max_per_shop=settings.max_per_shop,
                    max_total=settings.max_dedup_candidates,
                    detail_shops=settings.detail_shops,
                )

            if self.store.is_cancelled(run_id):
                raise asyncio.CancelledError()

            manifest = self.store.load_manifest(run_id)
            manifest.candidates = list(candidates)
            manifest.verification_reason = None

            if not candidates:
                manifest.match_found = False
                manifest.match_message = NO_MATCH_MESSAGE
                if not manifest.generate_temu_on_no_match:
                    manifest.status = RunStatus.NO_MATCH
                    manifest.sub_stage = None
                    self.store.save_manifest(manifest)
                    return

                manifest.status = RunStatus.COLLECTED
                manifest.sub_stage = "no_match_generating_temu"
                self.store.save_manifest(manifest)

                processor = self.processor_factory(self.store, settings)
                await processor.process_run(run_id)

                latest = self.store.load_manifest(run_id)
                if latest.match_found is not False or latest.match_message != NO_MATCH_MESSAGE:
                    latest.match_found = False
                    latest.match_message = NO_MATCH_MESSAGE
                    self.store.save_manifest(latest)
                return

            manifest.status = RunStatus.COLLECTED
            manifest.sub_stage = "collected"
            self.store.save_manifest(manifest)

            if self.store.is_cancelled(run_id):
                raise asyncio.CancelledError()

            processor = self.processor_factory(self.store, settings)
            await processor.process_run(run_id)

            latest = self.store.load_manifest(run_id)
            if latest.match_found is False and latest.match_message != NO_MATCH_MESSAGE:
                latest.match_message = NO_MATCH_MESSAGE
                self.store.save_manifest(latest)
        except asyncio.CancelledError:
            self._mark_cancelled_if_not_terminal(run_id)
            raise
        except VerificationAbortError as exc:
            self._mark_failed(run_id, str(exc) or "人工验证重试次数超过上限，任务已中止")
        except Exception as exc:
            if self.store.is_cancelled(run_id):
                self._mark_cancelled_if_not_terminal(run_id)
                return
            logger.exception("Pipeline failed for run %s", run_id)
            self._mark_failed(run_id, str(exc) or type(exc).__name__)

    async def _run_regenerate(
        self,
        run_id: str,
        kind: Literal["cleaned", "temu"],
        item_id: str,
        prior_status: RunStatus,
    ) -> None:
        try:
            settings = self.settings_store.load()
            processor = self.processor_factory(self.store, settings)
            await processor.regenerate_item(run_id, kind, item_id)
        except asyncio.CancelledError:
            self._mark_cancelled_if_not_terminal(run_id)
            raise
        except Exception as exc:
            if self.store.is_cancelled(run_id):
                self._mark_cancelled_if_not_terminal(run_id)
                return
            logger.exception("Regenerate failed for run %s (%s:%s)", run_id, kind, item_id)
            record_regenerate_item_failure(
                self.store,
                run_id,
                kind,
                item_id,
                str(exc) or type(exc).__name__,
                prior_status,
            )
