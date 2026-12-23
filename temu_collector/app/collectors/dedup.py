"""Taobao CDN URL normalization, image pre-filtering, and perceptual deduplication."""

from __future__ import annotations

import hashlib
import logging
import re
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import imagehash
from PIL import Image, ImageOps, UnidentifiedImageError

from app.collectors.base import RawImageRecord
from app.models import CandidateItem

logger = logging.getLogger(__name__)

# Matches Taobao/Alibaba CDN resize, quality, summary, and webp suffixes appended after an image extension.
_TAOBAO_CDN_SUFFIX_RE = re.compile(
    r"(\.(?:jpe?g|png|webp|gif|bmp))(_(?:\d+x\d+[^/?#]*|sum\.[^/?#]*|q\d+[^/?#]*|b\.[^/?#]*|s\.[^/?#]*|\.webp))+$",
    re.IGNORECASE,
)


@dataclass(slots=True)
class _ValidatedImage:
    record: RawImageRecord
    width: int
    height: int
    sha256: str
    phash: imagehash.ImageHash

    @property
    def pixel_area(self) -> int:
        return self.width * self.height


@dataclass(slots=True)
class _ImageCluster:
    winner: _ValidatedImage
    merged_shops: list[str] = field(default_factory=list)


def normalize_taobao_image_url(url: str) -> str:
    """Normalize protocol and strip Taobao CDN resize/webp suffixes to obtain full-size URL."""
    cleaned = url.strip()
    if not cleaned:
        return ""
    if cleaned.startswith("//"):
        cleaned = f"https:{cleaned}"

    parts = urlsplit(cleaned)
    normalized_path = _TAOBAO_CDN_SUFFIX_RE.sub(r"\1", parts.path)
    return urlunsplit((parts.scheme, parts.netloc, normalized_path, parts.query, parts.fragment))


def _to_rgb(img: Image.Image) -> Image.Image:
    """Convert any Pillow image mode (CMYK, RGBA, P, L, etc.) safely to RGB."""
    if img.mode == "RGB":
        return img
    if img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return img.convert("RGB")


def _inspect_record(
    record: RawImageRecord,
    min_side: int,
    max_aspect_ratio: float,
) -> _ValidatedImage | None:
    """Open, validate dimensions/aspect ratio, and compute SHA-256 and pHash for a raw image."""
    path = record.local_path
    if not path.is_file():
        return None

    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        logger.debug("Skipping unreadable image %s: %s", path, exc)
        return None

    if not raw_bytes:
        return None

    try:
        with Image.open(path) as opened:
            opened.load()
            img = ImageOps.exif_transpose(opened)
            width, height = img.size
            if width <= 0 or height <= 0:
                return None
            if min(width, height) < min_side:
                return None
            aspect_ratio = max(width / height, height / width)
            if aspect_ratio > max_aspect_ratio:
                return None
            rgb_img = _to_rgb(img)
            phash = imagehash.phash(rgb_img)
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
        logger.debug("Skipping invalid/corrupt image %s: %s", path, exc)
        return None

    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    return _ValidatedImage(
        record=record,
        width=width,
        height=height,
        sha256=sha256,
        phash=phash,
    )


def _cluster_images(
    validated: list[_ValidatedImage],
    phash_threshold: int,
) -> list[_ImageCluster]:
    """Cluster exact (SHA-256) and perceptual (pHash) duplicates, keeping highest pixel area."""
    clusters: list[_ImageCluster] = []

    for item in validated:
        matched_cluster: _ImageCluster | None = None
        for cluster in clusters:
            if item.sha256 == cluster.winner.sha256 or (item.phash - cluster.winner.phash) <= phash_threshold:
                matched_cluster = cluster
                break

        if matched_cluster is None:
            clusters.append(_ImageCluster(winner=item, merged_shops=[item.record.shop_name]))
            continue

        if item.record.shop_name not in matched_cluster.merged_shops:
            matched_cluster.merged_shops.append(item.record.shop_name)

        if item.pixel_area > matched_cluster.winner.pixel_area:
            matched_cluster.winner = item

    return clusters


def _select_round_robin(
    clusters: list[_ImageCluster],
    max_per_shop: int,
    max_total: int,
) -> list[_ImageCluster]:
    """Select clusters round-robin across shops while enforcing per-shop and total caps."""
    if max_per_shop <= 0 or max_total <= 0 or not clusters:
        return []

    by_shop: dict[str, deque[_ImageCluster]] = defaultdict(deque)
    shop_order: list[str] = []
    for cluster in clusters:
        shop_id = cluster.winner.record.shop_id
        if shop_id not in by_shop:
            shop_order.append(shop_id)
        by_shop[shop_id].append(cluster)

    selected: list[_ImageCluster] = []
    per_shop_count: dict[str, int] = defaultdict(int)
    active_shops = deque(shop_order)

    while active_shops and len(selected) < max_total:
        shop_id = active_shops.popleft()
        queue = by_shop[shop_id]
        if not queue or per_shop_count[shop_id] >= max_per_shop:
            continue

        selected.append(queue.popleft())
        per_shop_count[shop_id] += 1

        if queue and per_shop_count[shop_id] < max_per_shop:
            active_shops.append(shop_id)

    return selected


def filter_and_dedup_candidates(
    records: list[RawImageRecord],
    candidates_dir: Path,
    max_per_shop: int = 6,
    max_total: int = 45,
    min_side: int = 400,
    max_aspect_ratio: float = 2.8,
    phash_threshold: int = 8,
) -> list[CandidateItem]:
    """Validate, perceptually deduplicate, cap, and persist clean candidate images."""
    candidates_dir.mkdir(parents=True, exist_ok=True)
    if not records:
        return []

    validated: list[_ValidatedImage] = []
    for record in records:
        item = _inspect_record(record, min_side=min_side, max_aspect_ratio=max_aspect_ratio)
        if item is not None:
            validated.append(item)

    if not validated:
        return []

    clusters = _cluster_images(validated, phash_threshold=phash_threshold)
    chosen = _select_round_robin(clusters, max_per_shop=max_per_shop, max_total=max_total)

    candidates: list[CandidateItem] = []
    for idx, cluster in enumerate(chosen, start=1):
        winner = cluster.winner
        candidate_id = f"cand_{idx:03d}"
        filename = f"{candidate_id}.jpg"
        dest_path = candidates_dir / filename

        with Image.open(winner.record.local_path) as opened:
            opened.load()
            clean_rgb = _to_rgb(ImageOps.exif_transpose(opened))
            clean_rgb.save(dest_path, format="JPEG", quality=95)

        candidates.append(
            CandidateItem(
                candidate_id=candidate_id,
                filename=filename,
                shop_id=winner.record.shop_id,
                shop_name=winner.record.shop_name,
                item_url=winner.record.item_url,
                source_kind=winner.record.source_kind,
                width=winner.width,
                height=winner.height,
                merged_shops=list(cluster.merged_shops),
            )
        )

    return candidates
