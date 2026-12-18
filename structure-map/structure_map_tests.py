"""Hard test battery for structure_map.py: each case builds a fresh folder, maps it, makes a change, runs check and
compares the exit code (0 PASS / 1 FAIL) and, for FAILs, a phrase that must appear. Run: python -I structure_map_tests.py"""
import os, shutil, subprocess, sys, tempfile, time

TOOL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "structure_map.py")
README = "# Shop tools\nThis folder holds the small shop helpers that we use every day for billing and stock.\n" \
         "The helpers module computes totals and the report script prints the daily summary for the owner.\n"
HELPERS = '"""helpers: cart_total, apply_tax"""\n\n\ndef cart_total(items):\n    return sum(i["price"] for i in items)\n\n\n' \
          'def apply_tax(total, rate):\n    return total * (1 + rate)\n'
REPORT = 'from helpers import cart_total, apply_tax\n\n\ndef daily(items):\n    return apply_tax(cart_total(items), 0.18)\n'


def run(*a, cwd=None):
    r = subprocess.run([sys.executable, "-I", TOOL, *a], capture_output=True, text=True, encoding="utf-8", cwd=cwd)
    return r.returncode, r.stdout + r.stderr


def tree(base, files):
    for p, c in files.items():
        fp = os.path.join(base, p); os.makedirs(os.path.dirname(fp), exist_ok=True)
        open(fp, "wb" if isinstance(c, bytes) else "w", **({} if isinstance(c, bytes) else {"encoding": "utf-8", "newline": ""})).write(c)


def edit(base, p, old, new):
    fp = os.path.join(base, p); t = open(fp, encoding="utf-8", newline="").read()
    assert old in t, f"test setup: {old!r} not in {p}"
    open(fp, "w", encoding="utf-8", newline="").write(t.replace(old, new))


BASE = {"README.md": README, "helpers.py": HELPERS, "report.py": REPORT}
CASES = []


def case(name, expect, phrase=""):
    def deco(fn):
        CASES.append((name, expect, phrase, fn)); return fn
    return deco


@case("no model before change", 1, "no model")
def _(b): return "skipmap"

@case("new file, README untouched (today's mistake)", 1, "was not updated")
def _(b): tree(b, {"stock.py": "def stock_left(x):\n    return x\n"})

@case("new file + README updated", 0)
def _(b):
    tree(b, {"stock.py": "def stock_left(x):\n    return x\n"})
    edit(b, "README.md", "the owner.", "the owner. stock.py tracks what is left.")

@case("delete a file that README names", 1, "")
def _(b):
    edit(b, "README.md", "the owner.", "the owner. report.py is the entry.")
    run("map", b); os.remove(os.path.join(b, "report.py"))

@case("rename helpers.py, report still imports old name", 1, "")
def _(b): os.rename(os.path.join(b, "helpers.py"), os.path.join(b, "pricing.py"))

@case("signature change, caller in OTHER file untouched", 1, "still calls it")
def _(b): edit(b, "helpers.py", "def apply_tax(total, rate):", "def apply_tax(total, rate, region):")

@case("signature change + caller file updated + README acked", 0)
def _(b):
    edit(b, "helpers.py", "def apply_tax(total, rate):", "def apply_tax(total, rate, region):")
    edit(b, "report.py", "apply_tax(cart_total(items), 0.18)", "apply_tax(cart_total(items), 0.18, 'IN')")
    run("ack", b, "README.md", "--reason", "README does not describe tax arguments")

@case("ack is one-shot: next change needs a new update/ack", 1, "")
def _(b):
    edit(b, "helpers.py", "return total * (1 + rate)", "return round(total * (1 + rate), 2)")
    run("ack", b, "README.md", "--reason", "rounding only"); run("check", b)
    edit(b, "helpers.py", "return sum(i[\"price\"] for i in items)", "return sum(i[\"price\"] * i.get(\"qty\", 1) for i in items)")

@case("new camelCase function in snake_case file", 1, "names things snake")
def _(b):
    edit(b, "helpers.py", "def apply_tax", "def stockLeft(x):\n    return x\n\n\ndef apply_tax")
    edit(b, "README.md", "the owner.", "the owner (stock too).")

@case("header list misses new function", 1, "header lists")
def _(b):
    edit(b, "helpers.py", '"""helpers: cart_total, apply_tax"""', '"""helpers: cart_total, apply_tax, discount"""')
    run("ack", b, "README.md", "--reason", "x"); run("check", b)
    edit(b, "helpers.py", "def apply_tax", "def coupon(t):\n    return t\n\n\ndef apply_tax")
    run("ack", b, "README.md", "--reason", "internal helper")

@case("indent changed 4 -> tabs", 1, "indent changed")
def _(b):
    t = open(os.path.join(b, "helpers.py"), encoding="utf-8").read().replace("    ", "\t")
    open(os.path.join(b, "helpers.py"), "w", encoding="utf-8", newline="").write(t)
    run("ack", b, "README.md", "--reason", "x")

@case("line endings LF -> CRLF", 1, "eol changed")
def _(b):
    t = open(os.path.join(b, "helpers.py"), encoding="utf-8", newline="").read().replace("\n", "\r\n")
    open(os.path.join(b, "helpers.py"), "w", encoding="utf-8", newline="").write(t)
    run("ack", b, "README.md", "--reason", "x")

@case("data file content change only", 0)
def _(b):
    tree(b, {"sales.jsonl": "".join('{"d":%d,"v":%d}\n' % (i, i) for i in range(6))}); run("ack", b, "README.md", "--reason", "x")
    run("check", b); tree(b, {"sales.jsonl": "".join('{"d":%d,"v":%d}\n' % (i, i * 2) for i in range(6))})

@case("binary file change only", 0)
def _(b):
    tree(b, {"logo.png": b"\x89PNG\x00\x01"}); run("ack", b, "README.md", "--reason", "x"); run("check", b)
    tree(b, {"logo.png": b"\x89PNG\x00\x02\x03"})

@case("nested folder: change sub/x.py, only sub/README needed", 0)
def _(b):
    tree(b, {"sub/README.md": "# Sub tools\nThis sub folder keeps the export helpers that write the monthly files for the accountant.\n",
             "sub/export.py": "def export_month(m):\n    return m\n"})
    edit(b, "README.md", "the owner.", "the owner. The sub folder has exports."); run("check", b)
    edit(b, "sub/export.py", "return m", "return str(m)")
    edit(b, "sub/README.md", "accountant.", "accountant, as text.")

@case("code-written summary is an artifact, README still required", 1, "README.md")
def _(b):
    tree(b, {"summary.md": "This summary file is written every evening by the report script for the shop owner.\n",
             "report.py": REPORT + '\n\ndef save(t):\n    open("summary.md", "w").write(t)\n'})
    run("ack", b, "README.md", "--reason", "x"); run("check", b)
    edit(b, "report.py", "0.18)", "0.12)")

@case("artifact case passes once README is updated (summary.md not demanded)", 0)
def _(b):
    tree(b, {"summary.md": "This summary file is written every evening by the report script for the shop owner.\n",
             "report.py": REPORT + '\n\ndef save(t):\n    open("summary.md", "w").write(t)\n'})
    run("ack", b, "README.md", "--reason", "x"); run("check", b)
    edit(b, "report.py", "0.18)", "0.12)"); edit(b, "README.md", "the owner.", "the owner at 12% tax.")

@case("map --ignore is remembered by check", 0)
def _(b):
    shutil.rmtree(os.path.join(b, ".structure"), ignore_errors=True)
    run("map", b, "--ignore", "scratch")
    tree(b, {"scratch/tmp.py": "def t(x):\n    return x\n"})

@case("deeply nested 4-space file is not misread as 8-space", 0)
def _(b):
    # before: more 8-space lines than 4-space lines; the change adds many 4-space lines (a naive "most used width"
    # reads 8 before and 4 after and cries "indent changed")
    deep = "def walk(rows):\n    for r in rows:\n" + "".join(f"        v{i} = r\n" for i in range(6)) + "    return rows\n"
    tree(b, {"deep.py": deep}); run("ack", b, "README.md", "--reason", "x"); run("check", b)
    edit(b, "deep.py", "    return rows\n", "    return rows\n\n\ndef count(rows):\n" +
         "".join(f"    n{i} = len(rows)\n" for i in range(8)) + "    return n0\n")
    run("ack", b, "README.md", "--reason", "x")

@case("new _private helper is not demanded in the header list", 0)
def _(b):
    edit(b, "helpers.py", "def apply_tax", "def _round2(t):\n    return round(t, 2)\n\n\ndef apply_tax")
    run("ack", b, "README.md", "--reason", "internal helper")

@case("Hindi file name and content, no crash", 1, "was not updated")
def _(b): tree(b, {"हिसाब.py": "def jod(a, b):\n    # जोड़\n    return a + b\n"})


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ok = 0
    for name, expect, phrase, fn in CASES:
        b = tempfile.mkdtemp(prefix="smt-")
        try:
            tree(b, BASE)
            r = fn(b) if False else None
            if fn.__code__.co_consts and "skipmap" in fn.__code__.co_consts:
                code, out = run("check", b)
            else:
                run("map", b); fn(b); code, out = run("check", b)
            good = code == expect and (expect == 0 or phrase in out)
            ok += good
            print(f"{'OK  ' if good else 'BAD '} {name}: exit {code} (want {expect})" + ("" if good else "\n     " + out.strip().replace("\n", "\n     ")))
        finally:
            shutil.rmtree(b, ignore_errors=True)
    print(f"\n{ok}/{len(CASES)} cases behave as expected")
    return 0 if ok == len(CASES) else 1


if __name__ == "__main__":
    sys.exit(main())
