"""Structure model for changing ANY existing work: a skill, a codebase, a document set, configs, a vault folder.
(Principle: before changing someone else's work, build a model of its structure, keep the model updated,
and follow that structure when editing - for any kind of task, without task-specific rules.)

Workflow, every time:
  1. MAP     python -I structure_map.py map    <folder> [--ignore a,b]   -> <folder>/.structure/STRUCTURE.md + model.json
  2. PLAN    python -I structure_map.py impact <folder> <path> [path..]   -> what must change in the SAME step
  3. CHANGE  edit, following that list
  4. CHECK   python -I structure_map.py check  <folder>                   -> PASS refreshes the model; FAIL lists gaps
     ACK     python -I structure_map.py ack <folder> <doc> --reason "..." -> a doc was READ and truly needs no edit
             for this change (the reason is kept until the next PASS); every describing doc is updated or acked.
Exit code: 0 PASS, 1 FAIL, 2 usage.

No names or file types are hard-coded as special. Every relation is DERIVED from the content:
  - REFERENCE: file B refers to file A when B's text contains A's relative path, its file name, or its stem as a
    whole word (stems of 4+ characters: catches imports, includes, links, mentions). B must be reviewed when A changes.
  - FOLDER DOC: a prose file (most lines are sentences, not code or data) describes the folder it sits in and every
    folder below it. When anything under that folder is added, removed or changed, that doc must be reviewed.
  - LISTER: a prose file that names 3+ files of the tree lists the structure; a new or removed file must be reflected.
  - ARTIFACT: a prose file whose exact name is in a string literal of a code file (a report the code writes, a schema
    it loads, a generated index) belongs to that code: it is not a describing doc, and its content may change freely.
  - DATA: files whose content is records (jsonl/csv-like lines, logs) or larger than 2 MB, and anything not text, are
    mapped but their content changes never require doc updates (adding or removing one still does).
  - INSIDE A FILE (any code, app or program file; also works when <folder> is a single file): its units (functions,
    classes, methods, arrow functions, headings), who calls whom inside the file, a header that lists units, and its
    own style (indent, naming, quotes, line length, line endings). CHECK fails when a unit's signature changes or a
    unit is removed and a caller was not updated, when the header list misses a new unit or keeps a removed one, and
    when the change breaks the file's own style (indent, line endings, naming of new units). `ack <folder> <file>`
    waives the inside checks for one change, with a reason.
Ignored: version-control, cache and environment folders (detected by name patterns), the tool's own .structure/,
plus patterns in <folder>/.structureignore and --ignore.
"""
import fnmatch, hashlib, json, os, re, sys

DEFAULT_IGNORE = [".git", ".hg", ".svn", "__pycache__", "node_modules", ".venv", "venv", ".mypy_cache", ".pytest_cache",
                  ".idea", ".vscode", ".structure", "*.pyc", "*.lock", "Thumbs.db", ".DS_Store"]
BIG = 2_000_000


def ignores(root, extra):
    pats = list(DEFAULT_IGNORE) + [p for p in extra if p]
    f = os.path.join(root, ".structureignore")
    if os.path.exists(f):
        pats += [l.strip() for l in open(f, encoding="utf-8", errors="replace") if l.strip() and not l.startswith("#")]
    return pats


def skipped(rel, pats):
    parts = rel.split("/")
    return any(fnmatch.fnmatch(p, pat) for p in parts for pat in pats) or any(fnmatch.fnmatch(rel, pat) for pat in pats)


def walk(root, pats):
    out = []
    for dp, dns, fns in os.walk(root):
        reld = os.path.relpath(dp, root).replace("\\", "/")
        dns[:] = [d for d in dns if not skipped((d if reld == "." else f"{reld}/{d}"), pats)]
        for f in fns:
            rel = f if reld == "." else f"{reld}/{f}"
            if not skipped(rel, pats):
                out.append(rel)
    return sorted(out)


def text_of(path):
    try:
        if os.path.getsize(path) > BIG:
            return None
        raw = open(path, "rb").read()
        if b"\x00" in raw[:4096]:
            return None
        return raw.decode("utf-8", errors="replace")
    except OSError:
        return None


def kind(text):
    """prose | code | data | binary, from the content only."""
    if text is None:
        return "binary"
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    if not lines:
        return "data"
    # real program structure wins over everything below (a script holding a big table of rows is still a script)
    unfenced0 = re.sub(r"(?ms)^\s*```.*?^\s*```", "", text)
    ul0 = [l.strip() for l in unfenced0.splitlines() if l.strip()]
    if sum(1 for l in ul0 if re.match(r"(def|class|import|function|func|fn|#include|package)\b|from\s+\S+\s+import\b", l)) >= 2:
        return "code"
    try:
        json.loads(text); return "data"   # a whole JSON document is data/config, never a describing doc
    except ValueError:
        pass
    rec = sum(1 for l in lines if (l[:1] in "{[" and l[-1:] in "}]") or l.count(",") >= 3 or l.count("\t") >= 2)
    stamped = sum(1 for l in lines if re.match(r"^\[?\d{2,4}[-/.]\d{2}([-/.]\d{2,4})?[ T]\d{1,2}:\d{2}", l))
    if (rec + stamped) / len(lines) > 0.6 and len(lines) > 3:
        return "data"   # records or a time-stamped log
    code_re = re.compile(r"[{}]\s*$|=>|^(def|class|import|from|function|const|let|var|param|return|elif|try|except|"
                         r"catch|switch|public|private|#include|using|package)\b|^\$?[\w.\[\]\"']+\s*[+\-*/]?=\s*\S|^@\w+\(?")
    words = lambda l: re.findall(r"[^\W\d_]{2,}", l)
    # code examples inside a doc's ``` fences do not make the doc code
    unfenced = re.sub(r"(?ms)^\s*```.*?^\s*```", "", text)
    ul = [l.strip() for l in unfenced.splitlines() if l.strip()] or lines
    code = sum(1 for l in ul if code_re.search(l))
    prose = sum(1 for l in ul if len(words(l)) >= 5 and len("".join(words(l))) / max(1, len(l)) > 0.55)
    # a program that carries many sentences (tables of rows, long messages) is still a program when it has real
    # structure: 2+ definition/import lines outside fences and at least 15% code lines
    strong = sum(1 for l in ul if re.match(r"(def|class|import|function|func|fn|#include|package)\b|from\s+\S+\s+import\b", l))
    if strong >= 2 and code / len(ul) >= 0.15:
        return "code"
    return "prose" if prose / len(ul) >= 0.35 and code / len(ul) < 0.3 else "code"


def refers(text, rel):
    base, stem = os.path.basename(rel), os.path.splitext(os.path.basename(rel))[0]
    if rel in text or base in text:
        return True
    return len(stem) >= 4 and re.search(r"(?<![\w-])" + re.escape(stem) + r"(?![\w-])", text) is not None


def nearest_docs(d, prose):
    """Prose docs of the closest folder at or above d that has any (a root README does not own every nested change)."""
    while True:
        here = sorted(g for g in prose if os.path.dirname(g) == d)
        if here or not d:
            return here
        d = os.path.dirname(d)


def build(root, pats):
    fs = walk(root, pats)
    texts = {f: text_of(os.path.join(root, f)) for f in fs}
    kinds = {f: kind(texts[f]) for f in fs}
    # a prose file whose exact name sits in a string literal of a code file is that code's INPUT or OUTPUT (a written
    # report, a schema it loads, a generated index), not a doc that describes the code
    code_txt = "\n".join(texts[g] for g in fs if kinds[g] == "code" and texts[g])
    for f in fs:
        if kinds[f] == "prose" and re.search(r"[\"'][^\"'\n]*(?<![\w.-])" + re.escape(os.path.basename(f)) + r"[\"']", code_txt):
            kinds[f] = "artifact"
    prose = [f for f in fs if kinds[f] == "prose"]
    # token index, built once: word -> files whose text has it (whole-word stems), names with dots/dashes too
    idx = {}
    for g in fs:
        if texts[g] and kinds[g] != "data":
            for w in set(re.findall(r"[\w$]+(?:[.\-][\w$]+)*", texts[g])) | set(re.findall(r"[\w$]+", texts[g])):
                idx.setdefault(w, set()).add(g)
    model = {"files": {}, "listers": []}
    for f in fs:
        d = os.path.dirname(f)
        base, stem = os.path.basename(f), os.path.splitext(os.path.basename(f))[0]
        cand = idx.get(base, set()) | (idx.get(stem, set()) if len(stem) >= 4 else set())
        cand |= {g for g in idx.get(f.split("/")[-1], set())}
        refs = sorted(g for g in cand if g != f and refers(texts[g], f))
        fdocs = nearest_docs(d, [g for g in prose if g != f])
        first = next((l.strip().strip("#\"'/*-<>! ").strip() for l in (texts[f] or "").splitlines()
                      if len(l.strip().strip("#\"'/*-<>! ")) > 8 and not l.strip().startswith("---")), "")
        model["files"][f] = {"sha": hashlib.sha256(open(os.path.join(root, f), "rb").read()).hexdigest()[:16],
                             "kind": kinds[f], "role": first[:110] or f"({kinds[f]})",
                             "referenced_by": refs, "folder_docs": fdocs}
        if kinds[f] == "code":
            model["files"][f]["inner"] = file_model(os.path.join(root, f))
    model["listers"] = sorted(g for g in prose if sum(g in v["referenced_by"] for v in model["files"].values()) >= 3)
    return model


def save(root, m):
    d = os.path.join(root, ".structure"); os.makedirs(d, exist_ok=True)
    json.dump(m, open(os.path.join(d, "model.json"), "w", encoding="utf-8"), indent=1)
    L = ["# Structure model (structure_map.py; refreshed by `map` or a passing `check`)", "",
         f"Listers (prose files that list the structure): {', '.join(m['listers']) or '-'}", "",
         "| file | kind | role | referenced by | folder docs |", "|---|---|---|---|---|"]
    L += [f"| {f} | {v['kind']} | {v['role']} | {', '.join(v['referenced_by']) or '-'} | {', '.join(v['folder_docs']) or '-'} |"
          for f, v in m["files"].items()]
    for f, v in m["files"].items():
        if v.get("inner"):
            c = v["inner"]["conventions"]
            L += ["", f"## Inside {f}", f"Style to keep: indent {c['indent']}, naming {c['naming']}, quotes {c['quotes']}, "
                  f"line length up to ~{c['line_p99']}, line endings {c['eol']}."
                  + (f" Header lists: {', '.join(v['inner']['header_lists'])}." if v['inner']['header_lists'] else "")]
            L += [f"- {u['name']} (lines {u['start']}-{u['end']}) called by: {', '.join(u['callers']) or '-'}" for u in v["inner"]["units"]]
    open(os.path.join(d, "STRUCTURE.md"), "w", encoding="utf-8").write("\n".join(L) + "\n")


def load(root):
    p = os.path.join(root, ".structure", "model.json")
    return json.load(open(p, encoding="utf-8")) if os.path.exists(p) else None


def must_review(m, f, new_file=False):
    v = m["files"].get(f)
    if v:
        return set(v["referenced_by"]) | set(v["folder_docs"])
    d = os.path.dirname(f)   # a file that does not exist yet: its nearest folder docs and the listers
    return set(nearest_docs(d, [g for g, gv in m["files"].items() if gv["kind"] == "prose"])) | set(m["listers"])


def cmd_map(root, pats):
    m = build(root, pats)
    m["ignore"] = [p for p in pats if p not in DEFAULT_IGNORE]   # check reuses the same ignore list
    save(root, m)
    print(f"mapped {len(m['files'])} files, {len(m['listers'])} listers -> {os.path.join(root, '.structure', 'STRUCTURE.md')}")
    return 0


def cmd_impact(root, targets):
    m = load(root)
    if not m:
        print("no model: run `map` first"); return 1
    t = {x.replace("\\", "/") for x in targets}
    need = set().union(*(must_review(m, x) for x in t)) - t
    print("Review and update in the SAME change:\n- " + "\n- ".join(sorted(need)) if need else "nothing describes or uses these files")
    return 0


def cmd_check(root, pats):
    old = load(root)
    if not old:
        print("FAIL: no model. Run `map` BEFORE changing anything."); return 1
    pats = list(dict.fromkeys(pats + old.get("ignore", [])))
    new = build(root, pats)
    new["ignore"] = [p for p in pats if p not in DEFAULT_IGNORE]
    # a file that is ignored now was not removed: drop it from the old model too
    of, nf = {f: v for f, v in old["files"].items() if not skipped(f, pats)}, new["files"]
    changed = {f for f in nf if f in of and nf[f]["sha"] != of[f]["sha"]}
    added, removed = set(nf) - set(of), set(of) - set(nf)
    touched = changed | added
    ackf = os.path.join(root, ".structure", "acks.json")
    acks = set(json.load(open(ackf, encoding="utf-8"))) if os.path.exists(ackf) else set()
    bad = []
    for f in sorted(changed):
        if of[f]["kind"] in ("data", "binary", "artifact") or nf[f]["kind"] == "artifact":
            continue   # content of records/binaries/code-written files changes without doc changes
        # a changed doc only pulls in docs that explicitly refer to it; a changed code/config file also pulls in the
        # prose docs of its folder (they describe what it does)
        if of[f].get("inner") and f not in acks:
            inner_bad, _, broken = check_file(os.path.join(root, f), of[f]["inner"])
            bad += inner_bad
            for g in of[f]["referenced_by"]:   # callers in OTHER files of a changed signature / removed unit
                if g in nf and g not in touched and g not in acks and nf[g]["kind"] == "code":
                    gt = text_of(os.path.join(root, g)) or ""
                    for n in sorted(broken):
                        if re.search(r"(?<![\w$])" + re.escape(n) + r"\s*\(", gt):
                            bad.append(f"{f}: {n} changed signature or was removed, but {g} still calls it and was not updated")
        need = set(of[f]["referenced_by"]) | (set() if of[f]["kind"] == "prose" else set(of[f]["folder_docs"]))
        for d in sorted(need):
            if d in nf and d not in touched and d not in acks and nf[d]["kind"] == "prose":
                bad.append(f"{f} changed, but {d} (describes it) was not reviewed/updated")
    for f in sorted(added | removed):
        what = "added" if f in added else "removed"
        docs = {d for d in must_review(old, f) if d in nf} if f in added else set(of[f]["folder_docs"]) | set(of[f]["referenced_by"])
        docs = {d for d in docs if d in nf and nf[d]["kind"] == "prose"}
        for d in sorted(docs - touched - acks):
            bad.append(f"{what} {f}, but {d} (describes its folder) was not updated")
        if f in removed:
            for d in docs:
                if refers(text_of(os.path.join(root, d)) or "", f):
                    bad.append(f"{d} still refers to removed {f}")
    print(f"changed {len(changed)}, added {len(added)}, removed {len(removed)}")
    if bad:
        print("FAIL\n- " + "\n- ".join(bad)); return 1
    save(root, new)
    if os.path.exists(ackf):
        os.remove(ackf)   # acks hold for one change only
    print("PASS (model refreshed)"); return 0


# ---------------- INSIDE ONE FILE: units, callers, conventions (code, app, program, document) ----------------
UNIT_RE = re.compile(
    r"^(?P<ind>[ \t]*)(?:"
    r"(?:async\s+)?def\s+(?P<py>\w+)|class\s+(?P<cls>\w+)|"                                  # Python
    r"(?:export\s+)?(?:async\s+)?function\s*\*?\s*(?P<js>[\w$]+)|"                              # JS/TS/PowerShell function
    r"(?:export\s+)?(?:const|let|var)\s+(?P<arrow>[\w$]+)\s*=\s*(?:async\s*)?(?:\([^)]*\)|\w+)\s*=>|"  # JS arrow
    r"func\s+(?:\([^)]*\)\s*)?(?P<go>\w+)|fn\s+(?P<rs>\w+)|sub\s+(?P<pl>\w+)|"                 # Go, Rust, Perl/VB
    r"(?:public|private|protected|internal)\s+(?:static\s+|final\s+|override\s+|virtual\s+|async\s+)*"
    r"[\w<>\[\],]+\s+(?P<java>\w+)\s*\("                                                         # Java/C#/Kotlin method
    r")", re.M)
HEAD_RE = re.compile(r"^(?P<ind>)(?P<hd>#{1,6})\s+(?P<md>\S.*)")                                 # prose headings


def units(text, prose=False):
    """List of (name, start_line, end_line, signature_line) from the content; the language is not declared.
    Code files: functions/classes/methods. Prose files: headings (sections)."""
    lines = text.splitlines()
    found = []
    for i, l in enumerate(lines):
        m = (HEAD_RE if prose else UNIT_RE).match(l)
        if m:
            name = next(v for k, v in m.groupdict().items() if v and k not in ("ind", "hd"))
            found.append([name.strip(), i, len(m.group("ind").expandtabs(4)), l.strip()])
    out = []
    for j, (name, start, ind, sig) in enumerate(found):
        end = len(lines)
        for name2, s2, ind2, _ in found[j + 1:]:
            if ind2 <= ind:
                end = s2; break
        out.append({"name": name, "start": start + 1, "end": end, "sig": sig,
                    "sha": hashlib.sha256("\n".join(lines[start:end]).encode()).hexdigest()[:12]})
    return out


def name_style(n):
    """snake | Pascal | camel | lower | const (ALL_CAPS or a single letter: constants, not a naming style)."""
    if n.isupper() or len(n.strip("_")) <= 1:
        return "const"
    return "snake" if "_" in n.strip("_") else ("Pascal" if n[:1].isupper() else ("camel" if re.search(r"[a-z][A-Z]", n) else "lower"))


def conventions(text):
    lines = text.splitlines()
    ind = [re.match(r"^[ \t]+", l).group(0) for l in lines if re.match(r"^[ \t]+\S", l)]
    tabs = sum(1 for x in ind if "\t" in x)
    # the indent STEP = the most common increase from one indented level to the next (deeply nested code has more
    # 8-space lines than 4-space ones, so "most used width" would misread a 4-space file as 8)
    prev, ups = 0, []
    for l in lines:
        m = re.match(r"^( *)\S", l)
        if not m or l.lstrip().startswith(("#", "//", "*")):
            continue
        w = len(m.group(1))
        if 0 < w - prev <= 8:
            ups.append(w - prev)
        prev = w
    step = max(set(ups), key=ups.count) if ups else 0
    names = [m.group(1) for m in re.finditer(r"(?:def|function|func|fn|sub)\s+([A-Za-z_][\w$]*)", text)]
    style = name_style
    styles = {}
    for n in names:
        styles[style(n)] = styles.get(style(n), 0) + 1
    lens = sorted(len(l) for l in lines) or [0]
    sq, dq = text.count("'"), text.count('"')
    return {"indent": "tabs" if tabs > len(ind) / 2 else f"{step or 4} spaces",
            "naming": max(styles, key=styles.get) if styles else "-",
            "line_p99": lens[int(len(lens) * 0.99) - 1] if len(lens) > 1 else lens[0],
            "quotes": "single" if sq > dq * 1.5 else ("double" if dq > sq * 1.5 else "mixed"),
            "eol": "CRLF" if "\r\n" in text else "LF"}


def file_model(path):
    raw = open(path, "rb").read()
    text = raw.decode("utf-8", errors="replace")
    us = units(text)
    body = lambda v: "\n".join(text.splitlines()[v["start"]:v["end"]])   # body without its own signature line
    for u in us:   # callers inside the file: units whose body CALLS it (name followed by "(") or passes it by name
        call = re.compile(r"(?<![\w$.])" + re.escape(u["name"]) + r"\s*\(|[\[{,=:]\s*" + re.escape(u["name"]) + r"\s*[,\]}\)]")
        u["callers"] = sorted({v["name"] for v in us if v is not u and v["name"] != u["name"] and call.search(body(v))})
    first = us[0]["start"] - 1 if us else 40
    head = "\n".join(text.splitlines()[:min(first, 40)])   # the header = everything above the first unit
    listed = [u["name"] for u in us if re.search(r"(?<![\w$])" + re.escape(u["name"]) + r"(?![\w$])", head)]
    c = conventions(text); c["eol"] = "CRLF" if b"\r\n" in raw else "LF"
    # a header that names 2+ of the file's units (or all of them) is a list the author keeps
    return {"units": us, "header_lists": listed if (len(listed) >= 2 or (us and len(listed) == len(us))) else [], "conventions": c}


def check_file(path, old):
    """Inside-file check against the model taken before the change."""
    new = file_model(path)
    ou, nu = {u["name"]: u for u in old["units"]}, {u["name"]: u for u in new["units"]}
    changed = {n for n in nu if n in ou and nu[n]["sha"] != ou[n]["sha"]}
    sig_changed = {n for n in changed if nu[n]["sig"] != ou[n]["sig"]}
    added, removed = set(nu) - set(ou), set(ou) - set(nu)
    bad = []
    for n in sorted(sig_changed | removed):
        for c in ou[n].get("callers", []):
            if c in nu and c not in changed and c not in added:
                bad.append(f"{os.path.basename(path)}: {n} {'signature changed' if n in nu else 'removed'}, caller {c} not updated")
    if old["header_lists"] and (added or removed):
        first = new["units"][0]["start"] - 1 if new["units"] else 40
        hdr_new = "\n".join(open(path, encoding="utf-8", errors="replace").read().splitlines()[:min(first, 40)])
        # a helper nested inside another function is private to it; headers list a file's own units, not those
        inner = {u["name"] for u in new["units"] for o in new["units"] if o is not u and o["start"] < u["start"]
                 and u["end"] <= o["end"] and not o["sig"].lstrip().startswith("class")}
        for n in sorted(added - inner):
            if n.startswith("_"):   # a _private helper is not part of the file's listed surface
                continue
            if not re.search(r"(?<![\w$])" + re.escape(n) + r"(?![\w$])", hdr_new):
                bad.append(f"{os.path.basename(path)}: header lists its units ({', '.join(old['header_lists'][:4])}...) but not new {n}")
        for n in sorted(removed):
            if re.search(r"(?<![\w$])" + re.escape(n) + r"(?![\w$])", hdr_new):
                bad.append(f"{os.path.basename(path)}: header still lists removed {n}")
    oc, nc = old["conventions"], new["conventions"]
    for k in ("indent", "eol"):
        if oc[k] != nc[k]:
            bad.append(f"{os.path.basename(path)}: {k} changed from {oc[k]} to {nc[k]} (keep the file's own style)")
    for n in sorted(added):
        s = name_style(n)
        if oc["naming"] not in ("-", "lower") and s not in ("lower", "const", oc["naming"]) and not nu[n]["sig"].lstrip().startswith(("class", "#")):
            bad.append(f"{os.path.basename(path)}: new {n} is {s}, the file names things {oc['naming']}")
    return bad, new, sig_changed | removed


def cmd_ack(root, doc, reason):
    """A describing doc was READ and needs no edit for this change: record it with a reason (cleared by the next PASS)."""
    if not reason.strip():
        print("ack needs --reason"); return 2
    d = os.path.join(root, ".structure"); os.makedirs(d, exist_ok=True)
    f = os.path.join(d, "acks.json")
    a = json.load(open(f, encoding="utf-8")) if os.path.exists(f) else {}
    a[doc.replace("\\", "/")] = reason
    json.dump(a, open(f, "w", encoding="utf-8"), indent=1)
    print(f"ack {doc}: {reason}"); return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    a = sys.argv[1:]
    extra = []
    if "--ignore" in a:
        i = a.index("--ignore"); extra = a[i + 1].split(","); del a[i:i + 2]
    reason = ""
    if "--reason" in a:
        i = a.index("--reason"); reason = a[i + 1]; del a[i:i + 2]
    if len(a) < 2 or a[0] not in ("map", "impact", "check", "ack"):
        print(__doc__); sys.exit(2)
    root = os.path.abspath(a[1])
    if os.path.isfile(root):   # a single code file, app file or document: model it inside its folder, alone
        only = os.path.basename(root); root = os.path.dirname(root)
        extra = extra + [p for p in os.listdir(root) if p != only and p != ".structure"]
    pats = ignores(root, extra)
    sys.exit({"map": lambda: cmd_map(root, pats), "impact": lambda: cmd_impact(root, a[2:]),
              "check": lambda: cmd_check(root, pats),
              "ack": lambda: cmd_ack(root, a[2] if len(a) > 2 else "", reason)}[a[0]]())
