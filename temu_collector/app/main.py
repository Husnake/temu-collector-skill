"""FastAPI backend application exposing Temu image collector REST APIs."""

from __future__ import annotations

import asyncio
import io
import json
import re
import subprocess
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel, ValidationError

from app.collectors import (
    BaseTaobaoCollector,
    ManualLinksCollector,
    TaobaoChromeCollector,
    validate_taobao_urls,
)
from app.config import (
    DEFAULT_TEMU_TEMPLATES,
    TEMU_PRESET_SPECS,
    AppSettings,
    SettingsStore,
    TemuPreset,
    TemuTemplate,
)
from app.exporter import build_run_zip
from app.pipeline import PipelineOrchestrator, RunActiveError
from app.processors import (
    AgyCliProcessor,
    BaseImageProcessor,
    ConversationApiProcessor,
    EngineHealth,
    GeminiApiStubProcessor,
)
from app.processors.agy_worker import _read_log_tail
from app.state import RunStore

_CHROME_APP_PATH = Path("/Applications/Google Chrome.app")
_MANUAL_URL_SPLIT_RE = re.compile(r"[\r\n,，]+")
_MAX_MANUAL_URLS = 12


class RegenerateRequest(BaseModel):
    """Request payload for regenerating a single cleaned or Temu output image."""

    kind: Literal["cleaned", "temu"]
    item_id: str


def _parse_templates_json(raw: str | None) -> list[TemuTemplate] | None:
    if raw is None or not raw.strip():
        return None
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"templates_json 不是合法 JSON：{exc}") from exc
    if not isinstance(parsed, list):
        raise HTTPException(status_code=400, detail="templates_json 必须是模板数组")
    if not parsed:
        raise HTTPException(status_code=400, detail="templates_json 不能为空数组")
    try:
        templates = [TemuTemplate.model_validate(item) for item in parsed]
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=f"templates_json 字段校验失败：{exc}") from exc
    seen_ids: set[str] = set()
    duplicates: list[str] = []
    for tpl in templates:
        if tpl.template_id in seen_ids:
            duplicates.append(tpl.template_id)
        seen_ids.add(tpl.template_id)
    if duplicates:
        dup_text = ", ".join(dict.fromkeys(duplicates))
        raise HTTPException(
            status_code=400,
            detail=f"templates_json 包含重复的 template_id：{dup_text}",
        )
    return templates


def _parse_manual_urls(raw: str | None) -> list[str] | None:
    if raw is None or not raw.strip():
        return None
    text = raw.strip()
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"manual_urls JSON 解析失败：{exc}") from exc
        if not isinstance(parsed, list) or not all(isinstance(u, str) for u in parsed):
            raise HTTPException(status_code=400, detail="manual_urls JSON 必须是字符串数组")
        tokens = [u.strip() for u in parsed if u.strip()]
    else:
        tokens = [part.strip() for part in _MANUAL_URL_SPLIT_RE.split(text) if part.strip()]

    if not tokens:
        return None
    try:
        return validate_taobao_urls(tokens, max_urls=_MAX_MANUAL_URLS)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _validate_source_image(source_bytes: bytes, content_type: str | None) -> None:
    if not source_bytes:
        raise HTTPException(status_code=400, detail="上传的原图文件为空")
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    if mime and mime != "application/octet-stream" and not mime.startswith("image/"):
        raise HTTPException(status_code=400, detail=f"不支持的文件类型：{mime}，请上传图片文件")
    try:
        with Image.open(io.BytesIO(source_bytes)) as img:
            img.verify()
    except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise HTTPException(status_code=400, detail="上传文件不是有效的图片或已损坏") from exc


def _resolve_run_dir(store: RunStore, run_id: str) -> Path:
    try:
        run_dir = store.run_dir(run_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    runs_root = store.runs_dir.resolve()
    resolved = run_dir.resolve()
    if resolved == runs_root or not resolved.is_relative_to(runs_root):
        raise HTTPException(status_code=403, detail="非法任务路径")
    return resolved


def _resolve_contained_file(resolved_run_dir: Path, subpath: str) -> Path:
    if not subpath or "\x00" in subpath or subpath.startswith(("/", "\\")) or "\\" in subpath:
        raise HTTPException(status_code=403, detail="非法文件路径")
    if ".." in Path(subpath).parts:
        raise HTTPException(status_code=403, detail="禁止路径穿越访问")
    target = (resolved_run_dir / subpath).resolve()
    if not target.is_relative_to(resolved_run_dir):
        raise HTTPException(status_code=403, detail="禁止访问任务目录以外的文件")
    if not target.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    return target


def _default_open_folder(path: Path) -> None:
    subprocess.run(["open", str(path)], check=True, timeout=5.0)


def create_app(
    base_dir: Path | None = None,
    collector_factory: Callable[[RunStore, bool], BaseTaobaoCollector] | None = None,
    processor_factory: Callable[[RunStore, AppSettings], BaseImageProcessor] | None = None,
    folder_opener: Callable[[Path], Any] | None = None,
) -> FastAPI:
    """Create and configure the FastAPI backend application."""
    resolved_base_dir = (
        Path(base_dir).resolve()
        if base_dir is not None
        else Path(__file__).resolve().parent.parent
    )
    parent_pipeline_skill = (
        resolved_base_dir.parent / ".agents" / "skills" / "temu-image-pipeline" / "SKILL.md"
    )
    workspace_dir = (
        resolved_base_dir.parent if parent_pipeline_skill.is_file() else resolved_base_dir
    )
    runs_dir = resolved_base_dir / "runs"
    settings_path = resolved_base_dir / "settings.json"
    profile_dir = resolved_base_dir / ".chrome_profile"
    static_dir = resolved_base_dir / "static"

    store = RunStore(runs_dir)
    settings_store = SettingsStore(settings_path)

    def _default_collector_factory(run_store: RunStore, is_manual: bool) -> BaseTaobaoCollector:
        if is_manual:
            return ManualLinksCollector(store=run_store, profile_dir=profile_dir)
        return TaobaoChromeCollector(store=run_store, profile_dir=profile_dir)

    def _default_processor_factory(run_store: RunStore, cfg: AppSettings) -> BaseImageProcessor:
        if cfg.ai_engine == "agy_cli":
            return AgyCliProcessor(
                store=run_store,
                workspace_dir=workspace_dir,
                agy_bin=cfg.agy_path,
                agy_flags=cfg.agy_flags,
                model=cfg.agy_model,
            )
        if cfg.ai_engine == "conversation_api":
            return ConversationApiProcessor(
                store=run_store,
                workspace_dir=workspace_dir,
                model=cfg.agy_model or "flash",
            )
        if cfg.ai_engine == "gemini_api_stub":
            return GeminiApiStubProcessor(
                api_key=cfg.gemini_api_key,
                base_url=cfg.gemini_base_url,
            )
        raise ValueError(f"不支持的 AI 引擎：{cfg.ai_engine!r}")

    resolved_collector_factory = collector_factory or _default_collector_factory
    resolved_processor_factory = processor_factory or _default_processor_factory
    resolved_opener = folder_opener or _default_open_folder

    orchestrator = PipelineOrchestrator(
        store=store,
        settings_store=settings_store,
        collector_factory=resolved_collector_factory,
        processor_factory=resolved_processor_factory,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        store.recover_stale_runs()
        try:
            yield
        finally:
            await orchestrator.shutdown()

    fastapi_app = FastAPI(title="Temu Image Collector", lifespan=lifespan)
    fastapi_app.state.store = store
    fastapi_app.state.settings_store = settings_store
    fastapi_app.state.orchestrator = orchestrator

    if static_dir.is_dir():
        fastapi_app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    @fastapi_app.get("/")
    async def serve_index():
        index_path = static_dir / "index.html"
        if index_path.is_file():
            return FileResponse(index_path)
        return JSONResponse(
            {"detail": "Frontend static/index.html not found"},
            status_code=404,
        )

    @fastapi_app.get("/api/health")
    async def get_health() -> dict[str, Any]:
        settings = settings_store.load()
        try:
            processor = resolved_processor_factory(store, settings)
            health = await processor.health_check()
        except Exception as exc:
            health = EngineHealth(
                ready=False,
                engine=settings.ai_engine,
                detail=str(exc) or type(exc).__name__,
                authenticated=False,
            )
        return {
            "chrome_available": _CHROME_APP_PATH.exists(),
            "ai_engine": health.engine,
            "ai_ready": health.ready,
            "ai_authenticated": health.authenticated,
            "ai_detail": health.detail,
            "agy_path": health.agy_path,
            "default_preset": settings.default_preset.value,
            "presets": {
                preset.value: spec.model_dump() for preset, spec in TEMU_PRESET_SPECS.items()
            },
            "default_templates": [tpl.model_dump() for tpl in DEFAULT_TEMU_TEMPLATES],
        }

    @fastapi_app.get("/api/settings")
    async def get_settings() -> dict[str, Any]:
        return settings_store.load().model_dump()

    @fastapi_app.put("/api/settings")
    async def update_settings(payload: AppSettings) -> dict[str, Any]:
        settings_store.save(payload)
        return payload.model_dump()

    @fastapi_app.post("/api/runs")
    async def create_run(
        source: UploadFile = File(...),
        product_hint: str = Form(""),
        temu_preset: str = Form(""),
        generate_temu_on_no_match: bool = Form(True),
        templates_json: str | None = Form(None),
        manual_urls: str | None = Form(None),
    ) -> dict[str, Any]:
        source_bytes = await source.read()
        _validate_source_image(source_bytes, source.content_type)

        settings = settings_store.load()
        if temu_preset.strip():
            try:
                resolved_preset = TemuPreset(temu_preset.strip())
            except ValueError as exc:
                raise HTTPException(
                    status_code=400,
                    detail=f"不支持的 Temu 预设规格：{temu_preset!r}",
                ) from exc
        else:
            resolved_preset = settings.default_preset

        templates = _parse_templates_json(templates_json)
        validated_urls = _parse_manual_urls(manual_urls)

        manifest = store.create_run(
            source_bytes=source_bytes,
            source_filename=source.filename or "source.jpg",
            product_hint=product_hint.strip(),
            temu_preset=resolved_preset,
            generate_temu_on_no_match=generate_temu_on_no_match,
            templates=templates,
            manual_urls=validated_urls,
            max_cleaned_images=settings.max_cleaned_images,
            nano_banana_concurrency=settings.nano_banana_concurrency,
        )
        orchestrator.start_run(manifest.run_id)
        return manifest.model_dump()

    @fastapi_app.get("/api/runs")
    async def list_runs() -> list[dict[str, Any]]:
        return [manifest.model_dump() for manifest in store.list_runs()]

    @fastapi_app.get("/api/runs/{run_id}")
    async def get_run(run_id: str) -> dict[str, Any]:
        resolved_run_dir = _resolve_run_dir(store, run_id)
        try:
            manifest = store.load_manifest(run_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=f"未找到任务：{run_id}") from exc
        log_tail = _read_log_tail(resolved_run_dir / "logs" / "worker.log")
        data = manifest.model_dump()
        data["log_tail"] = log_tail
        return data

    @fastapi_app.post("/api/runs/{run_id}/resume")
    async def resume_run(run_id: str) -> dict[str, Any]:
        _resolve_run_dir(store, run_id)
        try:
            store.load_manifest(run_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=f"未找到任务：{run_id}") from exc
        if not store.resume_run(run_id):
            raise HTTPException(
                status_code=409,
                detail="当前任务未处于等待人工验证状态或已取消",
            )
        return store.load_manifest(run_id).model_dump()

    @fastapi_app.post("/api/runs/{run_id}/cancel")
    async def cancel_run(run_id: str) -> dict[str, Any]:
        _resolve_run_dir(store, run_id)
        if not orchestrator.cancel_run(run_id):
            raise HTTPException(status_code=404, detail=f"未找到任务：{run_id}")
        return store.load_manifest(run_id).model_dump()

    @fastapi_app.post("/api/runs/{run_id}/regenerate")
    async def regenerate_item(run_id: str, payload: RegenerateRequest) -> dict[str, Any]:
        _resolve_run_dir(store, run_id)
        try:
            orchestrator.regenerate_item(run_id, payload.kind, payload.item_id)
        except RunActiveError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=f"未找到任务：{run_id}") from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        data = store.load_manifest(run_id).model_dump()
        data["queued_regenerate"] = {"kind": payload.kind, "item_id": payload.item_id}
        return data

    @fastapi_app.get("/api/runs/{run_id}/files/{subpath:path}")
    async def get_run_file(run_id: str, subpath: str) -> FileResponse:
        resolved_run_dir = _resolve_run_dir(store, run_id)
        if not resolved_run_dir.is_dir():
            raise HTTPException(status_code=404, detail=f"未找到任务：{run_id}")
        target = _resolve_contained_file(resolved_run_dir, subpath)
        return FileResponse(target)

    @fastapi_app.get("/api/runs/{run_id}/zip")
    async def download_run_zip(run_id: str) -> FileResponse:
        resolved_run_dir = _resolve_run_dir(store, run_id)
        try:
            manifest = store.load_manifest(run_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=f"未找到任务：{run_id}") from exc
        zip_path = await asyncio.to_thread(build_run_zip, resolved_run_dir, manifest)
        return FileResponse(
            zip_path,
            media_type="application/zip",
            filename=f"{run_id}_temu_outputs.zip",
        )

    @fastapi_app.post("/api/runs/{run_id}/open-folder")
    async def open_run_folder(run_id: str) -> dict[str, Any]:
        resolved_run_dir = _resolve_run_dir(store, run_id)
        if not resolved_run_dir.is_dir():
            raise HTTPException(status_code=404, detail=f"未找到任务：{run_id}")
        try:
            await asyncio.to_thread(resolved_opener, resolved_run_dir)
        except (OSError, subprocess.SubprocessError) as exc:
            raise HTTPException(status_code=500, detail=f"打开文件夹失败：{exc}") from exc
        return {"ok": True, "path": str(resolved_run_dir)}

    return fastapi_app


app = create_app()
