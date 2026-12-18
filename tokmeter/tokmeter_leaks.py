"""tokmeter_leaks — leak + hook-health layer for tokmeter (Windows, 2026-09-30).

Why: one place to see where tokens leak, and which configured hooks never actually fire
(smoke-screen features).
An audit that motivated this (4,648 transcripts): session-summary-display injected ~46k
tokens into EVERY session start, handoff-selftest timed out 745/749 times, closing-gate 6/10,
budget-tripwire dumped the whole tokmeter summary into every prompt. None of it was visible
anywhere. These commands make it visible, from the transcripts themselves (source of truth):

  tokmeter hooks [days]   every CONFIGURED hook: fires / with-output / timeouts / errors / avg ms /
                          tokens injected. Configured-but-never-seen = the smoke-screen flag.
  tokmeter leaks [days]   where tokens go: per-hook injection, per-session startup context
                          (fixed overhead) trend, heaviest sessions, static overhead on disk.
  tokmeter live 5h=15@<iso> wk=36@<iso> [fable=0@<iso>]
                          record the app's REAL plan limits (from Claude's get_usage tool or the
                          app's usage card) into ratelimits.json, so `tokmeter` shows real %.
                          Goes stale after 30 min like the statusline feed — never guessed.
Read-only over transcripts; the only write is `live` (one small JSON).
"""
import glob, json, os, re, sys, time, collections

HOME = os.path.expanduser("~")
PROJ = os.path.join(HOME, ".claude", "projects")
SETTINGS = os.path.join(HOME, ".claude", "settings.json")


def _key(cmd):
    m = re.search(r"([\w.-]+\.(?:ps1|sh|py))\b", cmd or "")
    return m.group(1) if m else (cmd or "?")[:40]


HEARTBEAT = os.path.join(HOME, ".claude", "state", "hook-heartbeat.log")
# which gate wrote a "Stop hook feedback:" block, by the marker text each one emits
BLOCK_MARKERS = [("CONFIDENCE-CHECK", "confidence-check.py"), ("claim-verify", "claim-verify-stop.py"),
                 ("unverified status claim", "claim-verify-stop.py"), ("code-review", "code-review-gate.py")]


def _blocker(text):
    for mark, hook in BLOCK_MARKERS:
        if mark.lower() in text.lower():
            return hook
    return "unknown Stop gate"


def _heartbeats(days):
    """{hook: runs} from the heartbeat log each Windows hook appends to on EVERY run — the only
    proof a silent hook ran at all (transcripts record a hook only when it prints something)."""
    cut = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - days * 86400))
    out = collections.Counter()
    try:
        with open(HEARTBEAT, encoding="utf-8", errors="replace") as f:
            for ln in f:
                ts, _, name = ln.rstrip("\n").partition("\t")
                if name and ts >= cut:
                    out[name] += 1
    except FileNotFoundError:
        pass
    return out


def _recent_files(days):
    cut = time.time() - days * 86400
    return [p for p in glob.glob(os.path.join(PROJ, "**", "*.jsonl"), recursive=True)
            if os.path.getmtime(p) >= cut]


def _configured():
    """{key: (event, command)} for every hook command in settings.json (+ statusLine)."""
    out = {}
    try:
        s = json.load(open(SETTINGS, encoding="utf-8"))
    except Exception as e:
        print(f"tokmeter hooks: cannot read {SETTINGS}: {e!r}", file=sys.stderr)
        return out
    for ev, groups in (s.get("hooks") or {}).items():
        for g in groups or []:
            for h in g.get("hooks") or []:
                c = h.get("command", "")
                out.setdefault(_key(c), (ev, c))
    return out


def _scan(days):
    """One pass: hook records + per-session first-turn context + session totals."""
    H = collections.defaultdict(lambda: dict(runs=0, out=0, tmo=0, err=0, ms=0, chars=0, last=""))
    first_ctx = {}          # session file -> (date, tokens of context at first assistant turn)
    sess_tot = collections.Counter()
    sess_msgs = collections.Counter()
    feedback = collections.Counter()
    files = _recent_files(days)
    for p in files:
        sid = os.path.basename(p)[:-6]
        try:
            fh = open(p, encoding="utf-8", errors="replace")
        except OSError:
            continue
        with fh:
            for ln in fh:
                if '"attachment"' in ln and "hook" in ln:
                    try:
                        d = json.loads(ln)
                    except Exception:
                        continue
                    a = d.get("attachment") or {}
                    t = a.get("type", "")
                    if not t.startswith("hook"):
                        continue
                    k = _key(a.get("command") or a.get("hookName", "?"))
                    r = H[k]
                    body = a.get("stdout") or a.get("content") or ""
                    body = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
                    if t == "hook_success":
                        r["runs"] += 1
                        r["out"] += 1 if body.strip() else 0
                        r["err"] += 1 if str(a.get("exitCode", "0")) != "0" else 0
                    elif t == "hook_cancelled":
                        r["tmo"] += 1
                    elif t in ("hook_blocking_error", "hook_non_blocking_error"):
                        r["err"] += 1
                    else:
                        r["runs"] += 1
                    r["chars"] += len(body)
                    try:
                        r["ms"] += int(a.get("durationMs", 0))
                    except (TypeError, ValueError):
                        pass
                    r["last"] = max(r["last"], (d.get("timestamp") or "")[:16])
                    continue
                if '"isMeta":true' in ln and "hook feedback:" in ln:
                    try:
                        c = (json.loads(ln).get("message") or {}).get("content")
                    except Exception:
                        c = None
                    if isinstance(c, str) and re.match(r"(Stop|SubagentStop) hook feedback:", c):
                        feedback[_blocker(c)] += 1
                    continue
                if '"usage"' not in ln or '"assistant"' not in ln:
                    continue
                try:
                    d = json.loads(ln)
                except Exception:
                    continue
                m = d.get("message") or {}
                u = m.get("usage") or {}
                if m.get("role") != "assistant" or not u:
                    continue
                ctx = (u.get("input_tokens", 0) or 0) + (u.get("cache_creation_input_tokens", 0) or 0) \
                    + (u.get("cache_read_input_tokens", 0) or 0)
                if sid not in first_ctx and not d.get("isSidechain"):
                    first_ctx[sid] = ((d.get("timestamp") or "")[:10], ctx)
                sess_tot[sid] += ctx + (u.get("output_tokens", 0) or 0)
                sess_msgs[sid] += 1
    return files, H, first_ctx, sess_tot, sess_msgs, feedback


def _hook_rows(H, conf, hb, feedback):
    rows = []
    for k in sorted(set(H) | set(conf), key=lambda x: -(H[x]["runs"] + H[x]["tmo"] + hb[x]) if x in H else -hb[x]):
        r = H.get(k) or dict(runs=0, out=0, tmo=0, err=0, ms=0, chars=0, last="")
        n = r["runs"] + r["tmo"]
        flag = ""
        if k in conf and n == 0:
            if hb[k] and feedback.get(k):
                flag = f"ran {hb[k]}x, BLOCKED {feedback[k]}x (Stop gate working)"
            elif hb[k]:
                flag = f"ran {hb[k]}x silently (heartbeat) — alive; acts only on its trigger"
            elif conf[k][0] in ("PreCompact", "SubagentStop"):
                flag = "no trigger event in window (runs only on compaction / subagent end) — not a fault"
            else:
                flag = "⚠ NEVER RAN — configured, no heartbeat and no record (smoke screen)"
        elif n and r["tmo"] / n >= 0.2:
            flag = f"⚠ TIMES OUT {r['tmo']}/{n} — output never reaches the session"
        elif r["err"]:
            flag = f"⚠ {r['err']} error exits"
        elif n and r["ms"] / n > 5000:
            flag = f"⚠ slow ({r['ms'] // n} ms avg)"
        elif k not in conf and n:
            flag = "(fired in the window, no longer configured)"
        rows.append((k, conf.get(k, ("-",))[0], r, n, flag))
    return rows


def cmd_hooks(days=7):
    conf = _configured()
    files, H, *_rest, feedback = _scan(days)
    hb = _heartbeats(days)
    print(f"\n HOOK HEALTH — last {days}d · {len(files)} transcripts · {len(conf)} configured hooks")
    print(" (fires/w-out/tmo = transcript records, only when a hook PRINTS; ran = heartbeat, every run)\n")
    print(f" {'hook':26} {'event':17} {'ran':>5} {'fires':>5} {'w/out':>5} {'tmo':>4} {'err':>4} {'avg ms':>7} {'~tok in':>8}  flag")
    for k, ev, r, n, flag in _hook_rows(H, conf, hb, feedback):
        print(f" {k[:26]:26} {ev[:17]:17} {hb[k]:5} {r['runs']:5} {r['out']:5} {r['tmo']:4} {r['err']:4} "
              f"{(r['ms'] // n if n else 0):7} {r['chars'] // 4:8,}  {flag}")
    if feedback:
        print("\n Stop-gate blocks: " + ", ".join(f"{k} {v}x" for k, v in feedback.most_common()))
    print()


def cmd_leaks(days=7):
    conf = _configured()
    files, H, first_ctx, sess_tot, sess_msgs, _fb = _scan(days)
    print(f"\n TOKEN LEAKS — last {days}d · {len(files)} transcripts\n")
    print(" 1) HOOK INJECTION (text hooks push into context; it is then re-read every turn)")
    inj = sorted(((r["chars"] // 4, k, r["runs"] + r["tmo"]) for k, r in H.items() if r["chars"]), reverse=True)
    for tok, k, n in inj[:8]:
        print(f"    {k[:30]:30} ~{tok:>10,} tok over {n} fires  (~{tok // max(n, 1):,}/fire)")
    if not inj:
        print("    (no hook output recorded in the window)")
    print("\n 2) STARTUP CONTEXT per session (system prompt + tools + agents + skills + MCP + CLAUDE.md +")
    print("    SessionStart hooks) — the fixed cost EVERY session pays before any work")
    by_day = collections.defaultdict(list)
    for _sid, (day, ctx) in first_ctx.items():
        if day:
            by_day[day].append(ctx)
    for day in sorted(by_day)[-10:]:
        v = sorted(by_day[day])
        print(f"    {day}  sessions {len(v):3}  median {v[len(v) // 2]:>8,}  max {v[-1]:>8,}")
    print("\n 3) HEAVIEST SESSIONS (every turn re-reads the whole context → long chats multiply it)")
    for sid, tot in sess_tot.most_common(6):
        n = sess_msgs[sid]
        print(f"    {sid[:8]}  {tot:>14,} tok  {n:5} turns  ~{tot // max(n, 1):,}/turn")
    print("\n 4) STATIC OVERHEAD ON DISK (loaded into every session)")
    ag = os.path.join(HOME, ".claude", "agents")
    af = glob.glob(os.path.join(ag, "*.md"))
    dup = [f for f in af if f.endswith(".skill.md")]
    print(f"    agents dir: {len(af)} .md files, of which {len(dup)} are *.skill.md "
          f"(each registers as a SEPARATE agent in the roster)")
    cm = [os.path.join(HOME, ".claude", "CLAUDE.md")]
    cwd = os.getcwd()
    for c in (os.path.join(cwd, "CLAUDE.md"), os.path.join(cwd, ".claude", "CLAUDE.md")):
        if os.path.exists(c):
            cm.append(c)
    seen = {}
    for c in cm:
        try:
            txt = open(c, encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        body = txt.split("# Global CLAUDE.md", 1)[-1]
        note = " ← same body as " + seen[body] if body in seen else ""
        seen.setdefault(body, os.path.basename(os.path.dirname(c)) + "/CLAUDE.md")
        print(f"    {c}  ~{len(txt) // 4:,} tok{note}")
    print("\n    Live per-category numbers (agents / MCP tools / skills / messages) = the app's context card,")
    print("    or ask Claude to run get_usage. Record plan limits with: tokmeter live 5h=..@.. wk=..@..\n")


def cmd_live(args, ratelimits_file):
    """tokmeter live 5h=15@2026-09-30T12:10:00Z wk=36@2026-10-03T08:00:00Z [fable=0@...]"""
    names = {"5h": "five_hour", "wk": "seven_day", "fable": "seven_day_fable"}
    snap = {"source": "claude-app get_usage / usage card (recorded via `tokmeter live`)",
            "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    for a in args:
        m = re.fullmatch(r"(5h|wk|fable)=(\d+(?:\.\d+)?)(?:@(\S+))?", a)
        if not m:
            print(f"tokmeter live: bad arg {a!r} (want 5h=15@<iso> wk=36@<iso>)", file=sys.stderr)
            return 2
        snap[names[m.group(1)]] = {"used_percentage": float(m.group(2)), "resets_at": m.group(3)}
    if "five_hour" not in snap and "seven_day" not in snap:
        print("tokmeter live: need at least 5h=.. or wk=..", file=sys.stderr)
        return 2
    os.makedirs(os.path.dirname(ratelimits_file), exist_ok=True)
    tmp = ratelimits_file + f".tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(snap, f, indent=1)
    os.replace(tmp, ratelimits_file)
    print(f"recorded → {ratelimits_file} (valid 30 min): " +
          ", ".join(f"{k} {v['used_percentage']}%" for k, v in snap.items() if isinstance(v, dict)))
    return 0
