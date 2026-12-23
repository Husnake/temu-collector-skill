"""Connect HTTP+JSON bridge to Antigravity's local ConversationService."""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import Any, Literal

import httpx

from app.models import RunManifest, RunStatus
from app.processors.agy_worker import _build_full_run_prompt, _build_regenerate_prompt
from app.processors.base import (
    BaseImageProcessor,
    EngineHealth,
    record_regenerate_item_failure,
    resolve_pipeline_skill_path,
)
from app.state import RunStore

_TERMINAL_STATUSES = {
    RunStatus.COMPLETED,
    RunStatus.NO_MATCH,
    RunStatus.FAILED,
    RunStatus.CANCELLED,
}
_ACTIVE_RUN_STATES = {
    "RUN_STATE_RUNNING",
    "RUN_STATE_PENDING",
    "RUN_STATE_QUEUED",
    "RUN_STATE_CANCELLING",
}
_VALID_REGEN_KINDS = {"cleaned", "temu"}
_SERVICE_PREFIX = "product.v1.ConversationService"


def _normalize_ls_address(address: str) -> str:
    cleaned = address.strip().rstrip("/")
    if cleaned.startswith("http://"):
        cleaned = cleaned[len("http://") :]
    elif cleaned.startswith("https://"):
        cleaned = cleaned[len("https://") :]
    return cleaned


def _extract_conversation(data: dict[str, Any], method: str) -> dict[str, Any]:
    raw_conv = data.get("conversation") if "conversation" in data else data
    if not isinstance(raw_conv, dict):
        raise ValueError(
            f"Unexpected {method} conversation shape: {type(raw_conv).__name__}"
        )
    return raw_conv


def _extract_run_state(conv: dict[str, Any], method: str) -> str:
    if "state" not in conv:
        return ""
    raw_state = conv.get("state")
    if not isinstance(raw_state, dict):
        raise ValueError(f"Unexpected {method} state shape: {type(raw_state).__name__}")
    raw_run_state = raw_state.get("runState")
    if raw_run_state is None:
        return ""
    if not isinstance(raw_run_state, str):
        raise ValueError(
            f"Unexpected {method} runState shape: {type(raw_run_state).__name__}"
        )
    return raw_run_state


class ConversationApiProcessor(BaseImageProcessor):
    """Drives temu-image-pipeline via local Connect ConversationService RPCs."""

    engine_name = "conversation_api"

    def __init__(
        self,
        store: RunStore,
        ls_address: str | None = None,
        csrf_token: str | None = None,
        project_id: str | None = None,
        workspace_dir: Path | None = None,
        model: str = "flash",
        http_client: httpx.AsyncClient | None = None,
        poll_interval: float = 2.0,
        timeout_seconds: float = 2400.0,
        regenerate_timeout_seconds: float = 600.0,
    ) -> None:
        self.store = store
        raw_addr = (
            os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")
            if ls_address is None
            else ls_address
        )
        self.ls_address = _normalize_ls_address(raw_addr)
        self.csrf_token = (
            os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")
            if csrf_token is None
            else csrf_token
        )
        self.project_id = (
            os.environ.get("ANTIGRAVITY_PROJECT_ID", "")
            if project_id is None
            else project_id
        )
        self.workspace_dir = (
            Path(workspace_dir)
            if workspace_dir is not None
            else Path(__file__).resolve().parents[3]
        )
        self.model = model
        self._http_client = http_client
        self.poll_interval = poll_interval
        self.timeout_seconds = timeout_seconds
        self.regenerate_timeout_seconds = regenerate_timeout_seconds

    @property
    def skill_path(self) -> Path:
        """Return the path to temu-image-pipeline SKILL.md."""
        return resolve_pipeline_skill_path(self.workspace_dir)

    def _headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": self.csrf_token,
        }

    def _endpoint(self, method: str) -> str:
        return f"http://{self.ls_address}/{_SERVICE_PREFIX}/{method}"

    async def health_check(self) -> EngineHealth:
        """Verify ConversationService connection configuration is present."""
        if not self.ls_address or not self.csrf_token:
            return EngineHealth(
                ready=False,
                engine=self.engine_name,
                detail="缺少 ANTIGRAVITY_LS_ADDRESS 或 ANTIGRAVITY_CSRF_TOKEN",
                authenticated=False,
            )
        return EngineHealth(
            ready=True,
            engine=self.engine_name,
            detail=f"ConversationService 已配置：{self.ls_address}",
            authenticated=True,
        )

    async def process_run(self, run_id: str) -> RunManifest:
        """Create a ConversationService job for the full run and poll until idle."""
        run_dir = self.store.run_dir(run_id)
        manifest = self.store.load_manifest(run_id)
        prompt = _build_full_run_prompt(
            self.skill_path,
            run_id,
            run_dir,
            max_cleaned_images=manifest.max_cleaned_images,
            nano_banana_concurrency=manifest.nano_banana_concurrency,
        )
        return await self._run_conversation(
            run_id=run_id,
            title=f"TEMU collect {run_id}",
            prompt=prompt,
            sub_stage="starting_ai",
            timeout_seconds=self.timeout_seconds,
        )

    async def regenerate_item(
        self,
        run_id: str,
        kind: Literal["cleaned", "temu"],
        item_id: str,
    ) -> RunManifest:
        """Create a ConversationService job to regenerate a single output item."""
        if kind not in _VALID_REGEN_KINDS:
            raise ValueError(f"Unsupported regenerate kind: {kind!r}")
        run_dir = self.store.run_dir(run_id)
        prior_status = self.store.load_manifest(run_id).status
        prompt = _build_regenerate_prompt(self.skill_path, run_id, run_dir, kind, item_id)
        return await self._run_conversation(
            run_id=run_id,
            title=f"TEMU regen {run_id} {kind}:{item_id}",
            prompt=prompt,
            sub_stage=f"regenerating_{kind}",
            timeout_seconds=self.regenerate_timeout_seconds,
            regenerate_target=(kind, item_id),
            prior_status=prior_status,
        )

    async def _post_json(
        self,
        client: httpx.AsyncClient,
        method: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        resp = await client.post(
            self._endpoint(method),
            headers=self._headers(),
            json=payload,
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError(f"Unexpected {method} response shape: {type(data).__name__}")
        return data

    async def _fail_run(self, run_id: str, message: str) -> RunManifest:
        latest = self.store.load_manifest(run_id)
        latest.status = RunStatus.FAILED
        latest.sub_stage = None
        latest.error_message = message
        self.store.save_manifest(latest)
        return latest

    async def _run_conversation(
        self,
        run_id: str,
        title: str,
        prompt: str,
        sub_stage: str,
        timeout_seconds: float | None = None,
        regenerate_target: tuple[Literal["cleaned", "temu"], str] | None = None,
        prior_status: RunStatus | None = None,
    ) -> RunManifest:
        effective_timeout = (
            self.timeout_seconds if timeout_seconds is None else timeout_seconds
        )

        async def _record_error(message: str) -> RunManifest:
            if regenerate_target is not None:
                kind, item_id = regenerate_target
                updated = record_regenerate_item_failure(
                    self.store,
                    run_id,
                    kind,
                    item_id,
                    message,
                    prior_status,
                )
                if updated is not None:
                    return updated
            return await self._fail_run(run_id, message)

        if self.store.is_cancelled(run_id):
            manifest = self.store.load_manifest(run_id)
            if manifest.status != RunStatus.CANCELLED:
                manifest.status = RunStatus.CANCELLED
                manifest.sub_stage = None
                manifest.verification_reason = None
                self.store.save_manifest(manifest)
            return manifest

        if not self.ls_address or not self.csrf_token:
            return await _record_error(
                "ConversationService 未配置：缺少 ANTIGRAVITY_LS_ADDRESS 或 ANTIGRAVITY_CSRF_TOKEN",
            )

        manifest = self.store.load_manifest(run_id)
        manifest.status = RunStatus.PROCESSING_AI
        manifest.sub_stage = sub_stage
        manifest.error_message = None
        self.store.save_manifest(manifest)

        create_payload: dict[str, Any] = {
            "title": title,
            "model": self.model,
            "tags": ["temu-collector", run_id],
            "prompt": [{"text": prompt}],
        }
        if self.project_id:
            create_payload["projectId"] = self.project_id

        owns_client = self._http_client is None
        client = self._http_client or httpx.AsyncClient(timeout=30.0)
        try:
            created = await self._post_json(client, "CreateConversation", create_payload)
            conv = _extract_conversation(created, "CreateConversation")
            raw_id = conv.get("id")
            conv_id = raw_id.strip() if isinstance(raw_id, str) else ""
            if not conv_id:
                return await _record_error(
                    "ConversationService CreateConversation 未返回有效的 conversation.id",
                )

            run_state = _extract_run_state(conv, "CreateConversation")
            started = time.monotonic()

            while run_state in _ACTIVE_RUN_STATES:
                if self.store.is_cancelled(run_id):
                    latest = self.store.load_manifest(run_id)
                    if latest.status != RunStatus.CANCELLED:
                        latest.status = RunStatus.CANCELLED
                        latest.sub_stage = None
                        latest.verification_reason = None
                        self.store.save_manifest(latest)
                    return latest

                if (time.monotonic() - started) >= effective_timeout:
                    return await _record_error(
                        f"ConversationService 处理超时（超过 {int(effective_timeout)} 秒）",
                    )

                await asyncio.sleep(self.poll_interval)
                polled = await self._post_json(
                    client,
                    "GetConversation",
                    {"conversationId": conv_id},
                )
                polled_conv = _extract_conversation(polled, "GetConversation")
                run_state = _extract_run_state(polled_conv, "GetConversation")

            if self.store.is_cancelled(run_id):
                latest = self.store.load_manifest(run_id)
                if latest.status != RunStatus.CANCELLED:
                    latest.status = RunStatus.CANCELLED
                    latest.sub_stage = None
                    latest.verification_reason = None
                    self.store.save_manifest(latest)
                return latest

            if run_state != "RUN_STATE_IDLE":
                return await _record_error(
                    f"ConversationService 会话异常结束（{run_state or 'unknown'}）",
                )

            latest = self.store.load_manifest(run_id)
            if regenerate_target is not None and latest.status == RunStatus.FAILED:
                kind, item_id = regenerate_target
                items = latest.cleaned_items if kind == "cleaned" else latest.temu_items
                existing_err = next(
                    (item.error for item in items if item.item_id == item_id and item.error),
                    None,
                )
                return await _record_error(
                    existing_err or latest.error_message or "单张重生成失败",
                )
            if latest.status in _TERMINAL_STATUSES:
                return latest
            return await _record_error(
                f"ConversationService 会话已结束（{run_state or 'unknown'}），但未写入终态结果",
            )
        except httpx.HTTPStatusError as exc:
            return await _record_error(
                f"ConversationService HTTP 错误：{exc.response.status_code} {exc.response.text[:300]}",
            )
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            return await _record_error(
                f"ConversationService 调用失败：{exc}",
            )
        finally:
            if owns_client:
                await client.aclose()
