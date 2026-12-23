"""Real Chrome Taobao image-search collector with human-verification pause hooks."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator
from urllib.parse import parse_qs, urlsplit

import httpx

from app.collectors.base import BaseTaobaoCollector, RawImageRecord
from app.collectors.dedup import filter_and_dedup_candidates, normalize_taobao_image_url
from app.models import CandidateItem, RunStatus
from app.state import RunStore

logger = logging.getLogger(__name__)

VERIFICATION_URL_PATTERNS: tuple[str, ...] = (
    "login.taobao.com",
    "login.tmall.com",
    "punish",
    "sec.taobao.com",
)
VERIFICATION_TEXT_PATTERNS: tuple[str, ...] = (
    "滑块",
    "拖动",
    "安全验证",
    "请登录",
)
VERIFICATION_DOM_MARKERS: tuple[str, ...] = (
    "#baxia-dialog-content",
    ".baxia-dialog",
    "#nc_1_n1z",
    ".fm-login-id",
    'iframe[src*="login.taobao.com"]',
    'iframe[src*="login.tmall.com"]',
    'iframe[src*="sec.taobao.com"]',
    'iframe[src*="punish"]',
)

_TAOBAO_HOME_URL = "https://www.taobao.com"
_ITEM_PAGE_HOSTS: tuple[str, ...] = (
    "item.taobao.com",
    "detail.tmall.com",
    "detail.tmall.hk",
)
_ITEM_TARGET_HOSTS: tuple[str, ...] = _ITEM_PAGE_HOSTS + ("m.tb.cn",)


class VerificationAbortError(RuntimeError):
    """Raised when human verification retries are exhausted and collection must abort."""


_TAOBAO_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://item.taobao.com/",
}
_VALID_SOURCE_KINDS = {"main", "detail", "sku"}
_MAX_DOWNLOAD_BYTES = 25 * 1024 * 1024
_CONTENT_TYPE_EXTS = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
}
_IGNORED_IMAGE_SUBSTRINGS = (
    "data:",
    ".svg",
    "space.gif",
    "s.gif",
    "blank.gif",
    "1x1",
    "spacer",
)

# Extract main gallery carousel and detail images while excluding alternate-colorway SKU strips.
_EXTRACT_ITEM_JS = r"""
() => {
  const skuExcludeSelector = [
    '.J_TSaleProp',
    '[data-property]',
    '[data-vid]',
    '[class*="sku-"]',
    '[class*="sku_"]',
    '[class*="skuItem"]',
    '[class*="skuList"]',
    '[class*="SkuPanel"]',
    '[class*="saleProp"]',
    '[class*="color-list"]',
    '[class*="colorList"]',
    '[class*="valueItem"]',
  ].join(', ');

  const chromeExcludeSelector = [
    skuExcludeSelector,
    '[class*="recommend"]',
    '[class*="Recommend"]',
    '[class*="related"]',
    '[class*="Related"]',
    'footer',
    'header',
    'nav',
    '[class*="coupon"]',
    '[class*="Coupon"]',
  ].join(', ');

  const isExcluded = (el, selector) => {
    try {
      return Boolean(el.closest(selector));
    } catch {
      return false;
    }
  };

  const getUrl = (img) => {
    return (
      img.getAttribute('data-ks-lazyload') ||
      img.getAttribute('data-src') ||
      img.getAttribute('data-lazy-src') ||
      img.currentSrc ||
      img.getAttribute('src') ||
      ''
    ).trim();
  };

  const shopSelectors = [
    '.tb-shop-name a',
    '.slogo-shopname',
    '[class*="shopName"]',
    '[class*="ShopHeader"] a',
    '[class*="shop-name"]',
    '#J_ShopInfo .tb-shop-name',
  ];
  let shopName = '';
  let shopUrl = '';
  for (const sel of shopSelectors) {
    const node = document.querySelector(sel);
    if (node) {
      const txt = (node.textContent || '').trim();
      if (txt) {
        shopName = txt;
        shopUrl = node.getAttribute('href') || '';
        break;
      }
    }
  }

  const mainSelectors = [
    '#J_UlThumb img',
    '.tb-thumb img',
    '#J_ImgBooth',
    '[class*="PicGallery"] img',
    '[class*="thumbnails"] img',
    '[class*="thumbnail"] img',
    '[class*="mainPic"] img',
    '[class*="MainPic"] img',
    '[class*="picGallery"] img',
  ];
  const mainUrls = [];
  for (const sel of mainSelectors) {
    for (const img of document.querySelectorAll(sel)) {
      if (isExcluded(img, skuExcludeSelector)) continue;
      const u = getUrl(img);
      if (u) mainUrls.push(u);
    }
  }

  const detailSelectors = [
    '#description img',
    '.ke-post img',
    '[id*="description"] img',
    '[class*="descV8"] img',
    '[class*="desc-"] img',
    '[class*="DetailDesc"] img',
    '[class*="detail-content"] img',
  ];
  const detailUrls = [];
  for (const sel of detailSelectors) {
    for (const img of document.querySelectorAll(sel)) {
      if (isExcluded(img, chromeExcludeSelector)) continue;
      const rect = img.getBoundingClientRect();
      if ((rect.width > 0 && rect.width < 120) || (rect.height > 0 && rect.height < 120)) {
        continue;
      }
      const u = getUrl(img);
      if (u) detailUrls.push(u);
    }
  }

  return {
    pageUrl: location.href,
    shopName,
    shopUrl,
    mainUrls,
    detailUrls,
  };
}
"""

@dataclass(slots=True)
class SearchCard:
    """One deduplicated Taobao visual-search result card."""

    item_url: str
    shop_name: str
    image_url: str


_SHOP_BADGE_LINE_RE = re.compile(
    r"^(?:回头客|[\d.]+\s*年老店|金牌卖家|天猫|淘宝|企业店|月销|已售|好评率|[\d.]+万?人付款|\d+\.?\d*$)"
)
_SHOP_METRICS_TAIL_RE = re.compile(
    r"(?:\d\.\d(?:88VIP|90天|好评率|物流|宝贝|服务|商家)|88VIP|好评率\d|90天新增|平均\d|客服(?:满意度|平均)).*$"
)


def _clean_shop_name(raw: str) -> str:
    """Strip Taobao search badges and detail-page rating/shipping metrics from shop names."""
    text = (raw or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return ""
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    if len(lines) > 1:
        # On s.taobao.com cards, shop badges ("回头客5万", "13年老店") precede the shop name line.
        non_badge = [ln for ln in lines if not _SHOP_BADGE_LINE_RE.match(ln)]
        candidate = non_badge[-1] if non_badge else lines[-1]
    else:
        candidate = lines[0]
    cleaned = _SHOP_METRICS_TAIL_RE.sub("", candidate).strip(" \t|-·")
    return cleaned or candidate.strip()


_EXTRACT_SEARCH_LINKS_JS = r"""
() => {
  const results = [];
  const seenUrls = new Set();
  const anchors = document.querySelectorAll('a[href*="item.taobao.com"], a[href*="detail.tmall.com"], a[href*="detail.tmall.hk"]');
  for (const a of anchors) {
    const rawHref = (a.getAttribute('href') || '').trim();
    if (!rawHref) continue;
    const href = rawHref.startsWith('//') ? `https:${rawHref}` : rawHref;
    if (seenUrls.has(href)) continue;
    seenUrls.add(href);

    const card = a.closest('[class*="doubleCard"], [class*="Card"], [class*="card"], [class*="item"], .item, li') || a.parentElement;
    let shopName = '';
    let imageUrl = '';
    if (card) {
      const shopNode =
        card.querySelector('[class*="shopNameText"]') ||
        card.querySelector('[class*="shopName"], [class*="shop-name"], [class*="shopText"], [class*="nick"], .shop');
      if (shopNode) {
        shopName = (shopNode.innerText || shopNode.textContent || '').trim();
      }
      const mainPic = card.querySelector('img[class*="mainPic"]');
      const getSrc = (im) => {
        if (!im) return '';
        const u = (im.currentSrc || im.getAttribute('src') || im.getAttribute('data-src') || '').trim();
        return u.startsWith('data:') ? '' : u;
      };
      imageUrl = getSrc(mainPic);
      if (!imageUrl) {
        let bestArea = 0;
        for (const im of card.querySelectorAll('img')) {
          const cls = String(im.className || '');
          if (/iconPic|badge|logo/i.test(cls)) continue;
          const u = getSrc(im);
          if (!u) continue;
          const w = im.naturalWidth || im.width || 0;
          const h = im.naturalHeight || im.height || 0;
          const area = w * h;
          if (area >= bestArea && (area === 0 || (w >= 120 && h >= 120))) {
            bestArea = area;
            imageUrl = u;
          }
        }
      }
    }
    results.push({ itemUrl: href, shopName, imageUrl });
  }
  return results;
}
"""


def detect_verification_needed(url: str, page_text: str, marker_hits: list[str]) -> str | None:
    """Detect Taobao login, slider CAPTCHA, or anti-bot prompts without interacting with them."""
    url_lower = (url or "").lower()
    text = page_text or ""
    hits = [str(m).strip() for m in (marker_hits or []) if m and str(m).strip()]

    is_login = (
        "login.taobao.com" in url_lower
        or "login.tmall.com" in url_lower
        or "请登录" in text
        or any("login" in h.lower() for h in hits)
    )
    if is_login:
        return "检测到淘宝登录验证，请在弹出的 Chrome 窗口完成登录，完成后点击继续"

    is_security = (
        "punish" in url_lower
        or "sec.taobao.com" in url_lower
        or any(pattern in text for pattern in ("滑块", "拖动", "安全验证"))
        or any(token in h.lower() for h in hits for token in ("baxia", "nc_1_n1z"))
    )
    if is_security:
        return "检测到淘宝滑块/安全验证，请在弹出的 Chrome 窗口完成验证，完成后点击继续"

    if hits:
        return "检测到淘宝安全验证弹窗，请在弹出的 Chrome 窗口完成验证，完成后点击继续"

    return None


def coerce_raw_record(item: Any) -> RawImageRecord:
    """Accept a RawImageRecord or a 6-tuple and normalize it into RawImageRecord."""
    if isinstance(item, RawImageRecord):
        return item
    if isinstance(item, (tuple, list)) and len(item) == 6:
        shop_id, shop_name, item_url, image_url, local_path, source_kind = item
        kind_str = str(source_kind)
        if kind_str not in _VALID_SOURCE_KINDS:
            raise ValueError(f"Unsupported source_kind: {source_kind!r}")
        return RawImageRecord(
            shop_id=str(shop_id),
            shop_name=str(shop_name),
            item_url=str(item_url),
            image_url=str(image_url),
            local_path=Path(local_path),
            source_kind=kind_str,  # type: ignore[arg-type]
        )
    raise TypeError(f"Expected RawImageRecord or 6-tuple, got {type(item).__name__}")


def _extract_item_id(url: str) -> str:
    """Extract a safe item id from a Taobao/Tmall URL for fallback identifiers."""
    parts = urlsplit(url)
    qs = parse_qs(parts.query)
    raw_id = qs.get("id", [""])[0]
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "", raw_id)
    if cleaned:
        return cleaned
    tail = re.sub(r"[^a-zA-Z0-9_-]", "", parts.path.strip("/").split("/")[-1])
    return tail or "item"


def _make_shop_id(shop_name: str, shop_url: str, item_url: str) -> str:
    """Build a stable shop identifier from shop URL, shop name, or item ID."""
    if shop_url:
        host = (urlsplit(shop_url).hostname or "").lower()
        if host and host not in ("www.taobao.com", "item.taobao.com", "detail.tmall.com"):
            return re.sub(r"[^a-zA-Z0-9._-]", "_", host)
        qs = parse_qs(urlsplit(shop_url).query)
        user_id = qs.get("user_number_id", qs.get("sellerId", [""]))[0]
        cleaned_uid = re.sub(r"[^a-zA-Z0-9_-]", "", user_id)
        if cleaned_uid:
            return f"seller_{cleaned_uid}"
    if shop_name:
        normalized = re.sub(r"\s+", "_", shop_name.strip())
        if normalized:
            return f"shop_{normalized[:40]}"
    return f"item_{_extract_item_id(item_url)}"


def _normalize_candidate_image_url(raw_url: str) -> str | None:
    """Normalize a scraped Taobao CDN image URL and drop placeholders or non-http URLs."""
    cleaned = raw_url.strip()
    if not cleaned:
        return None
    lower = cleaned.lower()
    if any(token in lower for token in _IGNORED_IMAGE_SUBSTRINGS):
        return None
    normalized = normalize_taobao_image_url(cleaned)
    parts = urlsplit(normalized)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    return normalized


def _guess_image_ext(url: str, content_type: str) -> str:
    """Choose an image file extension based on Content-Type header or URL path."""
    mime = content_type.split(";", 1)[0].strip().lower()
    if mime in _CONTENT_TYPE_EXTS:
        return _CONTENT_TYPE_EXTS[mime]
    suffix = Path(urlsplit(url).path).suffix.lower()
    if suffix in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"):
        return ".jpg" if suffix == ".jpeg" else suffix
    return ".jpg"


@asynccontextmanager
async def open_persistent_chrome_context(profile_dir: Path) -> AsyncIterator[Any]:
    """Launch visible real Chrome with a persistent profile and always close cleanly."""
    from playwright.async_api import async_playwright

    profile_dir = Path(profile_dir)
    profile_dir.mkdir(parents=True, exist_ok=True)
    pw = await async_playwright().start()
    context = None
    try:
        context = await pw.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            channel="chrome",
            headless=False,
            viewport={"width": 1280, "height": 900},
        )
        yield context
    finally:
        try:
            if context is not None:
                try:
                    await context.close()
                except Exception as exc:
                    logger.warning("Failed to close Playwright browser context: %s", exc)
        finally:
            try:
                await pw.stop()
            except Exception as exc:
                logger.warning("Failed to stop Playwright runtime: %s", exc)


async def wait_for_human_verification(store: RunStore, run_id: str, reason: str) -> None:
    """Pause the run until the user completes verification or cancels the run."""
    if store.is_cancelled(run_id):
        raise asyncio.CancelledError()
    event = store.request_human_verification(run_id, reason)
    await event.wait()
    if store.is_cancelled(run_id):
        raise asyncio.CancelledError()


async def check_page_verification(page: Any) -> str | None:
    """Inspect current page URL, visible DOM markers, and text for verification prompts."""
    url = str(getattr(page, "url", "") or "")
    marker_hits: list[str] = []
    for selector in VERIFICATION_DOM_MARKERS:
        try:
            locator = page.locator(selector)
            count = await locator.count()
            if count > 0 and await locator.first.is_visible():
                marker_hits.append(selector)
        except Exception:
            continue

    page_text = ""
    try:
        raw_text = await page.evaluate(
            "() => (document.body && document.body.innerText ? document.body.innerText.slice(0, 4000) : '')"
        )
        if isinstance(raw_text, str):
            page_text = raw_text
    except Exception:
        page_text = ""

    return detect_verification_needed(url, page_text, marker_hits)


def _host_matches(url: str, domains: tuple[str, ...]) -> bool:
    """Return True if url's hostname matches or is a subdomain of any domain in domains."""
    host = (urlsplit(url).hostname or "").lower()
    return any(host == d or host.endswith(f".{d}") for d in domains)


def _should_renavigate_after_verification(current_url: str, target_url: str) -> bool:
    """Return True when post-verification URL is still gated or redirected off an item page."""
    curr = (current_url or "").strip()
    curr_lower = curr.lower()
    if any(p in curr_lower for p in VERIFICATION_URL_PATTERNS):
        return True
    if _host_matches(target_url, _ITEM_TARGET_HOSTS) and not _host_matches(curr, _ITEM_PAGE_HOSTS):
        return True
    return False


async def ensure_page_verified(
    page: Any,
    store: RunStore,
    run_id: str,
    target_url: str | None = None,
    max_retries: int = 10,
) -> None:
    """Pause for human verification whenever Taobao displays login or anti-bot prompts."""
    for _ in range(max_retries):
        if store.is_cancelled(run_id):
            raise asyncio.CancelledError()
        reason = await check_page_verification(page)
        if reason is None:
            return
        await wait_for_human_verification(store, run_id, reason)
        await asyncio.sleep(0.8)
        if target_url:
            current_url = str(getattr(page, "url", "") or "")
            if _should_renavigate_after_verification(current_url, target_url):
                try:
                    await page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
                except Exception as exc:
                    logger.debug("Re-navigation after verification failed for %s: %s", target_url, exc)
    raise VerificationAbortError("人工验证重试次数超过上限，任务已中止")


async def extract_item_images_from_page(
    page: Any,
    fallback_url: str,
    max_images: int = 10,
) -> tuple[str, str, list[tuple[str, str]]]:
    """Extract shop identity, main carousel URLs, and detail image URLs from an item page."""
    payload = await page.evaluate(_EXTRACT_ITEM_JS)
    page_url = str(payload.get("pageUrl") or fallback_url)
    raw_shop_name = _clean_shop_name(str(payload.get("shopName") or ""))
    shop_url = str(payload.get("shopUrl") or "").strip()
    item_id = _extract_item_id(page_url)

    shop_name = raw_shop_name or f"淘宝店铺_{item_id}"
    shop_id = _make_shop_id(raw_shop_name, shop_url, page_url)

    seen: set[str] = set()
    extracted: list[tuple[str, str]] = []
    for source_kind, raw_list in (
        ("main", payload.get("mainUrls") or []),
        ("detail", payload.get("detailUrls") or []),
    ):
        for raw_url in raw_list:
            if not isinstance(raw_url, str):
                continue
            normalized = _normalize_candidate_image_url(raw_url)
            if normalized is None or normalized in seen:
                continue
            seen.add(normalized)
            extracted.append((normalized, source_kind))
            if len(extracted) >= max_images:
                return shop_id, shop_name, extracted

    return shop_id, shop_name, extracted


async def download_image_bytes(
    url: str,
    dest_stem: Path,
    client: httpx.AsyncClient,
    referer: str = "https://item.taobao.com/",
    max_bytes: int = _MAX_DOWNLOAD_BYTES,
) -> Path | None:
    """Download a single image URL to dest_stem + guessed extension with a byte cap."""
    headers = dict(_TAOBAO_HEADERS)
    headers["Referer"] = referer
    try:
        async with client.stream("GET", url, headers=headers) as resp:
            if resp.status_code != 200:
                return None
            content_type = resp.headers.get("content-type", "")
            mime = content_type.split(";", 1)[0].strip().lower()
            if mime and not mime.startswith("image/") and mime != "application/octet-stream":
                return None
            raw_length = resp.headers.get("content-length")
            if raw_length:
                try:
                    if int(raw_length) > max_bytes:
                        logger.debug(
                            "Skipping oversized image %s (Content-Length=%s)",
                            url,
                            raw_length,
                        )
                        return None
                except ValueError:
                    pass
            buf = bytearray()
            async for chunk in resp.aiter_bytes():
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    logger.debug(
                        "Skipping oversized image %s (> %d bytes)",
                        url,
                        max_bytes,
                    )
                    return None
            if not buf:
                return None
            ext = _guess_image_ext(url, content_type)
            dest_path = dest_stem.with_suffix(ext)
            dest_path.write_bytes(bytes(buf))
            return dest_path
    except httpx.HTTPError as exc:
        logger.debug("Failed to download image %s: %s", url, exc)
        return None


async def fetch_item_page_with_verification(
    page: Any,
    item_url: str,
    raw_dir: Path,
    store: RunStore,
    run_id: str,
    client: httpx.AsyncClient,
    max_images: int = 10,
    shop_index: int = 1,
    max_verification_retries: int = 10,
) -> list[RawImageRecord]:
    """Open a Taobao/Tmall item page, pause if verification appears, and download its images."""
    if store.is_cancelled(run_id):
        raise asyncio.CancelledError()

    await page.goto(item_url, wait_until="domcontentloaded", timeout=30000)
    await ensure_page_verified(
        page,
        store,
        run_id,
        target_url=item_url,
        max_retries=max_verification_retries,
    )

    # Scroll lightly so lazy-loaded detail images populate quickly without heavy page stalling.
    for scroll_y in (1000, 2200):
        if store.is_cancelled(run_id):
            raise asyncio.CancelledError()
        try:
            await page.evaluate(f"() => window.scrollTo(0, {scroll_y})")
            await asyncio.sleep(0.25)
        except Exception:
            break

    await ensure_page_verified(
        page,
        store,
        run_id,
        target_url=item_url,
        max_retries=max_verification_retries,
    )

    shop_id, shop_name, image_entries = await extract_item_images_from_page(
        page,
        fallback_url=item_url,
        max_images=max_images,
    )
    item_id = _extract_item_id(item_url)
    sem = asyncio.Semaphore(6)

    async def _download_one(img_idx: int, image_url: str, source_kind: str) -> RawImageRecord | None:
        if store.is_cancelled(run_id):
            raise asyncio.CancelledError()
        async with sem:
            if store.is_cancelled(run_id):
                raise asyncio.CancelledError()
            dest_stem = raw_dir / f"shop{shop_index:02d}_{item_id}_{source_kind}_{img_idx:02d}"
            local_path = await download_image_bytes(image_url, dest_stem, client, referer=item_url)
            if local_path is None:
                return None
            return RawImageRecord(
                shop_id=shop_id,
                shop_name=shop_name,
                item_url=item_url,
                image_url=image_url,
                local_path=local_path,
                source_kind=source_kind,  # type: ignore[arg-type]
            )

    tasks = [
        _download_one(img_idx, image_url, source_kind)
        for img_idx, (image_url, source_kind) in enumerate(image_entries, start=1)
    ]
    results = await asyncio.gather(*tasks)
    return [r for r in results if r is not None]


async def _upload_source_image_for_search(
    page: Any,
    source_path: Path,
    store: RunStore,
    run_id: str,
    max_verification_retries: int,
) -> Any:
    """Navigate to Taobao home, upload source image into visual search, and return the results page."""
    await page.goto(_TAOBAO_HOME_URL, wait_until="domcontentloaded", timeout=30000)

    # Wait briefly for Taobao's async visual-search widget to hydrate when no file input is mounted yet.
    custom_input = page.locator("#image-search-custom-file-input")
    generic_inputs = page.locator('input[type="file"]')
    has_immediate_input = False
    try:
        has_immediate_input = (await custom_input.count() > 0) or (await generic_inputs.count() > 0)
    except Exception:
        has_immediate_input = False

    if not has_immediate_input:
        try:
            await page.wait_for_selector(
                '#image-search-custom-file-input, input[type="file"], .search-suggest-image-search-out-icon',
                state="attached",
                timeout=15000,
            )
        except Exception:
            pass

    await ensure_page_verified(
        page,
        store,
        run_id,
        target_url=_TAOBAO_HOME_URL,
        max_retries=max_verification_retries,
    )

    # After potential login redirect back to taobao.com, re-ensure visual search input is attached.
    uploaded = False
    used_custom_widget = False
    for attempt_wait in (False, True):
        if attempt_wait:
            # Clicking the outer visual-search trigger forces widget hydration on newer Taobao layouts.
            for widget_trigger in (
                ".search-suggest-image-search-out-icon",
                ".image-search-icon-outerMode",
                ".image-search-icon-wrapper",
            ):
                try:
                    trig = page.locator(widget_trigger)
                    if await trig.count() > 0:
                        await trig.first.click()
                        break
                except Exception:
                    continue
            try:
                await page.wait_for_selector(
                    '#image-search-custom-file-input, input[type="file"]',
                    state="attached",
                    timeout=6000,
                )
            except Exception:
                pass

        try:
            custom_input = page.locator("#image-search-custom-file-input")
            if await custom_input.count() > 0:
                await custom_input.first.set_input_files(str(source_path))
                uploaded = True
                used_custom_widget = True
                break
        except Exception as exc:
            logger.debug("Custom image-search file input upload failed: %s", exc)

        try:
            generic_inputs = page.locator('input[type="file"]')
            if await generic_inputs.count() > 0:
                await generic_inputs.first.set_input_files(str(source_path))
                uploaded = True
                break
        except Exception as exc:
            logger.debug("Direct file input upload failed: %s", exc)

    if not uploaded:
        trigger_selectors = (
            '[class*="image-search"]',
            '[class*="ImageSearch"]',
            '[class*="camera"]',
            '[aria-label*="图片"]',
            '[title*="图片"]',
            '.btn-search-image',
        )
        for sel in trigger_selectors:
            if store.is_cancelled(run_id):
                raise asyncio.CancelledError()
            try:
                loc = page.locator(sel)
                if await loc.count() == 0:
                    continue
                async with page.expect_file_chooser(timeout=5000) as fc_info:
                    await loc.first.click()
                chooser = await fc_info.value
                await chooser.set_files(str(source_path))
                uploaded = True
                break
            except Exception:
                continue

    if not uploaded:
        raise RuntimeError("未找到淘宝拍立淘图片上传入口，请改用「手动粘贴淘宝商品链接」兜底模式")

    # On Taobao 2026+, uploading into #image-search-custom-file-input opens a preview card
    # with a clickable `.upload-button.upload-button-active` ("搜索") that opens a new results tab.
    result_page = page
    confirm_selector = ".upload-button.upload-button-active"
    confirm_btn = page.locator(confirm_selector)
    if used_custom_widget:
        try:
            await page.wait_for_selector(confirm_selector, timeout=12000)
        except Exception:
            pass

    confirm_count = 0
    try:
        confirm_count = await confirm_btn.count()
    except Exception:
        confirm_count = 0

    if confirm_count > 0:
        context = getattr(page, "context", None)
        if context is not None and hasattr(context, "expect_page"):
            try:
                async with context.expect_page(timeout=15000) as new_page_info:
                    await confirm_btn.first.click()
                result_page = await new_page_info.value
                if hasattr(result_page, "wait_for_load_state"):
                    try:
                        await result_page.wait_for_load_state("domcontentloaded", timeout=20000)
                    except Exception:
                        pass
            except Exception:
                # Fallback if clicking submitted in the same tab or popup already appeared.
                pages = getattr(context, "pages", None) or []
                if len(pages) > 1 and pages[-1] is not page:
                    result_page = pages[-1]
        else:
            await confirm_btn.first.click()

    search_wait_selector = (
        'a[href*="item.taobao.com"], a[href*="detail.tmall.com"], a[href*="detail.tmall.hk"], '
        + ", ".join(VERIFICATION_DOM_MARKERS)
    )
    try:
        await result_page.wait_for_selector(search_wait_selector, timeout=12000)
    except Exception:
        await asyncio.sleep(0.5)
    await ensure_page_verified(result_page, store, run_id, max_retries=max_verification_retries)
    if "s.taobao.com" in str(getattr(result_page, "url", "") or "").lower():
        result_links_sel = 'a[href*="item.taobao.com"], a[href*="detail.tmall.com"], a[href*="detail.tmall.hk"]'
        try:
            if await result_page.locator(result_links_sel).count() == 0:
                await result_page.wait_for_selector(result_links_sel, timeout=10000)
        except Exception:
            pass
    return result_page


async def _extract_search_cards(page: Any, max_cards: int) -> list[SearchCard]:
    """Extract distinct-shop visual-search cards (item URL, clean shop name, cover image URL)."""
    if max_cards <= 0:
        return []
    raw_items = await page.evaluate(_EXTRACT_SEARCH_LINKS_JS)
    seen_shops: set[str] = set()
    selected: list[SearchCard] = []

    for entry in raw_items or []:
        item_url = str(entry.get("itemUrl") or "").strip()
        if not item_url:
            continue
        item_id = _extract_item_id(item_url)
        clean_shop = _clean_shop_name(str(entry.get("shopName") or ""))
        shop_name = clean_shop or f"淘宝店铺_{item_id}"
        dedup_key = clean_shop or f"item_{item_id}"
        if dedup_key in seen_shops:
            continue
        seen_shops.add(dedup_key)
        raw_img = str(entry.get("imageUrl") or "").strip()
        selected.append(SearchCard(item_url=item_url, shop_name=shop_name, image_url=raw_img))
        if len(selected) >= max_cards:
            break

    return selected


async def _extract_search_item_links(page: Any, max_shops: int) -> list[str]:
    """Extract item URLs from Taobao image search results deduplicated by shop."""
    cards = await _extract_search_cards(page, max_cards=max_shops)
    return [c.item_url for c in cards]


class TaobaoChromeCollector(BaseTaobaoCollector):
    """Collects same-style product images via Taobao visual search in visible real Chrome."""

    def __init__(
        self,
        store: RunStore,
        profile_dir: Path,
        browser_factory: Callable[[], AbstractAsyncContextManager[Any]] | None = None,
        page_runner: Callable[[Any], Awaitable[tuple[str, Any]]] | None = None,
        max_verification_retries: int = 10,
    ) -> None:
        self.store = store
        self.profile_dir = Path(profile_dir)
        self.browser_factory = browser_factory
        self.page_runner = page_runner
        self.max_verification_retries = max_verification_retries

    async def _run_page_runner(self, page: Any, run_id: str) -> list[RawImageRecord]:
        """Invoke injectable page_runner with human-verification pause/resume support."""
        assert self.page_runner is not None
        for _ in range(self.max_verification_retries):
            if self.store.is_cancelled(run_id):
                raise asyncio.CancelledError()
            status, payload = await self.page_runner(page)
            if status == "NEED_VERIFY":
                await wait_for_human_verification(self.store, run_id, str(payload))
                continue
            if status == "OK":
                return [coerce_raw_record(item) for item in (payload or [])]
            raise ValueError(f"Unexpected page_runner status: {status!r}")
        raise VerificationAbortError("人工验证重试次数超过上限，任务已中止")

    async def _run_browser_search(
        self,
        page: Any,
        run_id: str,
        source_path: Path,
        raw_dir: Path,
        max_shops: int,
        max_per_shop: int,
        detail_shops: int = 3,
    ) -> list[RawImageRecord]:
        """Hybrid fast search: harvest full-res covers across many shops on s.taobao.com, then enrich top detail_shops."""
        result_page = await _upload_source_image_for_search(
            page,
            source_path,
            self.store,
            run_id,
            max_verification_retries=self.max_verification_retries,
        )
        if result_page is None:
            result_page = page

        # Guard against accidentally scraping Taobao homepage recommendation ads if search never navigated.
        result_url = str(getattr(result_page, "url", "") or "").lower()
        parsed_res = urlsplit(result_url)
        if (parsed_res.hostname or "").lower() in {"www.taobao.com", "taobao.com"} and not parsed_res.query:
            return []

        for scroll_y in (1200, 2400):
            if self.store.is_cancelled(run_id):
                raise asyncio.CancelledError()
            try:
                await result_page.evaluate(f"() => window.scrollTo(0, {scroll_y})")
                await asyncio.sleep(0.5)
            except Exception:
                break

        search_card_cap = max(max_shops * 3, 36)
        cards = await _extract_search_cards(result_page, max_cards=search_card_cap)
        if not cards:
            return []

        raw_records: list[RawImageRecord] = []
        per_shop_fetch_cap = max_per_shop + 4
        async with httpx.AsyncClient(follow_redirects=True, timeout=15.0) as client:
            # Phase 1A: Fast concurrent harvest of full-res cover images directly from s.taobao.com cards.
            cover_sem = asyncio.Semaphore(8)

            async def _download_card_cover(idx: int, card: SearchCard) -> RawImageRecord | None:
                if self.store.is_cancelled(run_id):
                    raise asyncio.CancelledError()
                if not card.image_url:
                    return None
                normalized = _normalize_candidate_image_url(card.image_url)
                raw_fallback = (
                    f"https:{card.image_url}" if card.image_url.startswith("//") else card.image_url
                )
                candidates_to_try = [u for u in (normalized, raw_fallback) if u]
                if not candidates_to_try:
                    return None
                async with cover_sem:
                    if self.store.is_cancelled(run_id):
                        raise asyncio.CancelledError()
                    item_id = _extract_item_id(card.item_url)
                    dest_stem = raw_dir / f"grid{idx:02d}_{item_id}_main"
                    local_path: Path | None = None
                    chosen_url = candidates_to_try[0]
                    for try_url in dict.fromkeys(candidates_to_try):
                        local_path = await download_image_bytes(
                            try_url,
                            dest_stem,
                            client,
                            referer="https://s.taobao.com/",
                        )
                        if local_path is not None:
                            chosen_url = try_url
                            break
                    if local_path is None:
                        return None
                    return RawImageRecord(
                        shop_id=_make_shop_id(card.shop_name, "", card.item_url),
                        shop_name=card.shop_name,
                        item_url=card.item_url,
                        image_url=chosen_url,
                        local_path=local_path,
                        source_kind="main",
                    )

            cover_results = await asyncio.gather(
                *(_download_card_cover(idx, card) for idx, card in enumerate(cards, start=1))
            )
            raw_records.extend(r for r in cover_results if r is not None)

            # Phase 1B: Enrich multi-angle / close-up shots from only the top `detail_shops` stores.
            detail_target_cards = cards[: max(0, min(detail_shops, max_shops))]
            for idx, card in enumerate(detail_target_cards, start=1):
                if self.store.is_cancelled(run_id):
                    raise asyncio.CancelledError()
                try:
                    records = await fetch_item_page_with_verification(
                        page=result_page,
                        item_url=card.item_url,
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
                    logger.warning("Skipping Taobao item %s due to error: %s", card.item_url, exc)
        return raw_records

    async def collect_for_run(
        self,
        run_id: str,
        max_shops: int = 12,
        max_per_shop: int = 6,
        max_total: int = 45,
        detail_shops: int = 3,
    ) -> list[CandidateItem]:
        """Run Taobao visual search collection, deduplicate candidates, and return the pool."""
        if self.store.is_cancelled(run_id):
            raise asyncio.CancelledError()

        manifest = self.store.load_manifest(run_id)
        if manifest.status == RunStatus.CREATED:
            manifest.status = RunStatus.COLLECTING
            self.store.save_manifest(manifest)

        rdir = self.store.run_dir(run_id)
        raw_dir = rdir / "raw"
        candidates_dir = rdir / "candidates"
        raw_dir.mkdir(parents=True, exist_ok=True)
        candidates_dir.mkdir(parents=True, exist_ok=True)

        if self.page_runner is not None and self.browser_factory is None:
            raw_records = await self._run_page_runner(None, run_id)
        else:
            ctx_factory = (
                self.browser_factory
                if self.browser_factory is not None
                else lambda: open_persistent_chrome_context(self.profile_dir)
            )
            async with ctx_factory() as context:
                pages = getattr(context, "pages", None)
                page = pages[0] if pages else await context.new_page()
                if self.page_runner is not None:
                    raw_records = await self._run_page_runner(page, run_id)
                else:
                    source_path = rdir / manifest.source_filename
                    raw_records = await self._run_browser_search(
                        page=page,
                        run_id=run_id,
                        source_path=source_path,
                        raw_dir=raw_dir,
                        max_shops=max_shops,
                        max_per_shop=max_per_shop,
                        detail_shops=detail_shops,
                    )

        return filter_and_dedup_candidates(
            raw_records,
            candidates_dir=candidates_dir,
            max_per_shop=max_per_shop,
            max_total=max_total,
        )
