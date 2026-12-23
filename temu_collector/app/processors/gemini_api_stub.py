"""Reserved stub processor for future Gemini Developer API Key mode."""

from __future__ import annotations

from typing import Literal

from app.models import RunManifest
from app.processors.base import BaseImageProcessor, EngineHealth

_NOT_IMPLEMENTED_MESSAGE = (
    "Gemini API Key 模式尚未启用（当前为预留占位接口）。"
    "请使用 agy CLI 模式，或等待后续版本接入 Gemini Developer API。"
)


class GeminiApiStubProcessor(BaseImageProcessor):
    """Placeholder processor keeping the API Key slot wired in settings/UI."""

    engine_name = "gemini_api_stub"

    def __init__(self, api_key: str = "", base_url: str = "") -> None:
        self.api_key = api_key
        self.base_url = base_url

    async def process_run(self, run_id: str) -> RunManifest:
        """Raise NotImplementedError until Gemini API Key mode is implemented."""
        raise NotImplementedError(_NOT_IMPLEMENTED_MESSAGE)

    async def regenerate_item(
        self,
        run_id: str,
        kind: Literal["cleaned", "temu"],
        item_id: str,
    ) -> RunManifest:
        """Raise NotImplementedError until Gemini API Key mode is implemented."""
        raise NotImplementedError(_NOT_IMPLEMENTED_MESSAGE)

    async def health_check(self) -> EngineHealth:
        """Report that the stubbed Gemini API mode is not yet implemented."""
        return EngineHealth(
            ready=False,
            engine=self.engine_name,
            detail=_NOT_IMPLEMENTED_MESSAGE,
            authenticated=bool(self.api_key),
        )
