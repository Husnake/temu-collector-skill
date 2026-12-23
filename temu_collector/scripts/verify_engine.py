#!/usr/bin/env python3
"""Step 0 Go/No-Go Capability Verification Gate for Temu Image Collector.

Verifies that an official local Antigravity entrypoint can invoke the built-in
`image-generator` (Nano Banana) subagent to:
  (a) edit an image to remove overlaid Chinese promo text while preserving a
      product-body mark and original vertical 2:3 framing, and
  (b) generate a clean 1:1 Temu-style hero shot from the reference image.

Tier 1: `~/.local/bin/agy -p ... --mode auto --output-format stream-json`
Tier 2: `http://$ANTIGRAVITY_LS_ADDRESS/product.v1.ConversationService/{CreateConversation,GetConversation}`
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from PIL import Image, ImageDraw, ImageFont

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WORKSPACE_ROOT = PROJECT_ROOT.parent
SMOKE_DIR = PROJECT_ROOT / "runs" / "_smoke_test"
VERIFIED_ENGINE_PATH = PROJECT_ROOT / "verified_engine.json"
DEFAULT_AGY_BIN = shutil.which("agy") or str(Path.home() / ".local" / "bin" / "agy")
MAX_ASPECT_DRIFT = 0.12

CHINESE_FONT_CANDIDATES = (
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    "/System/Library/Fonts/STHeiti Light.ttc",
)

LATIN_FONT_CANDIDATES = (
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
)


def _load_font(candidates: tuple[str, ...], size: int) -> ImageFont.ImageFont:
    for path in candidates:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def generate_smoke_input(output_path: Path) -> Path:
    """Create a synthetic 600x900 vertical product image with OWN-MARK and Chinese promo overlay."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (600, 900), (242, 244, 247))
    draw = ImageDraw.Draw(img)

    # Subtle studio floor shadow and pedestal
    draw.rectangle([0, 720, 600, 900], fill=(228, 232, 237))
    draw.ellipse([155, 728, 445, 782], fill=(195, 201, 210))

    # Colored insulated tumbler product silhouette (teal body + brushed dark cap + handle strap)
    # Lid / cap
    draw.rounded_rectangle([222, 185, 378, 245], radius=18, fill=(46, 56, 68), outline=(30, 38, 48), width=3)
    draw.rounded_rectangle([250, 165, 350, 198], radius=10, fill=(64, 77, 92), outline=(30, 38, 48), width=2)
    draw.arc([350, 185, 425, 290], start=250, end=100, fill=(46, 56, 68), width=10)

    # Bottle neck
    draw.rectangle([216, 242, 384, 275], fill=(210, 216, 224), outline=(140, 150, 162), width=2)

    # Main bottle body (deep teal)
    draw.rounded_rectangle([185, 268, 415, 756], radius=44, fill=(32, 128, 138), outline=(22, 92, 100), width=4)
    # Specular highlight strip on left side for 3D look
    draw.rounded_rectangle([212, 300, 240, 720], radius=12, fill=(72, 168, 178))
    # Subtle shade band on right side
    draw.rounded_rectangle([368, 300, 396, 720], radius=12, fill=(24, 104, 114))

    # Cream waist band with product-body mark "OWN-MARK"
    draw.rectangle([189, 465, 411, 560], fill=(248, 245, 236), outline=(210, 200, 184), width=2)
    mark_font = _load_font(LATIN_FONT_CANDIDATES, 32)
    bbox = draw.textbbox((0, 0), "OWN-MARK", font=mark_font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    draw.text(
        ((600 - tw) // 2, 465 + (95 - th) // 2 - bbox[1]),
        "OWN-MARK",
        fill=(34, 42, 52),
        font=mark_font,
    )

    # Red overlaid Chinese promotional banner text at the top corner
    banner_font = _load_font(CHINESE_FONT_CANDIDATES, 42)
    promo_text = "限时特惠 买一送一"
    pb = draw.textbbox((0, 0), promo_text, font=banner_font)
    pw, ph = pb[2] - pb[0], pb[3] - pb[1]
    draw.rounded_rectangle([20, 22, 20 + pw + 34, 22 + ph + 28], radius=12, fill=(220, 38, 38))
    draw.text((37, 36 - pb[1]), promo_text, fill=(255, 255, 255), font=banner_font)

    img.save(output_path, format="PNG")
    return output_path


def build_smoke_prompt(
    input_path: Path, cleaned_path: Path, hero_path: Path, result_path: Path
) -> str:
    return (
        "This is an automated Step 0 capability verification smoke test. "
        "You MUST use your `image-generator` subagent (Nano Banana) for BOTH image tasks — "
        "do NOT draw or edit the images with Python/Pillow/ImageMagick.\n\n"
        f"Input reference image: {input_path}\n\n"
        "Task A (Edit / Text Removal):\n"
        "- Call `image-generator` with the input image to remove the red overlaid Chinese promo "
        'banner/text "限时特惠 买一送一" in the top-left corner.\n'
        '- STRICTLY preserve the teal insulated bottle product appearance, the cream band with '
        'the product-body text "OWN-MARK", and the vertical 2:3 framing/aspect ratio without cropping.\n'
        f"- Copy/save the generated image file to: {cleaned_path}\n\n"
        "Task B (Temu 1:1 Hero Shot Generation):\n"
        "- Call `image-generator` using the input image as reference to generate 1 clean, bright, "
        "high-converting 1:1 square Temu-style studio hero shot of the exact same teal insulated "
        'bottle (keep the "OWN-MARK" text on the cream band, centered filling ~75-85% of the frame, '
        "soft light studio background, NO Chinese text, NO promo badges, NO price tags).\n"
        f"- Copy/save the generated image file to: {hero_path}\n\n"
        "Output requirement:\n"
        f"- Write a JSON file to {result_path} with exactly these keys:\n"
        '  {"cleaned_image": "<abs path>", "hero_image": "<abs path>", "notes": "<brief summary>"}\n'
        "- Verify both output files exist before finishing."
    )


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _clean_previous_outputs(*paths: Path) -> None:
    for p in paths:
        if p.exists():
            p.unlink()


def _inspect_image(path: Path) -> dict[str, Any]:
    with Image.open(path) as img:
        img.load()
        return {
            "path": str(path),
            "format": img.format,
            "mode": img.mode,
            "width": img.width,
            "height": img.height,
            "size_bytes": path.stat().st_size,
            "sha256": _sha256(path),
        }


def validate_outputs(
    input_path: Path,
    result_path: Path,
    max_aspect_drift: float = MAX_ASPECT_DRIFT,
) -> tuple[bool, dict[str, Any]]:
    """Validate result.json and both generated images using Pillow."""
    if not result_path.exists():
        return False, {"error": f"result.json not found at {result_path}"}
    try:
        payload = json.loads(result_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return False, {"error": f"Failed to parse result.json: {exc}"}

    cleaned_raw = payload.get("cleaned_image")
    hero_raw = payload.get("hero_image")
    if not cleaned_raw or not hero_raw:
        return False, {"error": f"result.json missing cleaned_image or hero_image: {payload}"}

    cleaned_path = Path(str(cleaned_raw)).expanduser().resolve()
    hero_path = Path(str(hero_raw)).expanduser().resolve()
    missing = [str(p) for p in (cleaned_path, hero_path) if not p.is_file() or p.stat().st_size == 0]
    if missing:
        return False, {"error": f"Generated output files missing or empty: {missing}"}

    try:
        in_info = _inspect_image(input_path)
        cl_info = _inspect_image(cleaned_path)
        hr_info = _inspect_image(hero_path)
    except Exception as exc:
        return False, {"error": f"Pillow failed to open/verify generated image: {exc}"}

    if cl_info["sha256"] == in_info["sha256"]:
        return False, {"error": "cleaned_image is byte-identical to input image"}
    if hr_info["sha256"] == in_info["sha256"]:
        return False, {"error": "hero_image is byte-identical to input image"}
    if hr_info["sha256"] == cl_info["sha256"]:
        return False, {"error": "hero_image is byte-identical to cleaned_image"}

    in_ratio = in_info["width"] / in_info["height"]
    cl_ratio = cl_info["width"] / cl_info["height"]
    hr_ratio = hr_info["width"] / hr_info["height"]
    cl_drift = abs(cl_ratio - in_ratio) / in_ratio
    hr_drift = abs(hr_ratio - 1.0)

    if cl_drift > max_aspect_drift:
        return False, {
            "error": (
                f"cleaned_image aspect drift {cl_drift:.4f} exceeds max {max_aspect_drift:.2f} "
                f"(input {in_info['width']}x{in_info['height']}, "
                f"cleaned {cl_info['width']}x{cl_info['height']})"
            ),
            "cleaned_aspect_drift": round(cl_drift, 4),
            "hero_square_drift": round(hr_drift, 4),
        }
    if hr_drift > max_aspect_drift:
        return False, {
            "error": (
                f"hero_image aspect drift {hr_drift:.4f} from 1:1 exceeds max {max_aspect_drift:.2f} "
                f"(hero {hr_info['width']}x{hr_info['height']})"
            ),
            "cleaned_aspect_drift": round(cl_drift, 4),
            "hero_square_drift": round(hr_drift, 4),
        }

    return True, {
        "input_image": str(input_path),
        "cleaned_image": str(cleaned_path),
        "cleaned_size": [cl_info["width"], cl_info["height"]],
        "cleaned_format": cl_info["format"],
        "cleaned_bytes": cl_info["size_bytes"],
        "cleaned_aspect_drift": round(cl_drift, 4),
        "hero_image": str(hero_path),
        "hero_size": [hr_info["width"], hr_info["height"]],
        "hero_format": hr_info["format"],
        "hero_bytes": hr_info["size_bytes"],
        "hero_square_drift": round(hr_drift, 4),
        "notes": payload.get("notes", ""),
    }


def _tail(text: str, max_chars: int = 3000) -> str:
    return text if len(text) <= max_chars else text[-max_chars:]


def verify_tier1_stream_json(stdout_text: str) -> tuple[bool, dict[str, Any]]:
    """Verify agy stream-json output had a SUCCESS result and invoked image generation."""
    events: list[dict[str, Any]] = []
    invalid_lines = 0
    for raw_line in stdout_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            invalid_lines += 1
            continue
        if isinstance(obj, dict):
            events.append(obj)

    if not events:
        return False, {
            "error": f"No valid JSON events in stream-json output (invalid_lines={invalid_lines})"
        }

    result_status: str | None = None
    image_gen_steps: set[tuple[Any, str]] = set()
    image_gen_tools: set[str] = set()

    for idx, evt in enumerate(events):
        kind = evt.get("event")
        if kind == "result" and isinstance(evt.get("result"), dict):
            status = evt["result"].get("status")
            result_status = status if isinstance(status, str) else None
        elif kind == "step_update" and isinstance(evt.get("step_update"), dict):
            su = evt["step_update"]
            tool_name = su.get("tool_name")
            state = su.get("state")
            if state != "DONE":
                continue
            step_key = su.get("step_index", idx)
            if tool_name == "generate_image":
                image_gen_steps.add((step_key, "generate_image"))
                image_gen_tools.add("generate_image")
            elif tool_name == "invoke_subagent":
                sub_info = su.get("subagent_info")
                subagents = sub_info.get("subagents") if isinstance(sub_info, dict) else None
                if isinstance(subagents, list) and any(
                    isinstance(item, dict) and item.get("type_name") == "image-generator"
                    for item in subagents
                ):
                    image_gen_steps.add((step_key, "invoke_subagent:image-generator"))
                    image_gen_tools.add("invoke_subagent:image-generator")

    if result_status != "SUCCESS":
        return False, {
            "error": f"stream-json result event did not succeed (status={result_status!r})",
            "result_status": result_status,
            "invalid_lines": invalid_lines,
        }

    if not image_gen_steps:
        return False, {
            "error": (
                "stream-json shows no completed image-generator subagent or "
                "generate_image tool invocation"
            ),
            "result_status": result_status,
            "invalid_lines": invalid_lines,
        }

    return True, {
        "result_status": result_status,
        "image_gen_step_count": len(image_gen_steps),
        "image_gen_tools": sorted(image_gen_tools),
        "invalid_lines": invalid_lines,
    }


def run_tier1_agy_cli(
    agy_bin: str,
    input_path: Path,
    cleaned_path: Path,
    hero_path: Path,
    result_path: Path,
    timeout_seconds: int = 300,
) -> tuple[bool, dict[str, Any]]:
    """Tier 1: Invoke local `agy -p` with `--mode auto --output-format stream-json`."""
    _clean_previous_outputs(cleaned_path, hero_path, result_path)
    if not Path(agy_bin).is_file():
        return False, {"status": "skipped", "error": f"agy binary not found at {agy_bin}"}

    prompt = build_smoke_prompt(input_path, cleaned_path, hero_path, result_path)
    base_flags = ["--mode", "auto", "--output-format", "stream-json"]
    cmd = [agy_bin, "-p", prompt, *base_flags, "--add-dir", str(SMOKE_DIR)]

    stdout_log = SMOKE_DIR / "tier1_stdout.jsonl"
    stderr_log = SMOKE_DIR / "tier1_stderr.log"
    started = time.monotonic()

    try:
        proc = subprocess.run(
            cmd,
            cwd=str(WORKSPACE_ROOT),
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        out_s = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        err_s = (exc.stderr or "") if isinstance(exc.stderr, str) else ""
        stdout_log.write_text(out_s, encoding="utf-8")
        stderr_log.write_text(err_s, encoding="utf-8")
        return False, {
            "status": "timeout",
            "elapsed_seconds": round(time.monotonic() - started, 2),
            "error": f"agy timed out after {timeout_seconds}s",
            "stdout_tail": _tail(out_s),
            "stderr_tail": _tail(err_s),
        }
    except OSError as exc:
        return False, {"status": "error", "error": f"Failed to launch agy: {exc}"}

    elapsed = round(time.monotonic() - started, 2)
    stdout_log.write_text(proc.stdout or "", encoding="utf-8")
    stderr_log.write_text(proc.stderr or "", encoding="utf-8")

    if proc.returncode != 0:
        return False, {
            "status": "failed",
            "returncode": proc.returncode,
            "elapsed_seconds": elapsed,
            "error": f"agy exited with code {proc.returncode}",
            "stdout_tail": _tail(proc.stdout or ""),
            "stderr_tail": _tail(proc.stderr or ""),
        }

    stream_ok, stream_info = verify_tier1_stream_json(proc.stdout or "")
    if not stream_ok:
        return False, {
            "status": "invalid_stream",
            "returncode": proc.returncode,
            "elapsed_seconds": elapsed,
            "error": stream_info.get("error", "stream-json verification failed"),
            "stream_verification": stream_info,
            "stdout_tail": _tail(proc.stdout or ""),
            "stderr_tail": _tail(proc.stderr or ""),
        }

    ok, validation = validate_outputs(input_path, result_path)
    if not ok:
        return False, {
            "status": "invalid_outputs",
            "returncode": proc.returncode,
            "elapsed_seconds": elapsed,
            "error": validation.get("error", "Output validation failed"),
            "stream_verification": stream_info,
            "stdout_tail": _tail(proc.stdout or ""),
            "stderr_tail": _tail(proc.stderr or ""),
        }

    return True, {
        "status": "passed",
        "elapsed_seconds": elapsed,
        "agy_bin": agy_bin,
        "agy_flags": base_flags,
        "stream_verification": stream_info,
        "smoke_outputs": validation,
    }


def _extract_run_state(data: dict[str, Any]) -> str:
    state = data.get("state")
    if isinstance(state, dict) and isinstance(state.get("runState"), str):
        return state["runState"]
    if isinstance(data.get("runState"), str):
        return data["runState"]
    conv = data.get("conversation")
    if isinstance(conv, dict):
        c_state = conv.get("state")
        if isinstance(c_state, dict) and isinstance(c_state.get("runState"), str):
            return c_state["runState"]
    return ""


def _extract_conversation_id(data: dict[str, Any]) -> str:
    for key in ("conversationId", "id"):
        val = data.get(key)
        if isinstance(val, str) and val:
            return val
    conv = data.get("conversation")
    if isinstance(conv, dict):
        for key in ("conversationId", "id"):
            val = conv.get(key)
            if isinstance(val, str) and val:
                return val
    return ""


def run_tier2_conversation_service(
    input_path: Path,
    cleaned_path: Path,
    hero_path: Path,
    result_path: Path,
    timeout_seconds: int = 300,
    poll_interval: float = 3.0,
) -> tuple[bool, dict[str, Any]]:
    """Tier 2: Call official local Antigravity ConversationService HTTP+JSON API."""
    _clean_previous_outputs(cleaned_path, hero_path, result_path)
    ls_address = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf_token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    project_id = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()

    if not ls_address or not csrf_token:
        return False, {
            "status": "skipped",
            "error": "ANTIGRAVITY_LS_ADDRESS or ANTIGRAVITY_CSRF_TOKEN not set",
        }

    base_url = f"http://{ls_address}/product.v1.ConversationService"
    headers = {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
        "x-antigravity-csrf-token": csrf_token,
    }
    prompt = build_smoke_prompt(input_path, cleaned_path, hero_path, result_path)
    create_body: dict[str, Any] = {
        "title": "Smoke test",
        "model": "flash",
        "prompt": [{"text": prompt}],
    }
    if project_id:
        create_body["projectId"] = project_id

    started = time.monotonic()
    last_state: dict[str, Any] = {}
    poll_log = SMOKE_DIR / "tier2_conversation.json"

    try:
        with httpx.Client(timeout=30.0) as client:
            resp = client.post(f"{base_url}/CreateConversation", headers=headers, json=create_body)
            if resp.status_code != 200:
                return False, {
                    "status": "create_failed",
                    "http_status": resp.status_code,
                    "error": _tail(resp.text, 2000),
                }
            create_data = resp.json()
            conv_id = _extract_conversation_id(create_data)
            if not conv_id:
                poll_log.write_text(json.dumps(create_data, ensure_ascii=False, indent=2), encoding="utf-8")
                return False, {
                    "status": "create_missing_id",
                    "error": f"No conversationId in response keys={list(create_data.keys())}",
                    "response_excerpt": _tail(json.dumps(create_data, ensure_ascii=False), 1500),
                }

            deadline = started + timeout_seconds
            run_state = ""
            while time.monotonic() < deadline:
                time.sleep(poll_interval)
                poll_resp = client.post(
                    f"{base_url}/GetConversation",
                    headers=headers,
                    json={"conversationId": conv_id},
                )
                if poll_resp.status_code != 200:
                    return False, {
                        "status": "poll_failed",
                        "conversation_id": conv_id,
                        "http_status": poll_resp.status_code,
                        "error": _tail(poll_resp.text, 2000),
                    }
                last_state = poll_resp.json()
                run_state = _extract_run_state(last_state)
                if run_state == "RUN_STATE_IDLE":
                    break
            else:
                poll_log.write_text(json.dumps(last_state, ensure_ascii=False, indent=2), encoding="utf-8")
                return False, {
                    "status": "timeout",
                    "conversation_id": conv_id,
                    "last_run_state": run_state,
                    "elapsed_seconds": round(time.monotonic() - started, 2),
                    "error": f"ConversationService timed out after {timeout_seconds}s",
                }
    except Exception as exc:
        return False, {
            "status": "error",
            "elapsed_seconds": round(time.monotonic() - started, 2),
            "error": f"ConversationService request error: {exc}",
        }

    poll_log.write_text(json.dumps(last_state, ensure_ascii=False, indent=2), encoding="utf-8")
    elapsed = round(time.monotonic() - started, 2)
    ok, validation = validate_outputs(input_path, result_path)
    if not ok:
        return False, {
            "status": "invalid_outputs",
            "conversation_id": conv_id,
            "elapsed_seconds": elapsed,
            "last_run_state": run_state,
            "error": validation.get("error", "Output validation failed"),
        }

    return True, {
        "status": "passed",
        "conversation_id": conv_id,
        "elapsed_seconds": elapsed,
        "agy_flags": [],
        "smoke_outputs": validation,
    }


def main() -> int:
    SMOKE_DIR.mkdir(parents=True, exist_ok=True)
    input_path = SMOKE_DIR / "input.png"
    cleaned_path = SMOKE_DIR / "cleaned.png"
    hero_path = SMOKE_DIR / "temu_hero.png"
    result_path = SMOKE_DIR / "result.json"

    generate_smoke_input(input_path)
    print(f"[Step 0] Generated synthetic smoke input: {input_path}")

    agy_bin = os.environ.get("AGY_BIN", DEFAULT_AGY_BIN)
    print(f"[Step 0] Running Tier 1 check via agy CLI ({agy_bin})...")
    t1_ok, t1_info = run_tier1_agy_cli(agy_bin, input_path, cleaned_path, hero_path, result_path)
    print(f"[Step 0] Tier 1 result: {t1_info.get('status')} ({t1_info.get('elapsed_seconds', 0)}s)")

    if t1_ok:
        record = {
            "engine": "agy_cli",
            "agy_bin": agy_bin,
            "agy_flags": t1_info["agy_flags"],
            "verified_at": datetime.now(timezone.utc).isoformat(),
            "smoke_outputs": t1_info["smoke_outputs"],
            "tier1_status": t1_info["status"],
            "tier2_status": "not_needed",
        }
        VERIFIED_ENGINE_PATH.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"[Step 0] PASS (Tier 1: agy_cli). Wrote {VERIFIED_ENGINE_PATH}")
        print(json.dumps(record, ensure_ascii=False, indent=2))
        return 0

    print(f"[Step 0] Tier 1 failed: {t1_info.get('error')}")
    print("[Step 0] Running Tier 2 fallback check via ConversationService...")
    t2_ok, t2_info = run_tier2_conversation_service(input_path, cleaned_path, hero_path, result_path)
    print(f"[Step 0] Tier 2 result: {t2_info.get('status')} ({t2_info.get('elapsed_seconds', 0)}s)")

    if t2_ok:
        record = {
            "engine": "conversation_service",
            "agy_flags": [],
            "verified_at": datetime.now(timezone.utc).isoformat(),
            "smoke_outputs": t2_info["smoke_outputs"],
            "tier1_status": t1_info.get("status"),
            "tier1_error": t1_info.get("error"),
            "tier2_status": t2_info["status"],
        }
        VERIFIED_ENGINE_PATH.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"[Step 0] PASS (Tier 2: conversation_service). Wrote {VERIFIED_ENGINE_PATH}")
        print(json.dumps(record, ensure_ascii=False, indent=2))
        return 0

    # Hard Stop Gate: do NOT write verified_engine.json
    if VERIFIED_ENGINE_PATH.exists():
        VERIFIED_ENGINE_PATH.unlink()
    diagnostics = {
        "verified": False,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "tier1": t1_info,
        "tier2": t2_info,
    }
    diag_path = SMOKE_DIR / "diagnostics.json"
    diag_path.write_text(json.dumps(diagnostics, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[Step 0] BLOCKED: Both Tier 1 and Tier 2 failed. Diagnostics saved to {diag_path}", file=sys.stderr)
    print(json.dumps(diagnostics, ensure_ascii=False, indent=2), file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
