"""Headless agy CLI processor bridge driving temu-image-pipeline Skill."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, TextIO

from app.config import load_verified_engine_hint
from app.models import RunManifest, RunStatus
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
_DEFAULT_AUTH_DIR = Path.home() / ".gemini" / "antigravity-cli"
_STREAM_LINE_LIMIT = 8 * 1024 * 1024
_MAX_LOG_TAIL_LINES = 30
_MAX_LOG_TAIL_BYTES = 64 * 1024
_MAX_LOG_LINE_CHARS = 500
_MAX_LOG_TAIL_CHARS = 4096
_VALID_REGEN_KINDS = {"cleaned", "temu"}


def parse_agy_stream_line(line: str) -> dict[str, Any] | None:
    """Parse one NDJSON line from agy stream-json output.

    Supports real agy 1.5.31 ``"event"`` records (``init``, ``step_update``,
    ``result``) as well as legacy/mock ``"type"`` records.
    """
    stripped = line.strip()
    if not stripped:
        return None
    try:
        payload = json.loads(stripped)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None

    kind = payload.get("event") or payload.get("type")
    if not isinstance(kind, str) or not kind:
        return None

    return {
        "kind": kind,
        "tool_name": payload.get("tool_name"),
        "state": payload.get("state"),
        "step_type": payload.get("step_type"),
        "subagent_info": payload.get("subagent_info"),
        "text_delta": payload.get("text_delta"),
        "status": payload.get("status"),
        "response": payload.get("response"),
        "message": payload.get("message"),
        "duration_seconds": payload.get("duration_seconds"),
        "num_turns": payload.get("num_turns"),
        "raw": payload,
    }


def _read_log_tail(
    log_path: Path,
    max_lines: int = _MAX_LOG_TAIL_LINES,
    max_bytes: int = _MAX_LOG_TAIL_BYTES,
    max_line_chars: int = _MAX_LOG_LINE_CHARS,
    max_total_chars: int = _MAX_LOG_TAIL_CHARS,
) -> str:
    """Return a bounded tail of a worker log file without loading the full file."""
    if not log_path.is_file():
        return ""
    try:
        with log_path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            file_size = fh.tell()
            seek_pos = max(0, file_size - max_bytes)
            fh.seek(seek_pos, os.SEEK_SET)
            raw = fh.read(max_bytes)
    except OSError:
        return ""
    lines = raw.decode("utf-8", errors="replace").splitlines()
    if seek_pos > 0 and len(lines) > 1:
        lines = lines[1:]
    non_empty = [line for line in lines if line.strip()][-max_lines:]
    truncated_lines: list[str] = []
    for line in non_empty:
        if len(line) <= max_line_chars:
            truncated_lines.append(line)
        elif seek_pos > 0 and len(non_empty) == 1:
            truncated_lines.append(f"…{line[-(max_line_chars - 1) :]}")
        else:
            truncated_lines.append(f"{line[: max_line_chars - 1]}…")
    joined = "\n".join(truncated_lines)
    if len(joined) > max_total_chars:
        if max_total_chars <= 1:
            return joined[-max_total_chars:]
        return f"…{joined[-(max_total_chars - 1) :]}"
    return joined


def _signal_process_group(proc: asyncio.subprocess.Process, sig: int) -> None:
    """Send a signal to the subprocess group (falling back to the process itself)."""
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.send_signal(sig)
        except (ProcessLookupError, OSError):
            pass


def _resolve_executable(agy_bin: str) -> Path | None:
    """Resolve an executable path directly or via PATH."""
    candidate = Path(agy_bin).expanduser()
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return candidate
    if "/" not in agy_bin:
        found = shutil.which(agy_bin)
        if found:
            resolved = Path(found)
            if os.access(resolved, os.X_OK):
                return resolved
    return None


def _build_full_run_prompt(
    skill_path: Path,
    run_id: str,
    run_dir: Path,
    max_cleaned_images: int = 15,
    nano_banana_concurrency: int = 5,
    collector_dir: Path | None = None,
) -> str:
    """Build the headless prompt invoking temu-image-pipeline in full run mode."""
    resolved_collector_dir = (
        Path(collector_dir).resolve()
        if collector_dir is not None
        else Path(run_dir).resolve().parent.parent
    )
    return (
        f"Read and strictly follow the skill at {skill_path} "
        f"(skill name: temu-image-pipeline) in Full run mode.\n"
        f"run_id={run_id}\n"
        f"run_dir={run_dir}\n"
        f"collector_dir={resolved_collector_dir}\n"
        f"max_cleaned_images={max_cleaned_images}\n"
        f"nano_banana_concurrency={nano_banana_concurrency}\n"
        "Execute Stages 2.1 through 2.4, select at most "
        f"{max_cleaned_images} diverse cleaned images in Stage 2.2, invoke "
        "image-generator subagents concurrently in parallel batches of up to "
        f"{nano_banana_concurrency} calls per turn (splitting Stage 2.4 templates "
        f"into batches of {nano_banana_concurrency}), run postprocess.py on every "
        "generated output, update manifest.json atomically after each batch, and "
        "write the final terminal status before exiting."
    )


def _build_regenerate_prompt(
    skill_path: Path,
    run_id: str,
    run_dir: Path,
    kind: Literal["cleaned", "temu"],
    item_id: str,
    collector_dir: Path | None = None,
) -> str:
    """Build the headless prompt invoking temu-image-pipeline in single-item mode."""
    resolved_collector_dir = (
        Path(collector_dir).resolve()
        if collector_dir is not None
        else Path(run_dir).resolve().parent.parent
    )
    return (
        f"Read and strictly follow the skill at {skill_path} "
        f"(skill name: temu-image-pipeline) in Single-item regenerate mode.\n"
        f"run_id={run_id}\n"
        f"run_dir={run_dir}\n"
        f"collector_dir={resolved_collector_dir}\n"
        f"only_kind={kind}\n"
        f"only_item_id={item_id}\n"
        "Regenerate only this single item, run postprocess.py, update only this entry "
        "in manifest.json atomically while keeping all other items intact, and restore "
        "the terminal status before exiting."
    )


class AgyCliProcessor(BaseImageProcessor):
    """Spawns headless ``agy -p`` workers to execute the Nano Banana skill."""

    engine_name = "agy_cli"

    def __init__(
        self,
        store: RunStore,
        workspace_dir: Path,
        agy_bin: str | None = None,
        agy_flags: list[str] | None = None,
        model: str = "",
        command_builder: Callable[[str, Path], list[str]] | None = None,
        timeout_seconds: float = 2400.0,
        regenerate_timeout_seconds: float = 600.0,
        poll_interval: float = 0.25,
        terminate_grace_seconds: float = 3.0,
        auth_dir: Path | None = None,
    ) -> None:
        hint = load_verified_engine_hint()
        self.store = store
        self.workspace_dir = Path(workspace_dir)
        self.agy_bin = agy_bin if agy_bin is not None else str(hint["agy_bin"])
        self.agy_flags = (
            list(agy_flags) if agy_flags is not None else list(hint["agy_flags"])
        )
        self.model = model.strip()
        self._command_builder = command_builder
        self.timeout_seconds = timeout_seconds
        self.regenerate_timeout_seconds = regenerate_timeout_seconds
        self.poll_interval = poll_interval
        self.terminate_grace_seconds = terminate_grace_seconds
        self.auth_dir = Path(auth_dir) if auth_dir is not None else _DEFAULT_AUTH_DIR

    @property
    def skill_path(self) -> Path:
        """Return the expected path to temu-image-pipeline SKILL.md."""
        return resolve_pipeline_skill_path(self.workspace_dir)

    def build_command(self, prompt: str, run_dir: Path) -> list[str]:
        """Build the subprocess command line for an agy invocation."""
        if self._command_builder is not None:
            return list(self._command_builder(prompt, run_dir))
        cmd = [self.agy_bin, *self.agy_flags]
        if self.model:
            cmd.extend(["--model", self.model])
        cmd.extend(["-p", prompt])
        return cmd

    async def process_run(self, run_id: str) -> RunManifest:
        """Execute the full AI pipeline for ``run_id`` via agy CLI."""
        run_dir = self.store.run_dir(run_id)
        manifest = self.store.load_manifest(run_id)
        prompt = _build_full_run_prompt(
            self.skill_path,
            run_id,
            run_dir,
            max_cleaned_images=manifest.max_cleaned_images,
            nano_banana_concurrency=manifest.nano_banana_concurrency,
        )
        return await self._execute(
            run_id=run_id,
            prompt=prompt,
            timeout_seconds=self.timeout_seconds,
            sub_stage="starting_ai",
        )

    async def regenerate_item(
        self,
        run_id: str,
        kind: Literal["cleaned", "temu"],
        item_id: str,
    ) -> RunManifest:
        """Regenerate a single cleaned or Temu output item via agy CLI."""
        if kind not in _VALID_REGEN_KINDS:
            raise ValueError(f"Unsupported regenerate kind: {kind!r}")
        run_dir = self.store.run_dir(run_id)
        prior_status = self.store.load_manifest(run_id).status
        prompt = _build_regenerate_prompt(self.skill_path, run_id, run_dir, kind, item_id)
        return await self._execute(
            run_id=run_id,
            prompt=prompt,
            timeout_seconds=self.regenerate_timeout_seconds,
            sub_stage=f"regenerating_{kind}",
            regenerate_target=(kind, item_id),
            prior_status=prior_status,
        )

    async def health_check(self) -> EngineHealth:
        """Check local agy binary availability and login directory without blocking."""
        resolved = _resolve_executable(self.agy_bin)
        if resolved is None:
            return EngineHealth(
                ready=False,
                engine=self.engine_name,
                detail=f"未找到可执行的 agy CLI：{self.agy_bin}",
                agy_path=self.agy_bin,
                authenticated=False,
            )

        if not self.auth_dir.is_dir():
            return EngineHealth(
                ready=False,
                engine=self.engine_name,
                detail=(
                    f"已找到 agy CLI（{resolved}），但未检测到登录状态目录 "
                    f"{self.auth_dir}，请先在终端执行 agy login"
                ),
                agy_path=str(resolved),
                authenticated=False,
            )

        return EngineHealth(
            ready=True,
            engine=self.engine_name,
            detail=f"agy CLI 就绪：{resolved}",
            agy_path=str(resolved),
            authenticated=True,
        )

    async def _drain_stream(
        self,
        stream: asyncio.StreamReader | None,
        log_fh: TextIO,
        prefix: str,
        is_stdout: bool,
    ) -> None:
        if stream is None:
            return
        while True:
            try:
                raw_line = await stream.readline()
            except ValueError as exc:
                log_fh.write(f"[{prefix} truncated-line] {exc}\n")
                log_fh.flush()
                continue
            if not raw_line:
                break
            text = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
            if is_stdout:
                parsed = parse_agy_stream_line(text)
                if parsed is not None:
                    log_fh.write(f"{text}\n")
                else:
                    log_fh.write(f"[{prefix}] {text}\n")
            else:
                log_fh.write(f"[{prefix}] {text}\n")
            log_fh.flush()

    async def _terminate_subprocess(self, proc: asyncio.subprocess.Process) -> None:
        _signal_process_group(proc, signal.SIGTERM)
        try:
            await asyncio.wait_for(proc.wait(), timeout=self.terminate_grace_seconds)
        except TimeoutError:
            _signal_process_group(proc, signal.SIGKILL)
            await proc.wait()

    async def _execute(
        self,
        run_id: str,
        prompt: str,
        timeout_seconds: float,
        sub_stage: str,
        regenerate_target: tuple[Literal["cleaned", "temu"], str] | None = None,
        prior_status: RunStatus | None = None,
    ) -> RunManifest:
        def _record_error(message: str) -> RunManifest:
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
            latest_err = self.store.load_manifest(run_id)
            latest_err.status = RunStatus.FAILED
            latest_err.sub_stage = None
            latest_err.error_message = message
            self.store.save_manifest(latest_err)
            return latest_err

        run_dir = self.store.run_dir(run_id)
        log_path = run_dir / "logs" / "worker.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)

        manifest = self.store.load_manifest(run_id)
        if self.store.is_cancelled(run_id):
            if manifest.status != RunStatus.CANCELLED:
                manifest.status = RunStatus.CANCELLED
                manifest.sub_stage = None
                manifest.verification_reason = None
                self.store.save_manifest(manifest)
            return manifest

        manifest.status = RunStatus.PROCESSING_AI
        manifest.sub_stage = sub_stage
        manifest.error_message = None
        self.store.save_manifest(manifest)

        cmd = self.build_command(prompt, run_dir)
        cancelled = False
        timed_out = False
        returncode: int | None = None

        with log_path.open("a", encoding="utf-8") as log_fh:
            log_fh.write(f"[worker] starting command: {cmd[0]} (run_id={run_id})\n")
            log_fh.flush()
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    cwd=str(self.workspace_dir),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    start_new_session=True,
                    limit=_STREAM_LINE_LIMIT,
                )
            except OSError as exc:
                log_fh.write(f"[worker] failed to spawn subprocess: {exc}\n")
                log_fh.flush()
                return _record_error(f"无法启动 AI 工作进程：{exc}")

            stdout_task = asyncio.create_task(
                self._drain_stream(proc.stdout, log_fh, "stdout", is_stdout=True)
            )
            stderr_task = asyncio.create_task(
                self._drain_stream(proc.stderr, log_fh, "stderr", is_stdout=False)
            )
            wait_task = asyncio.create_task(proc.wait())
            started = time.monotonic()

            try:
                while not wait_task.done():
                    if self.store.is_cancelled(run_id):
                        cancelled = True
                        log_fh.write("[worker] cancellation requested, sending SIGTERM\n")
                        log_fh.flush()
                        await self._terminate_subprocess(proc)
                        break
                    if (time.monotonic() - started) >= timeout_seconds:
                        timed_out = True
                        log_fh.write(
                            f"[worker] timeout reached ({timeout_seconds}s), sending SIGTERM\n"
                        )
                        log_fh.flush()
                        await self._terminate_subprocess(proc)
                        break
                    try:
                        await asyncio.wait_for(
                            asyncio.shield(wait_task), timeout=self.poll_interval
                        )
                    except TimeoutError:
                        continue

                if wait_task.done():
                    returncode = wait_task.result()
                else:
                    returncode = await wait_task

                # Give stream readers a short window to flush remaining buffered output.
                try:
                    await asyncio.wait_for(
                        asyncio.gather(stdout_task, stderr_task, return_exceptions=True),
                        timeout=2.0,
                    )
                except TimeoutError:
                    stdout_task.cancel()
                    stderr_task.cancel()
                    await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)

                log_fh.write(f"[worker] process exited with code={returncode}\n")
                log_fh.flush()
            except asyncio.CancelledError:
                log_fh.write("[worker] task cancelled, terminating subprocess group\n")
                log_fh.flush()
                if proc.returncode is None:
                    try:
                        await self._terminate_subprocess(proc)
                    except (asyncio.CancelledError, OSError):
                        _signal_process_group(proc, signal.SIGKILL)
                raise
            finally:
                for task in (stdout_task, stderr_task, wait_task):
                    if not task.done():
                        task.cancel()

        latest = self.store.load_manifest(run_id)
        if cancelled or self.store.is_cancelled(run_id):
            if latest.status != RunStatus.CANCELLED:
                latest.status = RunStatus.CANCELLED
                latest.sub_stage = None
                latest.verification_reason = None
                self.store.save_manifest(latest)
            return latest

        tail = _read_log_tail(log_path)
        if timed_out:
            return _record_error(
                f"AI 处理超时（超过 {int(timeout_seconds)} 秒）。"
                + (f"\n{tail}" if tail else "")
            )

        if returncode != 0:
            return _record_error(
                f"AI 工作进程异常退出（code={returncode}）。"
                + (f"\n{tail}" if tail else "")
            )

        if regenerate_target is not None and latest.status == RunStatus.FAILED:
            kind, item_id = regenerate_target
            items = latest.cleaned_items if kind == "cleaned" else latest.temu_items
            existing_err = next(
                (item.error for item in items if item.item_id == item_id and item.error),
                None,
            )
            return _record_error(
                existing_err or latest.error_message or "单张重生成失败"
            )

        if latest.status in _TERMINAL_STATUSES:
            return latest

        return _record_error(
            f"AI 工作进程已退出（code=0），但未写入终态结果（当前状态：{latest.status.value}）。"
            + (f"\n{tail}" if tail else "")
        )
