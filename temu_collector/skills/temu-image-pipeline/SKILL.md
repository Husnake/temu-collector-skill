---
name: temu-image-pipeline
description: Executes the Temu product image verification, cross-shop diversity selection, Nano Banana text/logo cleanup, and 5-image Temu-style generation pipeline (full run or single-item regeneration) for temu_collector runs.
---

# Temu Image Pipeline (Nano Banana)

This skill processes a `temu_collector` run directory (`<run_dir>`) using the `image-generator` subagent (Nano Banana), deterministic Pillow post-processing (`app.processors.postprocess`), and atomic `manifest.json` updates.

## Inputs & Mode Detection

Read `<run_dir>/manifest.json` first. Two invocation modes are supported:

1. **Full run mode**: `run_dir=<abs_path>`, optional `collector_dir=<abs_path>` (no `only_kind` / `only_item_id`). Execute Stages 2.1 -> 2.2 -> 2.3 -> 2.4.
2. **Single-item regenerate mode**: `run_dir=<abs_path>`, optional `collector_dir=<abs_path>`, `only_kind=cleaned|temu`, `only_item_id=<item_id>`. Regenerate **only** that single item, keep every other entry untouched, and restore the terminal status.

If `collector_dir` is omitted from the prompt, derive it as `<run_dir>/../..` (the `temu_collector/` directory containing `pyproject.toml`).

Never modify or overwrite `<run_dir>/source.<ext>` or any file outside `<run_dir>`.

## Mandatory Operational Rules

### 1. Atomic `manifest.json` Writes

Always write `<run_dir>/manifest.json` atomically so the polling Web UI never reads half-written JSON. Update `updated_at` to current UTC ISO-8601 on every write:

```python
import json, os, tempfile
from datetime import datetime, timezone
from pathlib import Path

def save_manifest_atomic(manifest_path: Path, data: dict) -> None:
    data["updated_at"] = datetime.now(timezone.utc).isoformat()
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=manifest_path.parent,
            prefix=".manifest_", suffix=".tmp", delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(payload)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, manifest_path)
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise
```

### 2. Parallel `image-generator` Execution

- **Never** run `image-generator` sequentially one image at a time when multiple images are pending.
- Read `manifest.nano_banana_concurrency` (default `5` if absent) and `manifest.max_cleaned_images` (default `15` if absent) from `<run_dir>/manifest.json` (or prompt arguments if provided).
- Dispatch `image-generator` subagents **concurrently in parallel batches of up to `manifest.nano_banana_concurrency` calls per turn** (default `5`; e.g., when concurrency is `5`, Stage 2.3 runs in batches of `5` and Stage 2.4 runs all `5` templates in a single parallel batch).
- Wait for a batch to finish, run post-processing on every returned file path, handle retries, atomically update `manifest.json`, then dispatch the next batch.
- Always pass exact absolute file paths of reference images in each `image-generator` brief and use the exact saved file paths returned by `image-generator` as `--src` to `postprocess.py`. Never invent file paths.

### 3. Deterministic Post-Processing Commands

Always invoke post-processing via `uv` from `<collector_dir>` (default `<run_dir>/../..`):

- **Cleaned reference image (`01_cleaned/`)**:
  ```bash
  uv run --directory <collector_dir> \
    python -m app.processors.postprocess validate-cleaned \
    --orig <cand_path> --src <raw_cleaned_path> --dst <final_cleaned_path>
  ```
  Prints JSON: `{"path", "width", "height", "size_bytes", "aspect_drift", "aspect_warning"}`.

- **Temu-style output image (`02_temu_style/`)**:
  ```bash
  uv run --directory <collector_dir> \
    python -m app.processors.postprocess normalize-temu \
    --src <raw_temu_path> --dst <final_temu_path> --preset <square_1_1|portrait_3_4>
  ```
  Prints JSON: `{"path", "width", "height", "size_bytes", "format"}`.

Preset target specs:
- `square_1_1`: aspect ratio `1:1`, normalized `1200×1200` RGB JPEG, `< 2MB`
- `portrait_3_4`: aspect ratio `3:4`, normalized `1340×1785` RGB JPEG, `< 2MB`

### 4. Cancellation Check

Before starting each stage or batch, re-read `manifest.json`. If `status == "cancelled"`, stop immediately without overwriting `status`.

---

## Full Run Mode

### Stage 2.1 — Strict Same-Style & Same-Color Visual Verification

1. Set `status = "processing_ai"`, `sub_stage = "verifying_same_item"`, save `manifest.json` atomically.
2. Visually inspect `<run_dir>/<source_filename>` (the **sole product truth** for style, structure, color, print/pattern, material, and original product branding/text).
3. Visually inspect every candidate image in `manifest.candidates` (`<run_dir>/candidates/<filename>`).
4. Apply the verification rule based on `manifest.is_manual_links`:
   - **`is_manual_links == false` (automatic Taobao search — strict)**:
     - Keep ONLY images that match **BOTH** exact style/silhouette/structure **AND** exact color/print/pattern of `source.<ext>`.
     - Reject alternate colorways, different prints/patterns, accessories-only shots, unrelated items, pure size charts, text-only announcements, shipping/after-sales notices, and noisy banner collages.
     - **Mismatched seller logo rule**: If the item itself is strictly the same style & same color, **KEEP** it even if it carries another seller's watermark, store logo, or private-label mark not present on `source.<ext>`. Set `has_mismatched_seller_logo: true` and write a concise `logo_note` (e.g. `"bottom-right white watermark"` or `"chest third-party brand tag"`). Otherwise set `has_mismatched_seller_logo: false`, `logo_note: null`.
   - **`is_manual_links == true` (user-pasted Taobao links — lightweight noise filter)**:
     - Filter out pure size charts, text-only notices, shipping/after-sales banners, and obviously wrong-colorway SKU thumbnails.
     - Do not hard-reject borderline user-chosen links unless 0 valid product images remain.
     - Still tag `has_mismatched_seller_logo: true` + `logo_note` whenever another seller's logo/watermark appears.
5. For every valid candidate, populate diversity tags:
   - `angle`: e.g. `front`, `side`, `back`, `top`, `detail`
   - `presentation`: e.g. `studio`, `flatlay`, `model`, `scene`, `closeup`
   - `subject_variant`: e.g. `single`, `set`, `worn`, `in_use`
6. Retain only verified candidates in `manifest.candidates` (removing rejected ones) with `selected: false` initially, so Stage 2.2 selects strictly from verified items.
7. **Zero-match handling**:
   - If **0** candidates pass verification (including when `manifest.candidates` is empty):
     - Set `match_found: false`
     - Set `match_message: "没有采集到相应同款产品"` (**exact string, character-for-character**)
     - Check `manifest.generate_temu_on_no_match`:
       - If `false`: set `status: "no_match"`, `sub_stage: null`, write `manifest.json` atomically, and **stop**.
       - If `true`: leave `cleaned_items: []`, save `manifest.json` atomically, skip Stages 2.2 and 2.3, and proceed directly to **Stage 2.4** using `<run_dir>/<source_filename>` only. At the end of Stage 2.4, keep `match_found: false` and `match_message: "没有采集到相应同款产品"`, and set `status: "completed"`.
   - If ≥1 candidate passes: set `match_found: true`, `match_message: null`, save `manifest.json` atomically, and continue to Stage 2.2.

### Stage 2.2 — Cross-Shop Diversity Selection (`<= manifest.max_cleaned_images`)

1. Set `sub_stage = "selecting_diverse"`.
2. Group verified candidates by `shop_id`.
3. Select up to `manifest.max_cleaned_images` (default **15** if absent) candidates (or keep **all** if fewer exist) via round-robin across shops while maximizing coverage of unique `(angle, presentation, subject_variant)` combinations.
4. Set `selected: true` on chosen candidates and `selected: false` on all others.
5. Save `manifest.json` atomically.

### Stage 2.3 — Parallel Nano Banana Cleanup (`01_cleaned/`)

1. Set `sub_stage = "cleaning_images"`, save `manifest.json` atomically.
2. Order selected candidates stably (`01.jpg`, `02.jpg`, ... up to `manifest.max_cleaned_images`, using zero-padded 2-digit indices matching `item_id = f"c{idx:02d}"`).
3. Process selected candidates in **parallel batches of up to `manifest.nano_banana_concurrency` (default 5) `image-generator` calls per turn**.
4. Each `image-generator` brief must include:
   - Input image to edit: `<run_dir>/candidates/<filename>`
   - Truth reference image: `<run_dir>/<source_filename>`
   - **Remove**: all overlaid Chinese marketing copy, promo labels, price badges, size/dimension arrows, callout boxes, store watermarks, and decorative borders/text. If `has_mismatched_seller_logo == true`, explicitly remove the third-party seller logo described in `logo_note` and seamlessly reconstruct the underlying surface/fabric.
   - **Preserve**: exact product silhouette, color, material, texture, lighting, composition, framing, model/scene, and any physical product logo/print/text that **matches** `<run_dir>/<source_filename>`.
   - **Aspect ratio**: strictly preserve the candidate image's **exact original aspect ratio and framing** (`<width>x<height>`). Do NOT crop to square or drop top/bottom content.
5. For each returned file path `<raw_path>`, run:
   ```bash
   uv run --directory <collector_dir> \
     python -m app.processors.postprocess validate-cleaned \
     --orig <run_dir>/candidates/<filename> \
     --src <raw_path> \
     --dst <run_dir>/01_cleaned/<NN>.jpg
   ```
6. **Retry rule**: If `image-generator` fails, `validate-cleaned` exits non-zero, OR `aspect_warning` is `true`, retry that single item **once** (explicitly stressing the original aspect ratio `<width>x<height>` and full uncropped framing on retry).
7. Record each item in `manifest.cleaned_items` as:
   - Success: `{"item_id": "c01", "candidate_id": ..., "source_filename": ..., "output_filename": "01.jpg", "shop_name": ..., "status": "done", "angle": ..., "presentation": ..., "width": ..., "height": ..., "size_bytes": ..., "aspect_warning": ..., "error": null}`
   - **`aspect_warning: true`-only after retry** (when `validate-cleaned` succeeded and produced a valid image): mark `status: "done"` with `aspect_warning: true`, keeping `output_filename`, `width`, `height`, and `size_bytes` so the user keeps the image with a visible warning badge.
   - Failure after retry (when `image-generator` or `validate-cleaned` failed): set `status: "failed"`, `output_filename: null`, and a concise `error` string. Partial success is expected — one failure must never abort the other items.
8. Save `manifest.json` atomically after **every** batch finishes.

### Stage 2.4 — Parallel Temu-Style Generation (`02_temu_style/`)

1. Set `sub_stage = "generating_temu"`, save `manifest.json` atomically.
2. Build reference image list:
   - Primary sole truth: `<run_dir>/<source_filename>`
   - Secondary angle/detail helpers (only when `match_found == true`): up to 2–3 `done` images from `01_cleaned/` chosen for distinct `angle`/`presentation`.
3. Read target preset from `manifest.temu_preset`:
   - `square_1_1`: target aspect ratio **`1:1`** (will be normalized to `1200×1200` RGB JPEG `< 2MB`)
   - `portrait_3_4`: target aspect ratio **`3:4`** (will be normalized to `1340×1785` RGB JPEG `< 2MB`)
4. Read the 5 templates from `manifest.templates` (always honor custom user-edited templates).
5. Invoke `image-generator` in **parallel batches of up to `manifest.nano_banana_concurrency` (default 5) calls per turn** (when concurrency >= 5, dispatch all 5 templates in one parallel batch).
6. Each `image-generator` brief must specify:
   - All reference image absolute paths (`source.<ext>` labeled as primary product truth; cleaned refs labeled as multi-angle structural helpers)
   - Template name and full prompt from `manifest.templates`
   - Optional product hint from `manifest.product_hint` if non-empty
   - Exact target aspect ratio (`1:1` or `3:4`)
   - **Strict product fidelity**: match style, silhouette, color, material, and original brand marks from `source.<ext>`
   - **Strict language rule**: **ZERO Chinese characters**, no watermarks, no promo stickers, no price tags
7. For each returned file path `<raw_path>`, run:
   ```bash
   uv run --directory <collector_dir> \
     python -m app.processors.postprocess normalize-temu \
     --src <raw_path> \
     --dst <run_dir>/02_temu_style/<template_id>.jpg \
     --preset <manifest.temu_preset>
   ```
8. **Retry rule**: Retry any failed template **once**.
9. Record each result in `manifest.temu_items` as:
   - `item_id`: e.g. `f"t{idx:02d}"`
   - `template_id`, `template_name`
   - `output_filename`: `"<template_id>.jpg"` on success, `null` on failure
   - `status`: `"done"` or `"failed"`
   - `width`, `height`, `size_bytes` from `normalize-temu` JSON output
   - `error`: concise string on failure, else `null`
10. Save `manifest.json` atomically after Batch 1 and again after Batch 2.
11. **Finalize terminal status**:
    - Set `sub_stage = null`.
    - If at least one Temu item or cleaned item has `status == "done"`: set `status = "completed"` (preserving `match_found` and `match_message` — including `"没有采集到相应同款产品"` when `match_found == false`).
    - If ALL attempted items failed with zero usable output: set `status = "failed"` and write a concise summary to `error_message`.
    - Save `manifest.json` atomically.

---

## Single-Item Regenerate Mode

Triggered with `run_dir=<abs_path>`, `only_kind=cleaned|temu`, `only_item_id=<item_id>`.

1. Read `<run_dir>/manifest.json` and snapshot the run's prior terminal status (`prior_status`, typically `"completed"` or `"no_match"`). Do **not** alter any entry other than the matching `only_item_id`.
2. If `only_kind == "cleaned"`:
   - Locate `entry` in `manifest.cleaned_items` where `entry.item_id == only_item_id`.
   - Locate its matching candidate in `manifest.candidates` via `candidate_id`.
   - If missing or if regeneration fails after retry: set ONLY that item's `status = "failed"` and concise `error` string, set `sub_stage = null`, write a concise note to `error_message` (optional), **restore/keep `status = prior_status`** (`"completed"` / `"no_match"` — never flip the entire delivered run to `"failed"`), save `manifest.json` atomically, and stop.
   - Re-run ONLY that single `image-generator` cleanup call using the Stage 2.3 prompt rules (preserving original aspect ratio, removing Chinese overlays and any mismatched seller logo noted in `logo_note`).
   - Run `postprocess.py validate-cleaned` overwriting `<run_dir>/01_cleaned/<output_filename>` (or `<NN>.jpg` derived from `item_id` if previously `null`). Retry once on failure or `aspect_warning: true` (if only `aspect_warning: true` after retry, mark `status: "done"` with `aspect_warning: true`).
   - Update only that single `CleanedItem` entry in `manifest.cleaned_items`.
3. If `only_kind == "temu"`:
   - Locate `entry` in `manifest.temu_items` where `entry.item_id == only_item_id`.
   - Locate its matching template in `manifest.templates` via `template_id`.
   - If missing or if regeneration fails after retry: set ONLY that item's `status = "failed"` and concise `error` string, set `sub_stage = null`, write a concise note to `error_message` (optional), **restore/keep `status = prior_status`** (`"completed"` / `"no_match"` — never flip the entire delivered run to `"failed"`), save `manifest.json` atomically, and stop.
   - Re-run ONLY that single `image-generator` call using `source.<ext>` + up to 2–3 distinct `done` cleaned images + `manifest.temu_preset` following Stage 2.4 rules (zero Chinese text).
   - Run `postprocess.py normalize-temu` overwriting `<run_dir>/02_temu_style/<template_id>.jpg`. Retry once on failure.
   - Update only that single `TemuItem` entry in `manifest.temu_items`.
4. Set `sub_stage = null`, clear `error_message = null` on success, restore/keep the run's prior terminal status (`"no_match"` if `match_found is False and not manifest.temu_items`, else `"completed"`), and save `manifest.json` atomically.
