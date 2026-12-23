"""Abstract interface and health model for AI image processing engines."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from app.models import RunManifest, RunStatus
from app.state import RunStore

_TERMINAL_STATUSES = {
    RunStatus.COMPLETED,
    RunStatus.NO_MATCH,
    RunStatus.FAILED,
    RunStatus.CANCELLED,
}


def record_regenerate_item_failure(
    store: RunStore,
    run_id: str,
    kind: Literal["cleaned", "temu"],
    item_id: str,
    message: str,
    prior_status: RunStatus | None,
) -> RunManifest | None:
    """Mark a single regenerated item as failed while preserving prior terminal run status."""
    try:
        manifest = store.load_manifest(run_id)
    except FileNotFoundError:
        return None
    if manifest.status == RunStatus.CANCELLED:
        return manifest

    items = manifest.cleaned_items if kind == "cleaned" else manifest.temu_items
    for item in items:
        if item.item_id == item_id:
            item.status = "failed"
            item.error = message
            break

    manifest.status = (
        prior_status if prior_status in _TERMINAL_STATUSES else RunStatus.FAILED
    )
    manifest.sub_stage = None
    manifest.verification_reason = None
    manifest.error_message = f"单张重生成失败（{kind}:{item_id}）：{message}"
    store.save_manifest(manifest)
    return manifest


def resolve_pipeline_skill_path(
    workspace_dir: Path,
    collector_dir: Path | None = None,
) -> Path:
    """Resolve temu-image-pipeline SKILL.md across repo, bundled-skill, and standalone layouts."""
    ws = Path(workspace_dir)
    effective_collector = (
        Path(collector_dir)
        if collector_dir is not None
        else Path(__file__).resolve().parents[2]
    )
    candidates = (
        ws / ".agents" / "skills" / "temu-image-pipeline" / "SKILL.md",
        ws / "skills" / "temu-image-pipeline" / "SKILL.md",
        ws / "temu_collector" / "skills" / "temu-image-pipeline" / "SKILL.md",
        effective_collector / "skills" / "temu-image-pipeline" / "SKILL.md",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]


class EngineHealth(BaseModel):
    """Availability and authentication status reported by an image processor."""

    ready: bool
    engine: str
    detail: str
    agy_path: str | None = None
    authenticated: bool | None = None


class BaseImageProcessor(ABC):
    """Pluggable interface for verifying, cleaning, and generating Temu images."""

    engine_name: str = ""

    @abstractmethod
    async def process_run(self, run_id: str) -> RunManifest:
        """Run the full AI verification, cleanup, and Temu generation pipeline."""

    @abstractmethod
    async def regenerate_item(
        self,
        run_id: str,
        kind: Literal["cleaned", "temu"],
        item_id: str,
    ) -> RunManifest:
        """Regenerate a single cleaned or Temu-style output item in place."""

    @abstractmethod
    async def health_check(self) -> EngineHealth:
        """Return non-blocking readiness and authentication status."""
