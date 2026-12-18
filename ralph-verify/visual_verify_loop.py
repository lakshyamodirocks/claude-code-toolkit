#!/usr/bin/env python3
"""
visual_verify_loop.py — Autonomous UI polish gate (headless browser + perceptual diff).

WHAT THIS SOLVES: "dull/blank deliveries" — catches blank pages, JS errors,
mobile breakage, and visual regression before a human sees it.

PATTERN:
  1. Serve the HTML file (python http.server in-process thread)
  2. Drive headless Chromium via Playwright (desktop + mobile viewports)
  3. Screenshot each viewport
  4. Perceptual diff via SSIM (scikit-image) against baseline/target screenshot
  5. Report: mismatch score + bounding boxes of changed regions
  6. Hard-fail detection: blank page, JS console errors, mobile breakage
  7. LLM-fix stub: TODO interface for the next agent step

DEPS (install once):
  pip install playwright scikit-image numpy pillow
  python3 -m playwright install chromium

USAGE:
  # Full run (serve + screenshot + diff):
  python3 visual_verify_loop.py /path/to/site.html

  # With an existing baseline to compare against:
  python3 visual_verify_loop.py /path/to/site.html --baseline /path/to/baseline.png

  # Check-only mode (for ralph.sh VERIFY_CMD — exits 0 if SSIM >= threshold):
  python3 visual_verify_loop.py /path/to/site.html --baseline /path/base.png --threshold 0.92 --check-only

  # Save screenshots to a specific dir:
  python3 visual_verify_loop.py /path/to/site.html --out-dir /tmp/screens/

  # Supply a target image instead of live baseline (diff against a design mockup):
  python3 visual_verify_loop.py /path/to/site.html --target /path/to/mockup.png

EXIT CODES:
  0 — all gates pass (SSIM >= threshold, no blank, no JS errors)
  1 — gate failed (diff too large, blank page, JS error detected)
  2 — dependency/setup error (playwright not installed, etc.)
"""

from __future__ import annotations

import argparse
import http.server
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

# ── VIEWPORT CONFIGS ───────────────────────────────────────────────────────────
VIEWPORTS = {
    "desktop": {"width": 1280, "height": 800},
    "mobile":  {"width": 390,  "height": 844},   # iPhone 14 Pro equiv
}

# ── BLANK-PAGE DETECTION ───────────────────────────────────────────────────────
BLANK_PIXEL_THRESHOLD = 0.98   # fraction of identical pixels = blank
BLANK_COLORS = {(255, 255, 255), (0, 0, 0)}  # white or black = likely blank


# ── DEPENDENCY CHECK ───────────────────────────────────────────────────────────

def _check_deps() -> list[str]:
    """Return list of missing dependency names."""
    missing = []
    try:
        import skimage  # noqa: F401
    except ImportError:
        missing.append("scikit-image  (pip install scikit-image)")
    try:
        import numpy  # noqa: F401
    except ImportError:
        missing.append("numpy  (pip install numpy)")
    try:
        import PIL  # noqa: F401
    except ImportError:
        missing.append("pillow  (pip install pillow)")
    try:
        from playwright.sync_api import sync_playwright  # noqa: F401
    except ImportError:
        missing.append("playwright  (pip install playwright && python3 -m playwright install chromium)")
    return missing


# ── LOCAL HTTP SERVER ──────────────────────────────────────────────────────────

class _SilentHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args, **kwargs):  # suppress request logs
        pass


def _serve_dir(directory: str, port: int) -> threading.Thread:
    """Serve `directory` on `port` in a daemon thread. Returns the thread."""
    os.chdir(directory)
    server = http.server.HTTPServer(("127.0.0.1", port), _SilentHandler)

    def _run():
        server.serve_forever()

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    return t


def _find_free_port(start: int = 18900) -> int:
    import socket
    for p in range(start, start + 100):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    raise RuntimeError("No free port found in range")


# ── SCREENSHOT VIA PLAYWRIGHT ──────────────────────────────────────────────────

def _screenshot_page(
    url: str,
    viewport: dict,
    out_path: str,
    timeout_ms: int = 15_000,
) -> dict:
    """
    Load URL in headless Chromium, take full-page screenshot, collect console errors.
    Returns dict: {screenshot_path, console_errors, page_title, blank_detected}
    """
    from playwright.sync_api import sync_playwright

    console_errors: list[str] = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context(
            viewport=viewport,
            # Emulate mobile UA for mobile viewport
            user_agent=(
                "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
                if viewport["width"] < 600 else
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
            ),
        )
        page = context.new_page()

        # Collect JS console errors
        page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)

        try:
            page.goto(url, wait_until="networkidle", timeout=timeout_ms)
        except Exception as e:  # noqa: BLE001
            console_errors.append(f"[playwright] page.goto failed: {e}")

        title = page.title()

        # Full-page screenshot
        page.screenshot(path=out_path, full_page=True)
        browser.close()

    # Blank detection
    blank = _is_blank_screenshot(out_path)
    return {
        "screenshot_path": out_path,
        "console_errors": console_errors,
        "page_title": title,
        "blank_detected": blank,
    }


# ── BLANK DETECTION ────────────────────────────────────────────────────────────

def _is_blank_screenshot(path: str) -> bool:
    """Return True if the screenshot looks blank (monochrome or nearly so)."""
    from PIL import Image
    import numpy as np

    img = Image.open(path).convert("RGB")
    arr = np.array(img)
    total = arr.shape[0] * arr.shape[1]

    # Check if dominant color covers > BLANK_PIXEL_THRESHOLD of pixels
    for color in BLANK_COLORS:
        mask = (
            (arr[:, :, 0] == color[0]) &
            (arr[:, :, 1] == color[1]) &
            (arr[:, :, 2] == color[2])
        )
        if mask.sum() / total >= BLANK_PIXEL_THRESHOLD:
            return True

    # Also flag if std dev across all pixels is very low (near-uniform color)
    if arr.std() < 5.0:
        return True

    return False


# ── PERCEPTUAL DIFF (SSIM) ─────────────────────────────────────────────────────

def _ssim_diff(img_a_path: str, img_b_path: str) -> dict:
    """
    Compute SSIM between two screenshots.
    Returns dict: {ssim_score, diff_image_path, mismatch_regions}
    """
    from PIL import Image
    import numpy as np
    from skimage.metrics import structural_similarity as ssim

    # Load + resize to same dims (take min to avoid padding artifacts)
    img_a = Image.open(img_a_path).convert("RGB")
    img_b = Image.open(img_b_path).convert("RGB")

    target_w = min(img_a.width, img_b.width)
    target_h = min(img_a.height, img_b.height)
    img_a = img_a.resize((target_w, target_h), Image.LANCZOS)
    img_b = img_b.resize((target_w, target_h), Image.LANCZOS)

    arr_a = np.array(img_a)
    arr_b = np.array(img_b)

    # SSIM over full image (channel_axis for color)
    score, diff = ssim(arr_a, arr_b, full=True, channel_axis=2, data_range=255)

    # Diff map: invert so bright = mismatch
    diff_uint8 = ((1.0 - diff) * 255).astype(np.uint8)

    # Find mismatch bounding boxes (simple thresholded regions)
    from PIL import ImageFilter
    diff_img = Image.fromarray(diff_uint8)
    diff_gray = diff_img.convert("L")

    # Threshold: pixels with diff > 30 (out of 255) are "changed"
    threshold = 30
    arr_gray = np.array(diff_gray)
    changed = arr_gray > threshold

    # Find bounding box of changed region
    rows = np.any(changed, axis=1)
    cols = np.any(changed, axis=0)
    mismatch_regions = []
    if rows.any():
        rmin, rmax = np.where(rows)[0][[0, -1]]
        cmin, cmax = np.where(cols)[0][[0, -1]]
        mismatch_regions.append({
            "top": int(rmin), "bottom": int(rmax),
            "left": int(cmin), "right": int(cmax),
            "area_px": int(changed.sum()),
            "pct_changed": round(float(changed.sum() / changed.size) * 100, 2),
        })

    # Save diff image
    diff_path = img_a_path.replace(".png", "_diff.png")
    Image.fromarray(diff_uint8).save(diff_path)

    return {
        "ssim_score": round(float(score), 4),
        "diff_image_path": diff_path,
        "mismatch_regions": mismatch_regions,
        "resolution": f"{target_w}x{target_h}",
    }


# ── LLM-FIX STUB ──────────────────────────────────────────────────────────────

def _llm_fix_stub(html_path: str, diff_report: dict, console_errors: list[str]) -> dict:
    """
    TODO: Replace this stub with an actual LLM call.

    INTERFACE CONTRACT (what the real implementation should accept/return):
    - Input:  html_path (str) — path to the HTML file to fix
              diff_report (dict) — from _ssim_diff(), contains ssim_score + mismatch_regions
              console_errors (list[str]) — JS errors from the browser
    - Output: dict with keys:
              "fixed_html_path" (str) — path where fixed HTML was written
              "changes_made" (list[str]) — human-readable list of what was changed
              "confidence" (float 0-1) — how confident the LLM is in the fix

    SUGGESTED IMPLEMENTATION:
        import anthropic
        client = anthropic.Anthropic()
        html_content = Path(html_path).read_text()
        prompt = (
            f"You are fixing UI issues in an HTML file.\\n"
            f"SSIM score vs baseline: {diff_report['ssim_score']} (target: >=0.92)\\n"
            f"Mismatch regions: {diff_report['mismatch_regions']}\\n"
            f"JS console errors: {console_errors}\\n\\n"
            f"HTML file content:\\n{html_content}\\n\\n"
            f"Fix the UI issues. Return ONLY the corrected HTML, nothing else."
        )
        response = client.messages.create(
            model="claude-sonnet-4-5",
            max_tokens=8192,
            messages=[{"role": "user", "content": prompt}]
        )
        fixed_html = response.content[0].text
        out_path = html_path.replace(".html", "_fixed.html")
        Path(out_path).write_text(fixed_html)
        return {"fixed_html_path": out_path, "changes_made": ["LLM fix applied"], "confidence": 0.8}
    """
    print("[LLM-FIX STUB] Would call LLM here with:")
    print(f"  html_path     : {html_path}")
    print(f"  ssim_score    : {diff_report.get('ssim_score', 'N/A')}")
    print(f"  mismatch_pct  : {(diff_report.get('mismatch_regions') or [{}])[0].get('pct_changed', 'N/A')}%")
    print(f"  console_errors: {len(console_errors)} error(s)")
    print("  [stub returns no-op — replace with actual LLM call per docstring above]")
    return {
        "fixed_html_path": None,
        "changes_made": [],
        "confidence": 0.0,
        "_stub": True,
    }


# ── MAIN ORCHESTRATOR ──────────────────────────────────────────────────────────

def run_visual_verify(
    html_path: str,
    baseline_path: str | None = None,
    target_path: str | None = None,
    out_dir: str | None = None,
    ssim_threshold: float = 0.85,
    check_only: bool = False,
) -> dict:
    """
    Full visual verify run. Returns a report dict.
    Exit status is inferred from report["overall_pass"].
    """
    html_file = Path(html_path).resolve()
    if not html_file.exists():
        return {"error": f"HTML file not found: {html_path}", "overall_pass": False}

    out = Path(out_dir) if out_dir else html_file.parent / "ralph-screens"
    out.mkdir(parents=True, exist_ok=True)

    report: dict = {
        "html_path": str(html_file),
        "viewports": {},
        "ssim_threshold": ssim_threshold,
        "overall_pass": True,
        "failures": [],
    }

    # ── 1. Serve the file ─────────────────────────────────────────────────────
    port = _find_free_port()
    _serve_dir(str(html_file.parent), port)
    url = f"http://127.0.0.1:{port}/{html_file.name}"
    time.sleep(0.5)  # let server start
    print(f"[serve] Serving {html_file.name} at {url}")

    # ── 2. Screenshot each viewport ───────────────────────────────────────────
    for vp_name, vp in VIEWPORTS.items():
        screen_path = str(out / f"screen_{vp_name}.png")
        print(f"[screenshot] {vp_name} {vp['width']}x{vp['height']} -> {screen_path}")
        try:
            result = _screenshot_page(url, vp, screen_path)
        except Exception as e:  # noqa: BLE001
            report["viewports"][vp_name] = {"error": str(e)}
            report["failures"].append(f"{vp_name}: screenshot failed: {e}")
            report["overall_pass"] = False
            continue

        vp_report: dict = {
            "screenshot_path": screen_path,
            "page_title": result["page_title"],
            "console_errors": result["console_errors"],
            "blank_detected": result["blank_detected"],
        }

        # Hard-fail: blank page
        if result["blank_detected"]:
            msg = f"{vp_name}: BLANK PAGE DETECTED"
            print(f"[FAIL] {msg}")
            report["failures"].append(msg)
            report["overall_pass"] = False

        # Hard-fail: JS console errors
        if result["console_errors"]:
            for err in result["console_errors"]:
                msg = f"{vp_name}: JS ERROR: {err}"
                print(f"[FAIL] {msg}")
                report["failures"].append(msg)
            report["overall_pass"] = False

        # ── 3. SSIM diff ──────────────────────────────────────────────────────
        compare_path = baseline_path or target_path
        if compare_path and Path(compare_path).exists():
            print(f"[diff] SSIM diff {vp_name} vs {compare_path}")
            diff = _ssim_diff(compare_path, screen_path)
            vp_report["diff"] = diff
            print(f"[diff] SSIM={diff['ssim_score']:.4f} | changed={diff['mismatch_regions'][0]['pct_changed'] if diff['mismatch_regions'] else 0}%")

            if diff["ssim_score"] < ssim_threshold:
                msg = f"{vp_name}: SSIM {diff['ssim_score']:.4f} < threshold {ssim_threshold}"
                print(f"[FAIL] {msg}")
                report["failures"].append(msg)
                report["overall_pass"] = False

                # ── 4. LLM-fix stub (would be called in non-check-only mode) ──
                if not check_only:
                    fix = _llm_fix_stub(str(html_file), diff, result["console_errors"])
                    vp_report["llm_fix_stub"] = fix
        elif compare_path:
            print(f"[warn] Baseline/target not found: {compare_path} — skipping SSIM diff")
            print(f"[info] Screenshot saved to {screen_path} — use it as baseline next run")
        else:
            print(f"[info] No baseline provided — screenshot saved to {screen_path}")
            print(f"[info] Re-run with --baseline {screen_path} to enable SSIM diff")

        report["viewports"][vp_name] = vp_report

    # ── 5. Mobile-specific breakage check ─────────────────────────────────────
    mob = report["viewports"].get("mobile", {})
    mob_errors = mob.get("console_errors", [])
    mob_blank = mob.get("blank_detected", False)
    if mob_blank or mob_errors:
        msg = "mobile: breakage detected (blank or JS errors on mobile viewport)"
        if msg not in report["failures"]:
            report["failures"].append(msg)
            report["overall_pass"] = False

    # ── 6. Save report JSON ───────────────────────────────────────────────────
    report_path = str(out / "last_diff.json")
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)
    print(f"\n[report] Written: {report_path}")

    return report


# ── CLI ────────────────────────────────────────────────────────────────────────

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Visual verify loop: serve HTML, screenshot, SSIM diff, report failures."
    )
    parser.add_argument("html_path", help="Path to the HTML file to verify")
    parser.add_argument("--baseline", help="Path to baseline screenshot (PNG) for SSIM diff")
    parser.add_argument("--target", help="Path to target/mockup screenshot (PNG) for SSIM diff")
    parser.add_argument("--threshold", type=float, default=0.85,
                        help="SSIM score threshold for pass (default: 0.85; 1.0 = identical)")
    parser.add_argument("--out-dir", help="Directory to write screenshots and report JSON")
    parser.add_argument("--check-only", action="store_true",
                        help="Gate mode: exit 0 if pass, 1 if fail (no LLM fix stub)")

    args = parser.parse_args()

    # Dependency check
    missing = _check_deps()
    if missing:
        print("[ERROR] Missing dependencies:")
        for dep in missing:
            print(f"  - {dep}")
        print("\nInstall them with:")
        print("  pip install playwright scikit-image numpy pillow")
        print("  python3 -m playwright install chromium")
        return 2

    report = run_visual_verify(
        html_path=args.html_path,
        baseline_path=args.baseline,
        target_path=args.target,
        out_dir=args.out_dir,
        ssim_threshold=args.threshold,
        check_only=args.check_only,
    )

    if report.get("error"):
        print(f"[ERROR] {report['error']}")
        return 1

    print("\n" + "="*60)
    if report["overall_pass"]:
        print("RESULT: PASS — all visual gates satisfied")
    else:
        print("RESULT: FAIL — gates not satisfied:")
        for f in report["failures"]:
            print(f"  - {f}")
    print("="*60)

    return 0 if report["overall_pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
