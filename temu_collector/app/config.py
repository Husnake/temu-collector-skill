"""Application configuration, Temu presets, default templates, and settings persistence."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError, field_validator


class TemuPreset(str, Enum):
    """Supported Temu image output ratio and size presets."""

    SQUARE_1_1 = "square_1_1"
    PORTRAIT_3_4 = "portrait_3_4"


class PresetSpec(BaseModel):
    """Target output specifications for a Temu preset."""

    label: str
    aspect_ratio: str
    width: int
    height: int
    min_width: int
    min_height: int
    max_bytes: int = 2 * 1024 * 1024


TEMU_PRESET_SPECS: dict[TemuPreset, PresetSpec] = {
    TemuPreset.SQUARE_1_1: PresetSpec(
        label="1:1 通用百货",
        aspect_ratio="1:1",
        width=1200,
        height=1200,
        min_width=800,
        min_height=800,
        max_bytes=2 * 1024 * 1024,
    ),
    TemuPreset.PORTRAIT_3_4: PresetSpec(
        label="3:4 服饰/鞋帽",
        aspect_ratio="3:4",
        width=1340,
        height=1785,
        min_width=1340,
        min_height=1785,
        max_bytes=2 * 1024 * 1024,
    ),
}


_TEMPLATE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class TemuTemplate(BaseModel):
    """Prompt template definition for a Temu-style generated image."""

    template_id: str
    name: str
    prompt: str

    @field_validator("template_id")
    @classmethod
    def _validate_template_id(cls, value: str) -> str:
        if not _TEMPLATE_ID_RE.fullmatch(value):
            raise ValueError(
                f"template_id 仅允许字母、数字、下划线或连字符（1-64 位）：{value!r}"
            )
        return value


DEFAULT_TEMU_TEMPLATES: list[TemuTemplate] = [
    TemuTemplate(
        template_id="01_main_hero",
        name="高点击干净主图",
        prompt=(
            "高点击干净电商主图：明亮纯色或柔和浅色棚拍背景，产品居中饱满（约占画面 75%–85%），"
            "轮廓清晰、光线干净通透，无任何中文或促销文字。"
        ),
    ),
    TemuTemplate(
        template_id="02_lifestyle_scene",
        name="海外真实生活使用场景图",
        prompt=(
            "海外真实生活使用场景图：契合该品类的自然海外日常使用/穿着/摆放场景，"
            "自然日光与真实比例质感，画面清爽真实，无任何中文或水印。"
        ),
    ),
    TemuTemplate(
        template_id="03_multi_angle_3d",
        name="多角度/立体结构展示图",
        prompt=(
            "多角度立体结构展示图：呈现产品立体轮廓、侧面或背面结构及核心使用形态，"
            "干净电商棚拍质感，细节清晰，无任何中文文字。"
        ),
    ),
    TemuTemplate(
        template_id="04_material_macro",
        name="材质与工艺细节微距图",
        prompt=(
            "材质与工艺细节微距图：近景微距突出面料/材质肌理、做工、五金或核心工艺卖点，"
            "柔和侧光凸显质感，无任何中文标注文字。"
        ),
    ),
    TemuTemplate(
        template_id="05_selling_point_styled",
        name="核心卖点与搭配氛围展示图",
        prompt=(
            "核心卖点与搭配氛围展示图：精致高转化欧美电商氛围构图（清爽平拍或和谐配饰搭配），"
            "强化产品价值感与视觉吸引力，无任何中文文字。"
        ),
    ),
]


DEFAULT_VERIFIED_ENGINE_PATH = Path(__file__).resolve().parent.parent / "verified_engine.json"


def _resolve_default_agy_bin() -> str:
    found = shutil.which("agy")
    if found:
        return found
    home_candidate = Path.home() / ".local" / "bin" / "agy"
    if home_candidate.is_file():
        return str(home_candidate)
    return "agy"


DEFAULT_AGY_BIN = _resolve_default_agy_bin()
DEFAULT_AGY_FLAGS = ["--mode", "auto", "--output-format", "stream-json"]


def load_verified_engine_hint(path: Path | None = None) -> dict[str, Any]:
    """Read verified_engine.json if present and valid; otherwise return safe defaults."""
    target = path or DEFAULT_VERIFIED_ENGINE_PATH
    default_bin = _resolve_default_agy_bin()
    defaults: dict[str, Any] = {
        "engine": "agy_cli",
        "agy_bin": default_bin,
        "agy_flags": list(DEFAULT_AGY_FLAGS),
    }
    if not target.is_file():
        return defaults
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return defaults
        raw_bin = str(data.get("agy_bin") or "").strip()
        if raw_bin and ("/" in raw_bin or "\\" in raw_bin):
            resolved_bin = raw_bin if Path(raw_bin).expanduser().is_file() else default_bin
        else:
            resolved_bin = raw_bin or default_bin
        return {
            "engine": str(data.get("engine") or defaults["engine"]),
            "agy_bin": resolved_bin,
            "agy_flags": (
                [str(f) for f in data["agy_flags"]]
                if isinstance(data.get("agy_flags"), list) and data["agy_flags"]
                else list(defaults["agy_flags"])
            ),
        }
    except (OSError, ValueError, TypeError):
        return defaults


def _default_engine_value(key: str) -> Any:
    return load_verified_engine_hint()[key]


class AppSettings(BaseModel):
    """Persisted application settings for collection and AI generation."""

    ai_engine: str = Field(default_factory=lambda: _default_engine_value("engine"))
    agy_path: str = Field(default_factory=lambda: _default_engine_value("agy_bin"))
    agy_flags: list[str] = Field(default_factory=lambda: _default_engine_value("agy_flags"))
    agy_model: str = ""
    max_shops: int = Field(default=12, ge=1, le=50)
    detail_shops: int = Field(default=3, ge=0, le=12)
    max_per_shop: int = Field(default=6, ge=1, le=20)
    max_dedup_candidates: int = Field(default=45, ge=1, le=200)
    max_cleaned_images: int = Field(default=15, ge=1, le=30)
    nano_banana_concurrency: int = Field(default=5, ge=1, le=8)
    default_preset: TemuPreset = TemuPreset.SQUARE_1_1
    onebound_api_key: str = ""
    gemini_api_key: str = ""
    gemini_base_url: str = ""


def atomic_write_text(target: Path, content: str, prefix: str = ".tmp_") -> None:
    """Atomically write UTF-8 text to target via a same-directory temp file and os.replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=prefix,
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


class SettingsStore:
    """Atomic JSON file store for AppSettings."""

    def __init__(self, settings_path: Path) -> None:
        self.settings_path = Path(settings_path)

    def load(self) -> AppSettings:
        """Load settings from disk, or return defaults if missing or invalid."""
        if not self.settings_path.is_file():
            return AppSettings()
        try:
            raw = self.settings_path.read_text(encoding="utf-8")
            return AppSettings.model_validate_json(raw)
        except (OSError, ValueError, ValidationError):
            return AppSettings()

    def save(self, settings: AppSettings) -> None:
        """Atomically persist settings to disk."""
        atomic_write_text(self.settings_path, settings.model_dump_json(indent=2), prefix=".settings_")
