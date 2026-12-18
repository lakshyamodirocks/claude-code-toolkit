"""Skill doc-sync lint (born 2026-12-05 after README.md was left stale when remix-marketing was split into references/).
Mechanical check, run before any skill is zipped or handed over (pack_skill.ps1 calls it and refuses on FAIL):
  1. every file and folder in the skill (except notebooks data and caches) is named in README.md AND in SKILL.md;
  2. every relative path that README.md or SKILL.md names actually exists;
  3. README.md is not older than the newest other file (a structure change without a README touch is suspicious).
Exit 0 = PASS, 1 = FAIL (prints each finding).   python -I skill_lint.py <skill folder>
"""
import os, re, sys

SKIP_DIRS = {"__pycache__", ".git", ".structure"}   # .structure = structure_map.py's own model, not shipped
DATA_DIRS = {"notebooks"}      # contents are user data; the folder itself must still be named


def main(root):
    root = os.path.abspath(root)
    docs = {n: open(os.path.join(root, n), encoding="utf-8", errors="replace").read()
            for n in ("README.md", "SKILL.md") if os.path.exists(os.path.join(root, n))}
    bad = [f"missing {n}" for n in ("README.md", "SKILL.md") if n not in docs]
    items = []
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in SKIP_DIRS]
        rel = os.path.relpath(dp, root).replace("\\", "/")
        top = rel.split("/")[0]
        if rel != ".":
            items.append(rel + "/")
        if top in DATA_DIRS:
            continue
        for f in fns:
            p = (f if rel == "." else f"{rel}/{f}")
            if p not in ("README.md", "SKILL.md") and not f.endswith((".pyc", ".lock")):
                items.append(p)
    for name, text in docs.items():
        for it in items:
            if it.split("/")[0] in DATA_DIRS and it.count("/") > 1:
                continue
            base = it.rstrip("/")
            if base not in text and os.path.basename(base) not in text:
                bad.append(f"{name} does not mention {it}")
        for m in set(re.findall(r"`([\w\-./]+\.(?:md|py|json|jsonl|ps1|txt)|[\w\-]+/)`", text)):
            if "<" in m or m.startswith(("~", "/")):
                continue
            cand = [os.path.join(root, m)] + [os.path.join(dp, os.path.basename(m)) for dp, _, _ in os.walk(root)]
            if not any(os.path.exists(c) for c in cand):
                bad.append(f"{name} names `{m}` but it does not exist")
    if "README.md" in docs:
        newest = max((os.path.getmtime(os.path.join(dp, f)), os.path.join(dp, f)) for dp, dns, fns in os.walk(root)
                     for f in fns if os.path.basename(dp) not in DATA_DIRS | SKIP_DIRS and f != "README.md")
        if newest[0] - os.path.getmtime(os.path.join(root, "README.md")) > 60:
            bad.append(f"README.md is older than {os.path.relpath(newest[1], root)}: was the README updated for this change?")
    print("PASS" if not bad else "FAIL\n- " + "\n- ".join(bad))
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "."))
