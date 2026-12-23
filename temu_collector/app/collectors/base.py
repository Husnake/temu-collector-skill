"""Abstract base collector interface and raw image record definition."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from app.models import CandidateItem


@dataclass(slots=True)
class RawImageRecord:
    """Single downloaded raw image prior to filtering and deduplication."""

    shop_id: str
    shop_name: str
    item_url: str
    image_url: str
    local_path: Path
    source_kind: Literal["main", "detail", "sku"]


class BaseTaobaoCollector(ABC):
    """Pluggable interface for Taobao product image collection strategies."""

    @abstractmethod
    async def collect_for_run(
        self,
        run_id: str,
        max_shops: int = 12,
        max_per_shop: int = 6,
        max_total: int = 45,
        detail_shops: int = 3,
    ) -> list[CandidateItem]:
        """Collect, filter, and deduplicate candidate images for a run."""
