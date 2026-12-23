"""Manual Taobao/Tmall product links fallback collector."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.collectors.base import BaseTaobaoCollector, RawImageRecord
from app.collectors.dedup import filter_and_dedup_candidates
from app.collectors.taobao_chrome import (
    VerificationAbortError,
    coerce_raw_record,
    fetch_item_page_with_verification,
    open_persistent_chrome_context,
)
from app.models import CandidateItem, RunStatus
from app.state import RunStore

logger = logging.getLogger(__name__)

_ALLOWED_TAOBAO_DOMAINS: tuple[str, ...] = ("taobao.com", "tmall.com", "m.tb.cn")


def _is_allowed_taobao_host(hostname: str) -> bool:
    """Return True only for exact matches or subdomains of allowed Taobao/Tmall domains."""
    host = hostname.lower()
    return any(host == domain or host.endswith(f".{domain}") for domain in _ALLOWED_TAOBAO_DOMAINS)


def validate_taobao_urls(urls: list[str], max_urls: int = 12) -> list[str]:
    """Validate, strip, deduplicate, and cap user-supplied Taobao/Tmall/m.tb.cn item URLs."""
    deduped: list[str] = []
    seen: set[str] = set()

    for raw in urls:
        cleaned = raw.strip()
        if not cleaned:
            continue
        if any(ch.isspace() for ch in cleaned):
            raise ValueError(f"Invalid Taobao URL (contains whitespace): {cleaned!r}")
        parts = urlsplit(cleaned)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(f"Invalid Taobao URL scheme or host: {cleaned!r}")
        if not _is_allowed_taobao_host(parts.hostname):
            raise ValueError(f"Unsupported domain for Taobao link: {parts.hostname!r}")
        if cleaned in seen:
            continue
        seen.add(cleaned)
        deduped.append(cleaned)

    if not deduped:
        raise ValueError("请至少提供一个有效的淘宝/天猫商品链接")
    if len(deduped) > max_urls:
        raise ValueError(f"手动链接数量不能超过 {max_urls} 条（当前 {len(deduped)} 条）")
    return deduped


class ManualLinksCollector(BaseTaobaoCollector):
    """Collects product images from 1–12 pasted Taobao/Tmall URLs using persistent Chrome."""

    def __init__(
        self,
        store: RunStore,
        profile_dir: Path,
        browser_factory: Callable[[], AbstractAsyncContextManager[Any]] | None = None,
        item_fetcher: Callable[[str, Path], Awaitable[list[Any]]] | None = None,
        max_urls: int = 12,
        max_verification_retries: int = 10,
    ) -> None:
        self.store = store
        self.profile_dir = Path(profile_dir)
        self.browser_factory = browser_factory
        self.item_fetcher = item_fetcher
        self.max_urls = max_urls
        self.max_verification_retries = max_verification_retries

    async def collect_for_run(
        self,
        run_id: str,
        max_shops: int = 12,
        max_per_shop: int = 6,
        max_total: int = 45,
        detail_shops: int = 3,
    ) -> list[CandidateItem]:
        """Validate manual URLs, fetch each item page fault-tolerantly, and deduplicate candidates."""
        if self.store.is_cancelled(run_id):
            raise asyncio.CancelledError()

        manifest = self.store.load_manifest(run_id)
        urls = validate_taobao_urls(manifest.manual_urls, max_urls=self.max_urls)
        if max_shops > 0 and len(urls) > max_shops:
            urls = urls[:max_shops]

        if manifest.status == RunStatus.CREATED:
            manifest.status = RunStatus.COLLECTING
            self.store.save_manifest(manifest)

        rdir = self.store.run_dir(run_id)
        raw_dir = rdir / "raw"
        candidates_dir = rdir / "candidates"
        raw_dir.mkdir(parents=True, exist_ok=True)
        candidates_dir.mkdir(parents=True, exist_ok=True)

        raw_records: list[RawImageRecord] = []
        if self.item_fetcher is not None:
            for url in urls:
                if self.store.is_cancelled(run_id):
                    raise asyncio.CancelledError()
                try:
                    fetched = await self.item_fetcher(url, raw_dir)
                    raw_records.extend(coerce_raw_record(item) for item in (fetched or []))
                except (asyncio.CancelledError, VerificationAbortError):
                    raise
                except Exception as exc:
                    logger.warning("Skipping manual link %s due to error: %s", url, exc)
        else:
            ctx_factory = (
                self.browser_factory
                if self.browser_factory is not None
                else lambda: open_persistent_chrome_context(self.profile_dir)
            )
            per_shop_fetch_cap = max(max_per_shop, max_per_shop + 4)
            async with ctx_factory() as context:
                pages = getattr(context, "pages", None)
                page = pages[0] if pages else await context.new_page()
                async with httpx.AsyncClient(follow_redirects=True, timeout=15.0) as client:
                    for idx, url in enumerate(urls, start=1):
                        if self.store.is_cancelled(run_id):
                            raise asyncio.CancelledError()
                        try:
                            records = await fetch_item_page_with_verification(
                                page=page,
                                item_url=url,
                                raw_dir=raw_dir,
                                store=self.store,
                                run_id=run_id,
                                client=client,
                                max_images=per_shop_fetch_cap,
                                shop_index=idx,
                                max_verification_retries=self.max_verification_retries,
                            )
                            raw_records.extend(records)
                        except (asyncio.CancelledError, VerificationAbortError):
                            raise
                        except Exception as exc:
                            logger.warning("Skipping manual link %s due to error: %s", url, exc)

        return filter_and_dedup_candidates(
            raw_records,
            candidates_dir=candidates_dir,
            max_per_shop=max_per_shop,
            max_total=max_total,
        )
