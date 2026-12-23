"""ZIP packager and Markdown report generator for Temu collector runs."""

from __future__ import annotations

import os
import tempfile
import zipfile
from collections import Counter
from pathlib import Path

from app.config import TEMU_PRESET_SPECS
from app.models import NO_MATCH_MESSAGE, RunManifest

_CLEANED_ZIP_DIR = "01_去字参考图"
_TEMU_ZIP_DIR = "02_Temu风格图"
_REPORT_FILENAME = "采集报告.md"


def _safe_filename(name: str | None) -> str | None:
    """Return a validated single-segment filename, or None if missing or unsafe."""
    if not name:
        return None
    candidate = Path(name).name
    if (
        not candidate
        or candidate in {".", ".."}
        or candidate != name
        or "/" in candidate
        or "\\" in candidate
    ):
        return None
    return candidate


def _collect_existing_files(
    source_dir: Path,
    items: list[tuple[str | None, str]],
) -> list[tuple[Path, str]]:
    """Resolve existing files for items with status == 'done' using safe filenames."""
    resolved: list[tuple[Path, str]] = []
    seen: set[str] = set()
    for filename, status in items:
        if status != "done":
            continue
        safe_name = _safe_filename(filename)
        if not safe_name or safe_name in seen:
            continue
        file_path = source_dir / safe_name
        if file_path.is_file():
            resolved.append((file_path, safe_name))
            seen.add(safe_name)
    return resolved


def _md_cell(value: str | None) -> str:
    """Escape pipes and collapse newlines so Markdown table cells stay intact."""
    if not value:
        return "-"
    return (
        value.replace("\r\n", " ")
        .replace("\n", " ")
        .replace("\r", " ")
        .replace("|", r"\|")
    )


def _render_report(
    manifest: RunManifest,
    packaged_cleaned: list[tuple[Path, str]],
    packaged_temu: list[tuple[Path, str]],
) -> str:
    """Build the UTF-8 Markdown collection and processing report."""
    spec = TEMU_PRESET_SPECS[manifest.temu_preset]
    lines: list[str] = [
        "# 采集报告",
        "",
        "## 运行概览",
        f"- Run ID: `{manifest.run_id}`",
        f"- 状态: `{manifest.status.value}`",
        f"- 创建时间: `{manifest.created_at}`",
        f"- 更新时间: `{manifest.updated_at}`",
        f"- 原图文件: `{manifest.source_filename}`",
        f"- 产品补充提示: {manifest.product_hint or '无'}",
        f"- 采集模式: {'手动商品链接' if manifest.is_manual_links else '淘宝以图搜图'}",
        (
            f"- 目标 Temu 规格: `{manifest.temu_preset.value}` ({spec.label}, "
            f"{spec.aspect_ratio}, {spec.width}×{spec.height}, < {spec.max_bytes // (1024 * 1024)}MB JPEG)"
        ),
        "",
        "## 同款匹配结果",
    ]

    if manifest.match_found is False:
        lines.append(f"- 匹配判定: 未找到同款（{NO_MATCH_MESSAGE}）")
        if manifest.match_message and manifest.match_message != NO_MATCH_MESSAGE:
            lines.append(f"- 补充说明: {manifest.match_message}")
    elif manifest.match_found is True:
        lines.append(
            f"- 匹配判定: 已找到同款（去重候选 {len(manifest.candidates)} 张，已打包参考图 {len(packaged_cleaned)} 张）"
        )
        if manifest.match_message:
            lines.append(f"- 补充说明: {manifest.match_message}")
    else:
        lines.append("- 匹配判定: 待判定 / 未记录")

    if manifest.error_message:
        lines.append(f"- 运行错误信息: {manifest.error_message}")

    # Shop & diversity summary
    shops = sorted({item.shop_name for item in manifest.cleaned_items if item.shop_name})
    if not shops and manifest.candidates:
        shops = sorted({cand.shop_name for cand in manifest.candidates if cand.shop_name})
    angle_counts = Counter(
        item.angle for item in manifest.cleaned_items if item.status == "done" and item.angle
    )
    presentation_counts = Counter(
        item.presentation
        for item in manifest.cleaned_items
        if item.status == "done" and item.presentation
    )

    lines.extend([
        "",
        f"## 店铺与多样性分布（{_CLEANED_ZIP_DIR}）",
        f"- 覆盖店铺 ({len(shops)}): {', '.join(shops) if shops else '无'}",
        (
            "- 角度标签: "
            + (
                ", ".join(f"{tag}×{cnt}" for tag, cnt in angle_counts.items())
                if angle_counts
                else "无"
            )
        ),
        (
            "- 呈现形式标签: "
            + (
                ", ".join(f"{tag}×{cnt}" for tag, cnt in presentation_counts.items())
                if presentation_counts
                else "无"
            )
        ),
    ])

    done_cleaned = [item for item in manifest.cleaned_items if item.status == "done"]
    if done_cleaned:
        lines.append("")
        lines.append("| 序号 | 输出文件 | 店铺 | 角度 | 形式 | 分辨率 | 体积(Bytes) | 比例警告 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
        for idx, item in enumerate(done_cleaned, start=1):
            dims = f"{item.width}×{item.height}" if item.width and item.height else "-"
            size = str(item.size_bytes) if item.size_bytes is not None else "-"
            warn = "是 (比例漂移)" if item.aspect_warning else "否"
            lines.append(
                f"| {idx} | {_md_cell(item.output_filename)} | {_md_cell(item.shop_name)} | "
                f"{_md_cell(item.angle)} | {_md_cell(item.presentation)} | {dims} | {size} | {warn} |"
            )

    # Template specs & Temu outputs
    lines.extend([
        "",
        f"## Temu 模板与成图规格（{_TEMU_ZIP_DIR}）",
        f"- 目标输出规格: {spec.label} · {spec.width}×{spec.height} · JPEG < {spec.max_bytes} Bytes",
        f"- 已打包成图数量: {len(packaged_temu)}",
    ])
    if manifest.templates:
        lines.append(
            "- 模板列表: "
            + ", ".join(f"{tpl.template_id}({tpl.name})" for tpl in manifest.templates)
        )

    done_temu = [item for item in manifest.temu_items if item.status == "done"]
    if done_temu:
        lines.append("")
        lines.append("| 序号 | 模板 ID | 模板名称 | 输出文件 | 分辨率 | 体积(Bytes) |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for idx, item in enumerate(done_temu, start=1):
            dims = f"{item.width}×{item.height}" if item.width and item.height else "-"
            size = str(item.size_bytes) if item.size_bytes is not None else "-"
            lines.append(
                f"| {idx} | {_md_cell(item.template_id)} | {_md_cell(item.template_name)} | "
                f"{_md_cell(item.output_filename)} | {dims} | {size} |"
            )

    # Failed single-image items
    failed_cleaned = [item for item in manifest.cleaned_items if item.status != "done"]
    failed_temu = [item for item in manifest.temu_items if item.status != "done"]
    lines.extend(["", "## 失败项记录"])
    if not failed_cleaned and not failed_temu:
        lines.append("- 无失败项")
    else:
        for item in failed_cleaned:
            lines.append(
                f"- [去字参考图] `{item.item_id}` ({item.source_filename}, 店铺: {item.shop_name}, "
                f"状态: `{item.status}`): {item.error or '未知错误'}"
            )
        for item in failed_temu:
            lines.append(
                f"- [Temu风格图] `{item.item_id}` ({item.template_id} / {item.template_name}, "
                f"状态: `{item.status}`): {item.error or '未知错误'}"
            )

    lines.append("")
    return "\n".join(lines)


def build_run_zip(run_dir: Path, manifest: RunManifest) -> Path:
    """Package cleaned references, Temu outputs, and report Markdown into a run ZIP."""
    rdir = Path(run_dir)
    rdir.mkdir(parents=True, exist_ok=True)
    safe_run_id = _safe_filename(manifest.run_id) or "run_export"
    zip_path = rdir / f"{safe_run_id}.zip"

    cleaned_files = _collect_existing_files(
        rdir / "01_cleaned",
        [(item.output_filename, item.status) for item in manifest.cleaned_items],
    )
    temu_files = _collect_existing_files(
        rdir / "02_temu_style",
        [(item.output_filename, item.status) for item in manifest.temu_items],
    )
    report_md = _render_report(manifest, cleaned_files, temu_files)

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=rdir,
            prefix=".export_",
            suffix=".zip.tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)

        with zipfile.ZipFile(tmp_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            if cleaned_files:
                for src_file, safe_name in cleaned_files:
                    zf.write(src_file, arcname=f"{_CLEANED_ZIP_DIR}/{safe_name}")
            else:
                zf.mkdir(_CLEANED_ZIP_DIR)

            if temu_files:
                for src_file, safe_name in temu_files:
                    zf.write(src_file, arcname=f"{_TEMU_ZIP_DIR}/{safe_name}")
            else:
                zf.mkdir(_TEMU_ZIP_DIR)

            zf.writestr(_REPORT_FILENAME, report_md.encode("utf-8"))

        os.replace(tmp_path, zip_path)
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise

    return zip_path
