"""Deterministic Pillow post-processing and CLI for Temu collector outputs."""

from __future__ import annotations

import argparse
import io
import json
import os
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

from PIL import Image, ImageOps

from app.config import TEMU_PRESET_SPECS, TemuPreset

_JPEG_QUALITY_STEPS: tuple[int, ...] = (94, 90, 86, 82, 76, 70, 62, 54)
_ALPHA_MODES = {"RGBA", "LA", "PA"}


@dataclass(frozen=True, slots=True)
class ImageSpecResult:
    """Normalized Temu output image metadata."""

    path: Path
    width: int
    height: int
    size_bytes: int
    format: str


@dataclass(frozen=True, slots=True)
class CleanedCheckResult:
    """Validated cleaned reference image metadata and aspect-ratio check."""

    path: Path
    width: int
    height: int
    size_bytes: int
    aspect_drift: float
    aspect_warning: bool


def _to_white_rgb(img: Image.Image) -> Image.Image:
    """Transpose EXIF orientation and convert any image mode to RGB over white."""
    transposed = ImageOps.exif_transpose(img)
    has_palette_alpha = transposed.mode == "P" and transposed.info.get("transparency") is not None
    if transposed.mode in _ALPHA_MODES or has_palette_alpha:
        rgba = transposed.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    if transposed.mode == "RGB":
        return transposed.copy()
    return transposed.convert("RGB")


def _atomic_write_bytes(dst_path: Path, payload: bytes, prefix: str = ".img_") -> None:
    """Atomically write binary payload to dst_path via a same-directory temp file."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=dst_path.parent,
            prefix=prefix,
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(payload)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, dst_path)
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


def normalize_temu_image(
    src_path: Path,
    dst_path: Path,
    preset: TemuPreset,
) -> ImageSpecResult:
    """Normalize an image to exact Temu preset dimensions, RGB JPEG, and <2MB size."""
    src = Path(src_path)
    dst = Path(dst_path)
    spec = TEMU_PRESET_SPECS[preset]

    with Image.open(src) as img:
        rgb_img = _to_white_rgb(img)

    fitted = ImageOps.fit(
        rgb_img,
        (spec.width, spec.height),
        method=Image.Resampling.LANCZOS,
    )

    last_size = 0
    chosen_bytes: bytes | None = None
    for quality in _JPEG_QUALITY_STEPS:
        buf = io.BytesIO()
        fitted.save(buf, format="JPEG", quality=quality, optimize=True)
        candidate = buf.getvalue()
        last_size = len(candidate)
        if last_size < spec.max_bytes:
            chosen_bytes = candidate
            break

    if chosen_bytes is None:
        raise ValueError(
            f"Unable to compress {src} below {spec.max_bytes} bytes "
            f"(smallest size was {last_size} bytes)"
        )

    _atomic_write_bytes(dst, chosen_bytes, prefix=".temu_")
    return ImageSpecResult(
        path=dst,
        width=spec.width,
        height=spec.height,
        size_bytes=len(chosen_bytes),
        format="JPEG",
    )


def validate_cleaned_image(
    original_path: Path,
    cleaned_path: Path,
    dst_path: Path,
    max_drift: float = 0.12,
) -> CleanedCheckResult:
    """Preserve cleaned dimensions, save RGB JPEG/PNG, and measure aspect-ratio drift."""
    orig = Path(original_path)
    cleaned = Path(cleaned_path)
    dst = Path(dst_path)

    with Image.open(orig) as orig_img:
        orig_transposed = ImageOps.exif_transpose(orig_img)
        orig_w, orig_h = orig_transposed.size
    if orig_w <= 0 or orig_h <= 0:
        raise ValueError(f"Invalid original image dimensions: {(orig_w, orig_h)}")
    r_orig = orig_w / orig_h

    with Image.open(cleaned) as clean_img:
        rgb_cleaned = _to_white_rgb(clean_img)

    clean_w, clean_h = rgb_cleaned.size
    if clean_w <= 0 or clean_h <= 0:
        raise ValueError(f"Invalid cleaned image dimensions: {(clean_w, clean_h)}")
    r_clean = clean_w / clean_h

    aspect_drift = abs(r_clean - r_orig) / r_orig
    aspect_warning = aspect_drift > max_drift

    buf = io.BytesIO()
    if dst.suffix.lower() == ".png":
        rgb_cleaned.save(buf, format="PNG", optimize=True)
    else:
        rgb_cleaned.save(buf, format="JPEG", quality=94, optimize=True)

    payload = buf.getvalue()
    _atomic_write_bytes(dst, payload, prefix=".cleaned_")
    return CleanedCheckResult(
        path=dst,
        width=clean_w,
        height=clean_h,
        size_bytes=len(payload),
        aspect_drift=aspect_drift,
        aspect_warning=aspect_warning,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.processors.postprocess",
        description="Deterministic Temu image post-processor and aspect validator.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    norm_parser = subparsers.add_parser(
        "normalize-temu",
        help="Normalize an image to Temu JPEG dimensions and <2MB file size.",
    )
    norm_parser.add_argument("--src", type=Path, required=True, help="Source image path")
    norm_parser.add_argument("--dst", type=Path, required=True, help="Destination JPEG path")
    norm_parser.add_argument(
        "--preset",
        required=True,
        choices=[p.value for p in TemuPreset],
        help="Temu preset identifier",
    )

    val_parser = subparsers.add_parser(
        "validate-cleaned",
        help="Validate cleaned image aspect ratio against original and save RGB output.",
    )
    val_parser.add_argument("--orig", type=Path, required=True, help="Original candidate image path")
    val_parser.add_argument("--src", type=Path, required=True, help="Cleaned image path")
    val_parser.add_argument("--dst", type=Path, required=True, help="Destination output path")
    val_parser.add_argument(
        "--max-drift",
        type=float,
        default=0.12,
        help="Maximum allowed relative aspect-ratio drift before warning (default: 0.12)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint printing JSON metadata for the requested post-processing action."""
    args = _build_parser().parse_args(argv)
    if args.command == "normalize-temu":
        res = normalize_temu_image(args.src, args.dst, TemuPreset(args.preset))
    elif args.command == "validate-cleaned":
        res = validate_cleaned_image(args.orig, args.src, args.dst, max_drift=args.max_drift)
    else:  # pragma: no cover - guarded by argparse
        raise ValueError(f"Unsupported command: {args.command}")

    payload = asdict(res)
    payload["path"] = str(res.path)
    print(json.dumps(payload, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
