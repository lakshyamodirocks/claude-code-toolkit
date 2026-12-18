#!/usr/bin/env python3
"""
verify.py — Machine-verifiable exit gates for the Ralph loop.

WHAT THIS SOLVES: The loop exits ONLY when a concrete, binary check passes.
No "the agent says it's done" — only "the artifact proves it's done."

LIBRARY (import and use in your own scripts):
    from verify import file_exists, tests_pass, json_valid, http_200

CLI:
    python3 verify.py <gate> [args...]

    python3 verify.py file_exists /tmp/output.html
    python3 verify.py tests_pass ./tests/          # path to test dir/file
    python3 verify.py json_valid /tmp/result.json
    python3 verify.py http_200 http://localhost:8080/
    python3 verify.py all_of file_exists:/tmp/a.html json_valid:/tmp/b.json
    python3 verify.py any_of http_200:http://localhost:8080 file_exists:/tmp/done

Returns:
    Exit code 0 — gate PASSES (loop should stop)
    Exit code 1 — gate FAILS  (loop should retry)
"""

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable


# ── GATE FUNCTIONS ─────────────────────────────────────────────────────────────

def file_exists(path: str) -> tuple[bool, str]:
    """Pass when the file (or dir) at `path` exists and is non-empty."""
    p = Path(path)
    if not p.exists():
        return False, f"Path does not exist: {path}"
    if p.is_file() and p.stat().st_size == 0:
        return False, f"File exists but is empty: {path}"
    return True, f"Exists and non-empty: {path} ({p.stat().st_size if p.is_file() else 'dir'} bytes)"


def tests_pass(test_path: str = ".", extra_args: str = "") -> tuple[bool, str]:
    """
    Pass when pytest exits 0.
    test_path: directory or file to run pytest on.
    extra_args: additional pytest args (string, space-separated).
    """
    cmd = ["python3", "-m", "pytest", test_path, "-v", "--tb=short"]
    if extra_args:
        cmd += extra_args.split()
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if result.returncode == 0:
            # Extract summary line from pytest output
            lines = result.stdout.strip().splitlines()
            summary = next((l for l in reversed(lines) if "passed" in l or "failed" in l), "pytest passed")
            return True, summary
        else:
            lines = result.stdout.strip().splitlines()
            summary = next((l for l in reversed(lines) if "passed" in l or "failed" in l or "error" in l), "")
            return False, f"pytest failed (exit {result.returncode}). {summary}\nSTDERR: {result.stderr[-500:]}"
    except subprocess.TimeoutExpired:
        return False, "pytest timed out (120s)"
    except FileNotFoundError:
        return False, "pytest not found — install with: pip install pytest"


def json_valid(path: str) -> tuple[bool, str]:
    """Pass when the file at `path` exists, is non-empty, and parses as valid JSON."""
    ok, msg = file_exists(path)
    if not ok:
        return False, msg
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        kind = type(data).__name__
        if isinstance(data, (dict, list)):
            count = len(data)
            return True, f"Valid JSON ({kind}, {count} items): {path}"
        return True, f"Valid JSON ({kind}): {path}"
    except json.JSONDecodeError as e:
        return False, f"JSON parse error in {path}: {e}"


def http_200(url: str, timeout: int = 10) -> tuple[bool, str]:
    """Pass when the URL returns HTTP 200 within `timeout` seconds."""
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            code = resp.getcode()
            if code == 200:
                return True, f"HTTP 200 from {url}"
            return False, f"HTTP {code} from {url} (expected 200)"
    except urllib.error.HTTPError as e:
        return False, f"HTTP error {e.code} from {url}: {e.reason}"
    except urllib.error.URLError as e:
        return False, f"URL error for {url}: {e.reason}"
    except Exception as e:  # noqa: BLE001
        return False, f"Request failed for {url}: {e}"


def py_compile_clean(path: str) -> tuple[bool, str]:
    """Pass when the Python file at `path` compiles without syntax errors."""
    ok, msg = file_exists(path)
    if not ok:
        return False, msg
    try:
        result = subprocess.run(
            ["python3", "-m", "py_compile", path],
            capture_output=True, text=True
        )
        if result.returncode == 0:
            return True, f"py_compile clean: {path}"
        return False, f"py_compile error in {path}: {result.stderr.strip()}"
    except FileNotFoundError:
        return False, "python3 not found"


def html_non_blank(path: str, min_bytes: int = 200) -> tuple[bool, str]:
    """
    Pass when the HTML file is non-empty and contains a visible body element.
    Heuristic: file >= min_bytes AND contains '<body' (case-insensitive).
    """
    ok, msg = file_exists(path)
    if not ok:
        return False, msg
    p = Path(path)
    size = p.stat().st_size
    if size < min_bytes:
        return False, f"HTML too small ({size} bytes < {min_bytes}): {path}"
    content = p.read_text(encoding="utf-8", errors="replace").lower()
    if "<body" not in content:
        return False, f"No <body> tag found in: {path}"
    if content.count("<") < 5:  # rough "has structure" check
        return False, f"HTML looks like bare text (too few tags): {path}"
    return True, f"HTML looks non-blank ({size} bytes, has <body>): {path}"


# ── COMPOSITE GATES ────────────────────────────────────────────────────────────

GATE_MAP: dict[str, Callable] = {
    "file_exists": file_exists,
    "tests_pass": tests_pass,
    "json_valid": json_valid,
    "http_200": http_200,
    "py_compile_clean": py_compile_clean,
    "html_non_blank": html_non_blank,
}


def _parse_gate_arg(gate_arg: str) -> tuple[str, str]:
    """Parse 'gate_name:arg' into (gate_name, arg). Colon optional."""
    if ":" in gate_arg:
        name, _, arg = gate_arg.partition(":")
        return name.strip(), arg.strip()
    return gate_arg.strip(), ""


def all_of(*gate_args: str) -> tuple[bool, str]:
    """Pass only when ALL listed gates pass. Format: gate:arg"""
    results = []
    for ga in gate_args:
        name, arg = _parse_gate_arg(ga)
        fn = GATE_MAP.get(name)
        if fn is None:
            return False, f"Unknown gate: {name}"
        ok, msg = fn(arg) if arg else fn()
        results.append((ok, f"[{name}] {msg}"))
        if not ok:
            # Fail-fast: stop at first failure
            return False, "\n".join(m for _, m in results)
    return True, "\n".join(m for _, m in results)


def any_of(*gate_args: str) -> tuple[bool, str]:
    """Pass when ANY listed gate passes. Format: gate:arg"""
    results = []
    for ga in gate_args:
        name, arg = _parse_gate_arg(ga)
        fn = GATE_MAP.get(name)
        if fn is None:
            results.append((False, f"Unknown gate: {name}"))
            continue
        ok, msg = fn(arg) if arg else fn()
        results.append((ok, f"[{name}] {msg}"))
        if ok:
            return True, "\n".join(m for _, m in results)
    return False, "None of the gates passed:\n" + "\n".join(m for _, m in results)


# ── CLI ENTRY POINT ────────────────────────────────────────────────────────────

def _run_cli(argv: list[str]) -> int:
    """
    CLI usage: verify.py <gate> [args...]
    Returns 0 (pass) or 1 (fail).
    """
    if len(argv) < 2:
        print(__doc__)
        print("Available gates:", ", ".join(GATE_MAP.keys()) + ", all_of, any_of")
        return 1

    gate_name = argv[1]
    gate_args = argv[2:]

    if gate_name == "all_of":
        ok, msg = all_of(*gate_args)
    elif gate_name == "any_of":
        ok, msg = any_of(*gate_args)
    elif gate_name in GATE_MAP:
        fn = GATE_MAP[gate_name]
        if gate_args:
            ok, msg = fn(*gate_args)
        else:
            ok, msg = fn()
    else:
        print(f"Unknown gate: {gate_name!r}")
        print("Available gates:", ", ".join(GATE_MAP.keys()) + ", all_of, any_of")
        return 1

    status = "PASS" if ok else "FAIL"
    print(f"[{status}] {msg}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(_run_cli(sys.argv))
