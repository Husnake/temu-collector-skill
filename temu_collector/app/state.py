"""Atomic file-backed run state store and human-verification coordination."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from pydantic import ValidationError

from app.config import DEFAULT_TEMU_TEMPLATES, TemuPreset, TemuTemplate, atomic_write_text
from app.models import RunManifest, RunStatus, utc_now_iso

_ALLOWED_IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "webp", "bmp", "gif"}
_ACTIVE_RECOVERY_STATUSES = {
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


def _sanitize_extension(filename: str) -> str:
    """Extract a safe image file extension, defaulting to 'jpg'."""
    suffix = Path(filename).suffix.lower()
    cleaned = re.sub(r"[^a-z0-9]", "", suffix)
    if cleaned in _ALLOWED_IMAGE_EXTENSIONS:
        return cleaned
    return "jpg"


def _validate_run_id(run_id: str) -> str:
    """Ensure run_id is a single safe path segment."""
    if not run_id or run_id.startswith(".") or "/" in run_id or "\\" in run_id or ".." in run_id:
        raise ValueError(f"Invalid run_id: {run_id!r}")
    return run_id


class RunStore:
    """Manages run directories, atomic manifest persistence, and verification/cancel flags."""

    def __init__(self, runs_dir: Path) -> None:
        self.runs_dir = Path(runs_dir)
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self._verification_events: dict[str, asyncio.Event] = {}
        self._cancelled_runs: set[str] = set()

    def run_dir(self, run_id: str) -> Path:
        """Return the directory path for a given run_id."""
        safe_id = _validate_run_id(run_id)
        return self.runs_dir / safe_id

    def manifest_path(self, run_id: str) -> Path:
        """Return the manifest.json path for a given run_id."""
        return self.run_dir(run_id) / "manifest.json"

    def create_run(
        self,
        source_bytes: bytes,
        source_filename: str,
        product_hint: str,
        temu_preset: TemuPreset,
        generate_temu_on_no_match: bool,
        templates: list[TemuTemplate] | None,
        manual_urls: list[str] | None,
        max_cleaned_images: int = 15,
        nano_banana_concurrency: int = 5,
    ) -> RunManifest:
        """Create a new run directory tree, save source image, and persist initial manifest."""
        now_dt = datetime.now(timezone.utc)
        run_id = f"{now_dt.strftime('%Y%m%d_%H%M%S_%f')}_{uuid4().hex[:6]}"
        rdir = self.run_dir(run_id)
        for sub in ("raw", "candidates", "01_cleaned", "02_temu_style", "logs"):
            (rdir / sub).mkdir(parents=True, exist_ok=True)

        ext = _sanitize_extension(source_filename)
        safe_source_name = f"source.{ext}"
        (rdir / safe_source_name).write_bytes(source_bytes)

        urls = list(manual_urls) if manual_urls else []
        resolved_templates = (
            [t.model_copy() for t in templates]
            if templates is not None
            else [t.model_copy() for t in DEFAULT_TEMU_TEMPLATES]
        )
        now_iso = now_dt.isoformat()
        manifest = RunManifest(
            run_id=run_id,
            created_at=now_iso,
            updated_at=now_iso,
            status=RunStatus.CREATED,
            source_filename=safe_source_name,
            product_hint=product_hint,
            temu_preset=temu_preset,
            generate_temu_on_no_match=generate_temu_on_no_match,
            max_cleaned_images=max_cleaned_images,
            nano_banana_concurrency=nano_banana_concurrency,
            is_manual_links=bool(urls),
            manual_urls=urls,
            templates=resolved_templates,
        )
        self.save_manifest(manifest)
        return manifest

    def load_manifest(self, run_id: str) -> RunManifest:
        """Load and validate a run's manifest from disk."""
        mpath = self.manifest_path(run_id)
        if not mpath.is_file():
            raise FileNotFoundError(f"Manifest not found for run {run_id!r}")
        return RunManifest.model_validate_json(mpath.read_text(encoding="utf-8"))

    def save_manifest(self, manifest: RunManifest) -> None:
        """Atomically persist manifest.json via a same-directory temporary file and os.replace."""
        target = self.manifest_path(manifest.run_id)
        manifest.updated_at = utc_now_iso()
        atomic_write_text(target, manifest.model_dump_json(indent=2), prefix=".manifest_")

    def list_runs(self) -> list[RunManifest]:
        """List all valid run manifests sorted newest first."""
        if not self.runs_dir.is_dir():
            return []
        manifests: list[RunManifest] = []
        for entry in self.runs_dir.iterdir():
            if not entry.is_dir():
                continue
            mpath = entry / "manifest.json"
            if not mpath.is_file():
                continue
            try:
                manifests.append(RunManifest.model_validate_json(mpath.read_text(encoding="utf-8")))
            except (OSError, ValidationError):
                continue
        manifests.sort(key=lambda m: (m.created_at, m.run_id), reverse=True)
        return manifests

    def recover_stale_runs(self) -> list[str]:
        """Mark runs left in active states across a restart as FAILED."""
        recovered: list[str] = []
        for manifest in self.list_runs():
            if manifest.status in _ACTIVE_RECOVERY_STATUSES:
                manifest.status = RunStatus.FAILED
                manifest.verification_reason = None
                manifest.error_message = "服务重启导致任务中断，请重新发起或重试"
                self.save_manifest(manifest)
                recovered.append(manifest.run_id)
        return recovered

    def request_human_verification(self, run_id: str, reason: str) -> asyncio.Event:
        """Pause a run for human verification and return an asyncio.Event to await."""
        ev = asyncio.Event()
        if self.is_cancelled(run_id):
            ev.set()
            return ev
        manifest = self.load_manifest(run_id)
        manifest.status = RunStatus.AWAITING_HUMAN_VERIFICATION
        manifest.verification_reason = reason
        self.save_manifest(manifest)
        self._verification_events[run_id] = ev
        return ev

    def resume_run(self, run_id: str) -> bool:
        """Signal human verification completion and resume collection."""
        try:
            manifest = self.load_manifest(run_id)
        except FileNotFoundError:
            return False
        if run_id in self._cancelled_runs or manifest.status == RunStatus.CANCELLED:
            return False
        if manifest.status != RunStatus.AWAITING_HUMAN_VERIFICATION:
            return False

        manifest.status = RunStatus.COLLECTING
        manifest.verification_reason = None
        self.save_manifest(manifest)
        ev = self._verification_events.pop(run_id, None)
        if ev is not None:
            ev.set()
        return True

    def cancel_run(self, run_id: str) -> bool:
        """Mark a run as cancelled and unblock any waiting verification event."""
        try:
            manifest = self.load_manifest(run_id)
        except FileNotFoundError:
            return False
        if manifest.status not in _TERMINAL_STATUSES:
            self._cancelled_runs.add(run_id)
            manifest.status = RunStatus.CANCELLED
            manifest.verification_reason = None
            self.save_manifest(manifest)
        ev = self._verification_events.pop(run_id, None)
        if ev is not None:
            ev.set()
        return True

    def clear_cancelled(self, run_id: str) -> None:
        """Clear any stale in-memory cancellation marker for a run."""
        self._cancelled_runs.discard(run_id)

    def is_cancelled(self, run_id: str) -> bool:
        """Return True if the run has been cancelled."""
        if run_id in self._cancelled_runs:
            return True
        try:
            manifest = self.load_manifest(run_id)
        except (FileNotFoundError, ValidationError, ValueError):
            return False
        return manifest.status == RunStatus.CANCELLED
