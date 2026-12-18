"""file-brief.py - plain-language brief of a script before it is run. Static scan only; nothing is executed.
  python file-brief.py <file> [--review <path>] [--purpose "<one line>"] [--out <brief.md>]
Lists: size + sha256, network endpoints, services it starts/stops/restarts, paths it writes or deletes,
commands it runs, privilege use, and the lines behind each finding (so a reader can check them themselves)."""
import argparse, hashlib, re, sys
from pathlib import Path

PATTERNS = {
    "network (URLs / sockets)": r"https?://[^\s\"')]+|urlopen|socket\.|requests\.|curl\b|wget\b",
    "services started / stopped / restarted": r"systemctl[^\n]*?\b(start|stop|restart|enable|disable|daemon-reload)\b|systemd-run",
    "writes, moves or deletes files": r"\b(write_text|write_bytes|open\([^)]*['\"][wa]b?['\"]|os\.replace|shutil\.(move|copy\w*|rmtree)|os\.remove|unlink\(|rm -[rf]+|mv |cp |install -m|chmod|chown|mkdir)",
    "runs other programs": r"subprocess\.|os\.system|\bexec\b|bash -c|Popen",
    "privilege (sudo / root)": r"\bsudo\b|pkexec|\bsu -|/etc/",
    "touches keys or secrets": r"keys?\.env|api[_-]?key|token|password|secret",
}


def scan(text):
    lines = text.splitlines()
    out = {}
    for label, rx in PATTERNS.items():
        hits = [(i + 1, l.strip()[:140]) for i, l in enumerate(lines) if re.search(rx, l, re.I) and not l.strip().startswith("#")]
        out[label] = hits
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("file")
    ap.add_argument("--review", default="")
    ap.add_argument("--purpose", default="")
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    p = Path(a.file)
    data = p.read_bytes()
    text = data.decode("utf-8", errors="replace")
    res = scan(text)
    md = [f"# File brief: {p.name}", "",
          f"- size: {len(data)} bytes, {len(text.splitlines())} lines",
          f"- sha256: {hashlib.sha256(data).hexdigest()}",
          f"- purpose: {a.purpose or '(see card)'}",
          f"- security review: {a.review or '(none named)'}", "",
          "Static scan only (nothing was run). Each section lists how many lines matched and the first ones, with line numbers, so you can read them yourself.", ""]
    for label, hits in res.items():
        md.append(f"## {label}: {len(hits)} line(s)")
        for n, l in hits[:12]:
            md.append(f"- L{n}: `{l}`")
        if len(hits) > 12:
            md.append(f"- ... {len(hits) - 12} more")
        md.append("")
    out = "\n".join(md) + "\n"
    if a.out:
        Path(a.out).write_text(out, encoding="utf-8", newline="\n")
    sys.stdout.write(out if not a.out else f"brief written: {a.out} ({len(out)} chars)\n")


if __name__ == "__main__":
    main()
