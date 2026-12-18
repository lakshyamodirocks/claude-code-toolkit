#!/usr/bin/env python3
"""tokmeter — local token meter / auditor / tracker for Claude Code.

Reads ~/.claude/projects/**/*.jsonl transcripts (exact per-message usage that
Claude Code already writes to disk). 100% offline: zero API calls, zero tokens.
Incremental: caches per-file offsets, re-reads only appended bytes.

Commands:
  tokmeter            summary: current 5h-block bar, weekly, today, month tokens
  tokmeter watch      live dashboard (refresh every 15s; Ctrl-C to exit)
  tokmeter sessions   per-session list (time, model, tokens, snippet)
  tokmeter models     per-model totals
  tokmeter days       per-day totals (last 21 days)
  tokmeter audit      token hot-spots: top sessions, cache efficiency, advice

We are on a Claude SUBSCRIPTION, not the API — this tool shows TOKEN COUNTS
ONLY, never dollars (subscription usage is not metered spend).

Limits: the 5h/weekly bars use the REAL live rate-limit percentage from Claude
Code's own statusLine payload (~/.local/state/claude-ctx/ratelimits.json,
unified snapshot written by ~/.claude/statusline.sh — see memory node
statusline-ratelimit-source) when that data is fresh. The legacy single-value
files (weekly.pct / five_hour.pct) are read only as a transition-period
fallback if ratelimits.json is absent/stale. An explicit
~/.config/tokmeter/config.json override (block_limit_tokens /
weekly_limit_tokens) takes priority if you've set real numbers yourself.
Otherwise the bar says plainly "no live limit — showing raw tokens" — it never
silently substitutes your own historical peak and implies that's a cap.
"""
# Windows port 2026-09-30 (Claude): fcntl->msvcrt lock, CTX_STATE_DIR->~/.claude/state/claude-ctx, text files opened UTF-8. Logic unchanged.
try:
    import fcntl  # Linux
except ImportError:  # Windows port 2026-09-30
    fcntl = None
    import msvcrt
import hashlib
import json, os, sys, time, glob

HOME = os.path.expanduser("~")
PROJ = os.path.join(HOME, ".claude", "projects")
CACHE_DIR = os.path.join(HOME, ".cache", "tokmeter")
STATE = os.path.join(CACHE_DIR, "state.json")
LOCK_FILE = os.path.join(CACHE_DIR, "state.lock")
CONF_DIR = os.path.join(HOME, ".config", "tokmeter")
CONF = os.path.join(CONF_DIR, "config.json")
# Optional: set TOKMETER_TRACK_CWD=<substring> to break out usage of sessions whose cwd contains it.
TRACK_CWD = os.environ.get("TOKMETER_TRACK_CWD", "").lower()

# Real-limit source: Claude Code's own statusLine payload, persisted by
# ~/.claude/statusline.sh. As of R4 (2026-08-17) statusline.sh writes the FULL
# seven_day+five_hour snapshot to ratelimits.json on every render — confirmed
# live (real % observed in the file, not just synthetic-test data). The old
# single-value weekly.pct/five_hour.pct files stay as a transition-period
# fallback only (see read_ratelimits()/read_live_pct() below).
CTX_STATE_DIR = os.path.join(HOME, ".claude", "state", "claude-ctx") if os.name == "nt" else os.path.join(HOME, ".local", "state", "claude-ctx")  # Windows: written by ~/.claude/statusline.ps1
RATELIMITS_FILE = os.path.join(CTX_STATE_DIR, "ratelimits.json")  # unified seven_day+five_hour (R4)
WEEKLY_PCT_FILE = os.path.join(CTX_STATE_DIR, "weekly.pct")        # pre-R4 fallback
FIVE_HOUR_PCT_FILE = os.path.join(CTX_STATE_DIR, "five_hour.pct")  # pre-R4 fallback (rarely present)
LIVE_LIMIT_STALE_SECS = 1800  # statusline only updates while Claude Code renders a prompt

DEFAULT_CONF = {
    "_note": "limits: null = no manual override (tokmeter prefers the REAL live "
             "statusline % when fresh; otherwise it says so and shows raw tokens). "
             "Set real numbers here only if you want to force a specific cap.",
    "block_limit_tokens": None,
    "weekly_limit_tokens": None,
    "block_hours": 5,
}

# usage vector indices
IN, OUT, CC5, CC1H, CR = 0, 1, 2, 3, 4


def conf():
    if not os.path.exists(CONF):
        os.makedirs(CONF_DIR, exist_ok=True)
        with open(CONF, "w", encoding="utf-8") as f:
            json.dump(DEFAULT_CONF, f, indent=2)
    with open(CONF, encoding="utf-8") as f:
        c = json.load(f)
    for k, v in DEFAULT_CONF.items():
        c.setdefault(k, v)
    return c


def model_family(m):
    m = (m or "").lower()
    for fam in ("fable", "opus", "sonnet", "haiku"):
        if fam in m:
            return fam
    return None  # synthetic / unknown -> skipped


def parse_ts(s):
    # "2026-06-11T13:54:37.774Z" -> epoch
    try:
        from datetime import datetime, timezone
        return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    except Exception:
        return None


def load_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            st = json.load(f)
        if st.get("v") != 4:  # schema change -> full rebuild (v4: 2026-08-17 accuracy fix —
                               # dedup key changed from mid:requestId to exact-line-hash, and
                               # subagent files no longer fold into a session's own total)
            raise ValueError("stale state version")
        return st
    except Exception:
        return {"v": 4, "files": {}, "seen": {}}


def save_state(st):
    os.makedirs(CACHE_DIR, exist_ok=True)
    # Unique-per-process tmp path (2026-08-17 R4 correctness fix): a FIXED ".tmp"
    # path let two concurrent tokmeter invocations race on the same filename —
    # process A's os.replace could fire after process B already unlinked/replaced
    # it, raising FileNotFoundError (reproduced once live). scan_and_save()'s
    # flock already serializes the whole load+scan+save cycle end-to-end (the
    # real fix for the deeper non-determinism), but this stays as cheap
    # defense-in-depth for any caller that writes state without holding that lock.
    tmp = STATE + f".tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f)
    os.replace(tmp, STATE)


def scan_and_save():
    """load_state() -> scan() -> save_state(), all under one exclusive file lock.
    Multiple tokmeter processes run concurrently in practice (several agents each
    invoke `tokmeter`/`tokmeter sessions` in the same few seconds) — without a lock,
    two unsynchronized read-modify-write cycles race: process A loads state, process
    B loads the SAME pre-A state, both scan+dedup independently, then whichever
    saves LAST wins and silently discards the other's freshly-learned 'seen' hashes
    and file offsets. That produces non-deterministic, run-to-run-varying per-session
    totals with NO logic bug in the dedup key itself (proven 2026-08-17: an isolated
    single-process run with a private cache dir is fully deterministic and matches
    ground-truth exactly on 5/7 reference sessions). The lock makes the whole
    load+scan+save cycle atomic across processes, closing that race."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(LOCK_FILE, "a+") as lockf:
        if fcntl: fcntl.flock(lockf, fcntl.LOCK_EX)
        else: lockf.seek(0); msvcrt.locking(lockf.fileno(), msvcrt.LK_LOCK, 1)
        try:
            st = scan(load_state())
            save_state(st)
        finally:
            if fcntl: fcntl.flock(lockf, fcntl.LOCK_UN)
            else: lockf.seek(0); msvcrt.locking(lockf.fileno(), msvcrt.LK_UNLCK, 1)
    return st


def scan(st):
    """Incrementally ingest new transcript bytes into state."""
    paths = glob.glob(os.path.join(PROJ, "**", "*.jsonl"), recursive=True)
    seen = st["seen"]  # exact raw-line SHA1 -> 1. Dedups a byte-identical repeat (e.g. a
                        # precompact/recovery snapshot that copies prior lines verbatim into a
                        # SEPARATE file — RE-VERIFIED 2026-08-17 (debugging dispatch,
                        # tokmeter-accuracy-fix-20260817) against the real
                        # ~/.claude/projects/<project>/memory/recovery/
                        # precompact-cbbc9923-20260814-060618.jsonl: 500/500 lines byte-identical
                        # to lines already in the main cbbc9923 transcript (the file's PRIOR
                        # "428/428" claim was simply a wrong count — corrected here, mechanism was
                        # already right). This IS the one real cross-file duplication case in the
                        # dataset and this SHA1 key correctly zeroes its contribution.
                        #
                        # Deliberately NOT keyed on message-id (tested 2026-08-17 and reverted —
                        # do not re-attempt without new evidence): a single logical assistant turn
                        # legitimately emits several usage-bearing lines sharing one mid+requestId,
                        # one per content-block (thinking/text/tool_use), each carrying the SAME
                        # usage snapshot — proven NOT a duplicate-to-collapse by direct test: an
                        # isolated msgid-dedup rebuild was run against all 7 reference sessions and
                        # it REGRESSED 5 of them that currently match ground truth exactly (e.g.
                        # 05892dad 335,615,074 -> 127,703,012, ~62% under). The old mid:requestId
                        # key (pre-R3) made this same mistake and undercounted real usage.
                        #
                        # UNRESOLVED (flagged for CEO/Partner, not silently "fixed"): 2 of 7
                        # reference sessions still do NOT match their given ground-truth total with
                        # today's SHA1-raw-line key — cbbc9923 (tokmeter 476,520,510 vs
                        # ground-truth 108,131,884, ~4.4x over) and 3c5e9b17 (tokmeter ~47-49M vs
                        # ground-truth 45,113,741, ~5% over — note 3c5e9b17 is a LIVE/actively-
                        # appended file, so its exact delta drifts run to run). Exhaustively ruled
                        # out as the cause (2026-08-17): content-hash dedup, requestId dedup (1:1
                        # with msgid here), isSidechain lines, tree/branch-fork duplication,
                        # cross-file sessionId contamination beyond the one precompact case above,
                        # pre/post compact-boundary segment split, per-field subset combinations,
                        # timestamp-monotonicity, and model-specific (opus-5-only session)
                        # inflation. Root cause NOT proven — do not force a "fix" here without new
                        # evidence; re-verify how the 108,131,884 / 45,113,741 ground-truth figures
                        # were themselves computed before changing this dedup key again.
    for p in paths:
        is_sub = f"{os.sep}subagents{os.sep}" in p  # Task-tool sub-agent transcript: real tokens
                                                      # (kept in hours/day/week/model aggregates
                                                      # below), but NOT folded into the PARENT
                                                      # session's own per-session total — the
                                                      # ground-truth definition is "that session's
                                                      # OWN .jsonl transcript file", singular.
        try:
            sz = os.path.getsize(p)
        except OSError:
            continue
        rec = st["files"].get(p)
        if rec and rec["off"] == sz:
            continue
        if rec is None or sz < rec["off"]:  # new or truncated -> full read
            rec = {"off": 0, "sess": {}}
        try:
            with open(p, "rb") as f:
                f.seek(rec["off"])
                buf = f.read()
            rec["off"] = rec["off"] + len(buf)
        except OSError:
            continue
        for line in buf.decode("utf-8", "replace").splitlines():
            if ('"usage"' not in line and '"type":"user"' not in line
                    and '"type": "user"' not in line and '"type":"summary"' not in line):
                continue
            try:
                e = json.loads(line)
            except Exception:
                continue
            if e.get("type") == "summary":
                sid0 = os.path.basename(p).rsplit(".", 1)[0]
                if sid0 in rec["sess"]:
                    rec["sess"][sid0]["title"] = str(e.get("summary", ""))[:120]
                else:
                    rec.setdefault("pending_title", str(e.get("summary", ""))[:120])
                continue
            ts = parse_ts(e.get("timestamp", "")) or time.time()
            sid = e.get("sessionId") or os.path.basename(p).rsplit(".", 1)[0]
            s = rec["sess"].setdefault(sid, {"first": ts, "last": ts, "cwd": e.get("cwd", ""),
                                             "snippet": "", "title": rec.pop("pending_title", ""),
                                             "last_txt": "", "hours": {}, "models": {}, "msgs": 0})
            s["first"] = min(s["first"], ts)
            s["last"] = max(s["last"], ts)
            if e.get("type") == "user" and not s["snippet"] and not e.get("isSidechain"):
                c = (e.get("message") or {}).get("content")
                txt = c if isinstance(c, str) else " ".join(
                    x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") == "text") if isinstance(c, list) else ""
                txt = (txt or "").strip()
                if txt and not txt.startswith(("<", "#", "Caveat:")):
                    s["snippet"] = txt[:90].replace("\n", " ")
            msg = e.get("message") or {}
            if e.get("type") == "assistant" and not e.get("isSidechain"):
                c = msg.get("content")
                if isinstance(c, list):
                    txt = " ".join(x.get("text", "") for x in c
                                   if isinstance(x, dict) and x.get("type") == "text").strip()
                    if txt:
                        s["last_txt"] = txt[:260].replace("\n", " ")
            u = msg.get("usage")
            if not u or e.get("type") != "assistant":
                continue
            fam = model_family(msg.get("model"))
            if not fam:
                continue
            key = hashlib.sha1(line.encode("utf-8", "replace")).hexdigest()
            if key in seen:
                continue
            seen[key] = 1
            cc = u.get("cache_creation") or {}
            vec = [u.get("input_tokens", 0) or 0,
                   u.get("output_tokens", 0) or 0,
                   cc.get("ephemeral_5m_input_tokens", 0) or 0,
                   cc.get("ephemeral_1h_input_tokens", 0) or 0,
                   u.get("cache_read_input_tokens", 0) or 0]
            if not any(vec):
                continue
            if not (cc and (vec[CC5] or vec[CC1H])):
                vec[CC5] = u.get("cache_creation_input_tokens", 0) or 0
            h = str(int(ts // 3600))
            hm = s.setdefault("hmin", {})
            if h not in hm or ts < hm[h]:
                hm[h] = ts
            hh = s["hours"].setdefault(h, {})
            mv = hh.setdefault(fam, [0, 0, 0, 0, 0])
            for i in range(5):
                mv[i] += vec[i]
            if not is_sub:
                sv = s["models"].setdefault(fam, [0, 0, 0, 0, 0])
                for i in range(5):
                    sv[i] += vec[i]
                s["msgs"] += 1  # gated same as s["models"] (code-review finding, 2026-08-17): counting
                                 # subagent lines here while excluding their tokens above made the
                                 # printed msgs/tokens pair internally inconsistent for any session
                                 # that used a Task-tool subagent (real repro: 3 msgs/150 tok shown
                                 # when only 2 msgs actually contributed those tokens).
        st["files"][p] = rec
    return st


# ---------- aggregation ----------

def merge(st):
    sessions, hours, hmin, ak_hours = {}, {}, {}, {}
    for rec in st["files"].values():
        for sid, s in rec["sess"].items():
            is_ak = bool(TRACK_CWD) and TRACK_CWD in (s.get("cwd") or "").lower()
            g = sessions.setdefault(sid, {"first": s["first"], "last": s["last"], "cwd": s["cwd"],
                                          "snippet": s["snippet"], "title": "", "last_txt": "",
                                          "_lt_ts": 0, "models": {}, "msgs": 0})
            g["first"] = min(g["first"], s["first"]); g["last"] = max(g["last"], s["last"])
            g["msgs"] += s["msgs"]
            if s["snippet"] and (not g["snippet"] or s["first"] <= g["first"]):
                g["snippet"] = s["snippet"]
            if s.get("title") and not g["title"]:
                g["title"] = s["title"]
            if s.get("last_txt") and s["last"] >= g["_lt_ts"]:
                g["last_txt"] = s["last_txt"]; g["_lt_ts"] = s["last"]
            if s["cwd"] and not g["cwd"]:
                g["cwd"] = s["cwd"]
            for m, v in s["models"].items():
                gv = g["models"].setdefault(m, [0, 0, 0, 0, 0])
                for i in range(5):
                    gv[i] += v[i]
            for h, mm in s["hours"].items():
                gh = hours.setdefault(int(h), {})
                ah = ak_hours.setdefault(int(h), {}) if is_ak else None
                for m, v in mm.items():
                    gv = gh.setdefault(m, [0, 0, 0, 0, 0])
                    for i in range(5):
                        gv[i] += v[i]
                    if is_ak:
                        av = ah.setdefault(m, [0, 0, 0, 0, 0])
                        for i in range(5):
                            av[i] += v[i]
            for h, t in s.get("hmin", {}).items():
                hi = int(h)
                if hi not in hmin or t < hmin[hi]:
                    hmin[hi] = t
    return sessions, hours, hmin, ak_hours


def vec_total(v):
    return v[IN] + v[OUT] + v[CC5] + v[CC1H] + v[CR]


def blocks(hours, hmin, block_h):
    """Rolling 5h windows anchored at the EXACT first-message time of each block
    (matches how Anthropic anchors session windows far better than hour-floors)."""
    out = []
    cur = None
    for h in sorted(hours):
        first_ts = hmin.get(h, h * 3600)
        if cur is None or first_ts >= cur["start_ts"] + block_h * 3600:
            cur = {"start_ts": first_ts, "models": {}}
            out.append(cur)
        for m, v in hours[h].items():
            gv = cur["models"].setdefault(m, [0, 0, 0, 0, 0])
            for i in range(5):
                gv[i] += v[i]
    return out


def window_sum(hours, since_epoch):
    agg = {}
    h0 = int(since_epoch // 3600)
    for h, mm in hours.items():
        if h >= h0:
            for m, v in mm.items():
                gv = agg.setdefault(m, [0, 0, 0, 0, 0])
                for i in range(5):
                    gv[i] += v[i]
    return agg


# ---------- real-limit source (statusline) ----------

def read_ratelimits():
    """Real live seven_day/five_hour used_percentage from Claude Code's own
    statusLine rate_limits payload — statusline.sh persists the FULL snapshot to
    ~/.local/state/claude-ctx/ratelimits.json on every render (R4, 2026-08-17).
    Returns {"seven_day": pct_or_None, "five_hour": pct_or_None}, both None if the
    file is missing/stale — caller must then say so explicitly, never guess."""
    out = {"seven_day": None, "five_hour": None}
    try:
        if time.time() - os.path.getmtime(RATELIMITS_FILE) > LIVE_LIMIT_STALE_SECS:
            return out
        with open(RATELIMITS_FILE, encoding="utf-8") as f:
            d = json.load(f)
        for k in ("seven_day", "five_hour"):
            v = (d.get(k) or {}).get("used_percentage")
            if isinstance(v, (int, float)):
                out[k] = float(v)
        return out
    except FileNotFoundError:
        # Benign, common: statusline.sh hasn't rendered yet on this machine. Stay quiet.
        return out
    except Exception as e:
        # Genuinely unexpected (corrupt JSON mid-write, permission error, etc.) — must
        # not look identical to the benign case above. Visible, not silent (repo
        # CLAUDE.md code-delivery checklist item f).
        print(f"tokmeter: read_ratelimits: {RATELIMITS_FILE}: {e!r}", file=sys.stderr)
        return out


def read_live_pct(path):
    """Fallback: real live 0-100 % from a single statusline-persisted .pct file
    (pre-R4 mechanism, kept for machines where ratelimits.json isn't written yet).
    None if missing/stale/unparseable — caller must then say so explicitly."""
    try:
        if time.time() - os.path.getmtime(path) > LIVE_LIMIT_STALE_SECS:
            return None
        with open(path, encoding="utf-8") as f:
            v = f.read().strip()
        return float(v) if v else None
    except FileNotFoundError:
        # Benign, common: this pre-R4 fallback file may simply not exist. Stay quiet.
        return None
    except Exception as e:
        # Genuinely unexpected (permission error, corrupt content, etc.) — log it so
        # it doesn't look identical to the benign missing-file case above.
        print(f"tokmeter: read_live_pct: {path}: {e!r}", file=sys.stderr)
        return None


# ---------- display ----------

def fmt_n(n):
    if n >= 1e9: return f"{n/1e9:.2f}B"
    if n >= 1e6: return f"{n/1e6:.1f}M"
    if n >= 1e3: return f"{n/1e3:.0f}k"
    return str(int(n))


def bar(used, limit, width=38):
    """Token-count bar — only used when a real token-count limit is known (an
    explicit config override). Never fed a historical-peak substitute."""
    if not limit:
        return "[no limit set]"
    frac = min(used / limit, 1.0)
    n = int(frac * width)
    col = "\033[32m" if frac < 0.6 else ("\033[33m" if frac < 0.85 else "\033[31m")
    return f"{col}{'█'*n}\033[2m{'░'*(width-n)}\033[0m {frac*100:5.1f}%"


def bar_pct(pct, width=38):
    """Bar rendered directly from a live 0-100 percentage (real subscription limit,
    from statusline) — no local token-count math involved."""
    frac = min(max(pct, 0) / 100.0, 1.0)
    n = int(frac * width)
    col = "\033[32m" if frac < 0.6 else ("\033[33m" if frac < 0.85 else "\033[31m")
    return f"{col}{'█'*n}\033[2m{'░'*(width-n)}\033[0m {pct:5.1f}%"


def limit_row(used, cfg_limit, live_pct, cfg_label, live_label):
    """Pick the bar + trailing note for a limit row, real-limit-first, honest
    fallback last. Returns (bar_text_or_None, note, show_pct)."""
    if cfg_limit:
        return bar(used, cfg_limit), f"100% = {cfg_label} ({fmt_n(cfg_limit)})", True
    if live_pct is not None:
        return bar_pct(live_pct), live_label, True
    return None, "no live limit — showing raw tokens", False


def hhmm(epoch):
    return time.strftime("%H:%M", time.localtime(epoch))


def dmy(epoch):
    return time.strftime("%d-%b %H:%M", time.localtime(epoch))


def summary(st, c, clear=False):
    sessions, hours, hmin, ak_hours = merge(st)
    now = time.time()
    bl = blocks(hours, hmin, c["block_hours"])
    cur = bl[-1] if bl and now < bl[-1]["start_ts"] + c["block_hours"] * 3600 else None
    week = window_sum(hours, now - 7 * 86400)
    lt = time.localtime(now)
    day = window_sum(hours, time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1)))
    m0 = time.mktime((lt.tm_year, lt.tm_mon, 1, 0, 0, 0, 0, 0, -1))
    month = window_sum(hours, m0)

    rl = read_ratelimits()
    live_5h_pct = rl["five_hour"] if rl["five_hour"] is not None else read_live_pct(FIVE_HOUR_PCT_FILE)
    live_week_pct = rl["seven_day"] if rl["seven_day"] is not None else read_live_pct(WEEKLY_PCT_FILE)

    out = []
    if clear:
        out.append("\033[2J\033[H")
    out.append(f"\033[1m TOKMETER \033[0m  {time.strftime('%a %d-%b %H:%M:%S')}   (sirf IS machine ka usage; token counts only — subscription, not metered spend)")
    out.append("")
    if cur:
        used = vec_total_models(cur["models"])
        reset = cur["start_ts"] + c["block_hours"] * 3600
        mins = int((reset - now) / 60)
        btxt, bnote, has_pct = limit_row(used, c["block_limit_tokens"], live_5h_pct,
                                          "config limit", "REAL 5h limit — live — statusline/app")
        if has_pct:
            out.append(f" 5h block  {btxt}  {fmt_n(used)} tok")
        else:
            out.append(f" 5h block  {fmt_n(used)} tok  [{bnote}]")
            bnote = ""
        out.append(f"           ⏰ RESET \033[1m{hhmm(reset)}\033[0m (in {mins//60}h{mins%60:02d}m) — isse pehle jitna kaam, utna potential use"
                   + (f"   |   {bnote}" if bnote else ""))
    else:
        nxt = now + c["block_hours"] * 3600
        out.append(f" 5h block  ✅ koi active block nahi — agla window tere PEHLE message se shuru hoga"
                   f" (abhi shuru kiya toh reset ~\033[1m{hhmm(nxt)}\033[0m, poore {c['block_hours']}h tere)")
    wu = vec_total_models(week)
    wtxt, wnote, whas_pct = limit_row(wu, c["weekly_limit_tokens"], live_week_pct,
                                       "config limit", "REAL weekly limit — live — statusline/app")
    if whas_pct:
        out.append(f" 7 days    {wtxt}  {fmt_n(wu)} tok   ({wnote})")
    else:
        out.append(f" 7 days    {fmt_n(wu)} tok  [{wnote}]")
    out.append(f" today     {fmt_n(vec_total_models(day))} tok   |   month {fmt_n(vec_total_models(month))} tok")
    out.append("")
    out.append(" model mix (7d): " + "  ".join(
        f"{m} {fmt_n(vec_total(v))}" for m, v in sorted(week.items(), key=lambda kv: -vec_total(kv[1]))) or " —")
    # Optional per-cwd breakout (enabled by TOKMETER_TRACK_CWD=<substring>)
    if TRACK_CWD:
        ak_today = window_sum(ak_hours, now - (now % 86400))
        ak_week = window_sum(ak_hours, now - 7 * 86400)
        akt, akw = vec_total_models(ak_today), vec_total_models(ak_week)
        wk_all = wu or 1
        out.append(f" tracked    {bar(akw, wk_all)}  {fmt_n(akw)} tok (7d, % of total usage)")
        out.append(f"            today {fmt_n(akt)}  ·  cwd contains {TRACK_CWD!r} only (floor)")
    # last 5 sessions
    out.append("")
    out.append(" recent sessions:")
    for sid, s in sorted(sessions.items(), key=lambda kv: -kv[1]["last"])[:6]:
        tot = sum(vec_total(v) for v in s["models"].values())
        if not tot:
            continue
        out.append(f"  {dmy(s['last'])}  {fmt_n(tot):>7}  {s['snippet'][:52]}")
    return "\n".join(out)


def line(st, c):
    """ONE compact line for a tmux status bar / always-in-view meter. Plain text
    (tmux styles it). Block % + reset + 7d %, so token-burn is never out of sight
    (the 2026-06-13 cap-crash happened because it was)."""
    sessions, hours, hmin, ak_hours = merge(st)
    now = time.time()
    bl = blocks(hours, hmin, c["block_hours"])
    cur = bl[-1] if bl and now < bl[-1]["start_ts"] + c["block_hours"] * 3600 else None
    week = window_sum(hours, now - 7 * 86400)
    wu = vec_total_models(week)

    rl = read_ratelimits()
    live_5h_pct = rl["five_hour"] if rl["five_hour"] is not None else read_live_pct(FIVE_HOUR_PCT_FILE)
    live_week_pct = rl["seven_day"] if rl["seven_day"] is not None else read_live_pct(WEEKLY_PCT_FILE)

    if c["weekly_limit_tokens"]:
        wtxt = "%.0f%%" % min(wu / c["weekly_limit_tokens"] * 100, 999)
    elif live_week_pct is not None:
        wtxt = "%.0f%%" % live_week_pct
    else:
        wtxt = f"{fmt_n(wu)}tok(noLimit)"

    if cur:
        used = vec_total_models(cur["models"])
        reset = cur["start_ts"] + c["block_hours"] * 3600
        if c["block_limit_tokens"]:
            btxt = "%.0f%%" % min(used / c["block_limit_tokens"] * 100, 999)
        elif live_5h_pct is not None:
            btxt = "%.0f%%" % live_5h_pct
        else:
            btxt = f"{fmt_n(used)}tok(noLimit)"
        return "tok blk %s R%s | 7d %s" % (btxt, hhmm(reset), wtxt)
    return "tok blk idle | 7d %s" % wtxt


def vec_total_models(models):
    return sum(vec_total(v) for v in models.values())


def cmd_sessions(st, c, n=30):
    sessions, _, _, _ = merge(st)
    rows = sorted(sessions.items(), key=lambda kv: -kv[1]["last"])[:n]
    print(f"{'last activity':<13} {'dur':>5} {'msgs':>5} {'tokens':>8}  {'models':<18} first message")
    for sid, s in rows:
        tot = sum(vec_total(v) for v in s["models"].values())
        if not tot:
            continue
        dur = s["last"] - s["first"]
        durs = f"{int(dur//3600)}h{int(dur%3600//60):02d}" if dur >= 3600 else f"{int(dur//60)}m"
        mods = ",".join(sorted(s["models"], key=lambda m: -vec_total(s["models"][m])))
        print(f"{dmy(s['last']):<13} {durs:>5} {s['msgs']:>5} {fmt_n(tot):>8}  {mods:<18} {s['snippet'][:60]}")


def cmd_chats(st, c, n=15):
    """Per-session story: kya shuru hua, kya naam pada, band hote waqt aakhri baat (pendings usually wahin)."""
    sessions, _, _, _ = merge(st)
    rows = [kv for kv in sorted(sessions.items(), key=lambda kv: -kv[1]["last"])
            if sum(vec_total(v) for v in kv[1]["models"].values()) > 0][:n]
    for sid, s in rows:
        tot = sum(vec_total(v) for v in s["models"].values())
        dur = s["last"] - s["first"]
        durs = f"{int(dur//3600)}h{int(dur%3600//60):02d}m" if dur >= 3600 else f"{int(dur//60)}m"
        mods = ",".join(sorted(s["models"], key=lambda m: -vec_total(s["models"][m])))
        print(f"\033[1m{dmy(s['last'])}\033[0m  ({durs}, {s['msgs']} msgs, {fmt_n(tot)} tok, {mods})")
        if s.get("title"):
            print(f"   \033[36m■ naam :\033[0m {s['title']}")
        if s.get("snippet"):
            print(f"   \033[32m▶ shuru:\033[0m {s['snippet']}")
        if s.get("last_txt"):
            print(f"   \033[33m⏹ aakhri:\033[0m {s['last_txt']}")
        print()


def cmd_models(st, c):
    _, hours, _, _ = merge(st)
    agg = window_sum(hours, 0)
    print(f"{'model':<8} {'input':>9} {'output':>9} {'cache-wr':>9} {'cache-rd':>10} {'total':>10}")
    for m, v in sorted(agg.items(), key=lambda kv: -vec_total(kv[1])):
        print(f"{m:<8} {fmt_n(v[IN]):>9} {fmt_n(v[OUT]):>9} {fmt_n(v[CC5]+v[CC1H]):>9} {fmt_n(v[CR]):>10} {fmt_n(vec_total(v)):>10}")


def cmd_days(st, c, n=21):
    _, hours, _, _ = merge(st)
    days = {}
    for h, mm in hours.items():
        d = time.strftime("%Y-%m-%d %a", time.localtime(h * 3600))
        dd = days.setdefault(d, {})
        for m, v in mm.items():
            gv = dd.setdefault(m, [0, 0, 0, 0, 0])
            for i in range(5):
                gv[i] += v[i]
    for d in sorted(days)[-n:]:
        mm = days[d]
        print(f"{d}  {fmt_n(vec_total_models(mm)):>8} tok   " +
              " ".join(f"{m}:{fmt_n(vec_total(v))}" for m, v in sorted(mm.items(), key=lambda kv: -vec_total(kv[1]))))


def cmd_audit(st, c):
    sessions, hours, _, _ = merge(st)
    print("═══ TOKEN AUDIT ═══\n")
    rows = sorted(sessions.items(), key=lambda kv: -sum(vec_total(v) for v in kv[1]["models"].values()))[:8]
    print("Top token-eating sessions (all time):")
    for sid, s in rows:
        tot = sum(vec_total(v) for v in s["models"].values())
        print(f"  {fmt_n(tot):>8}  {dmy(s['last'])}  {s['snippet'][:58]}")
    agg = window_sum(hours, 0)
    tin = sum(v[IN] for v in agg.values()); tcr = sum(v[CR] for v in agg.values())
    tcc = sum(v[CC5] + v[CC1H] for v in agg.values())
    eff = tcr / (tcr + tcc + tin) * 100 if (tcr + tcc + tin) else 0
    print(f"\nCache efficiency: {eff:.0f}% of input tokens came from cache (read {fmt_n(tcr)} vs fresh {fmt_n(tin+tcc)})")
    print("  → lambi gap (>5 min) ke baad continue karna = cache miss = mehenga. Kaam ek flow mein nipta.")
    out_share = sum(v[OUT] for v in agg.values())
    print(f"Output tokens (sabse mehenge): {fmt_n(out_share)} — long reports/research fan-outs yahi khaate hain.")
    print("  → heavy research rounds lean rakho; results turant disk pe commit (crash = paisa wasted).")


def main():
    cmdline = sys.argv[1:] or ["summary"]
    cmd = cmdline[0]
    if cmd in ("hooks", "leaks", "live"):  # Windows 2026-09-30: leak + hook-health layer
        import tokmeter_leaks as TL
        if cmd == "live":
            sys.exit(TL.cmd_live(cmdline[1:], RATELIMITS_FILE))
        days = int(cmdline[1]) if len(cmdline) > 1 else 7
        (TL.cmd_hooks if cmd == "hooks" else TL.cmd_leaks)(days)
        return
    c = conf()
    st = scan_and_save()  # locked load+scan+save (see scan_and_save() docstring) —
                           # multiple agents invoke tokmeter concurrently in practice;
                           # the unlocked scan(load_state())+save_state() pair here
                           # used to race and produce non-deterministic totals.
    if cmd == "watch":
        try:
            while True:
                print(summary(st, c, clear=True))
                print("\n\033[2m refresh 15s · Ctrl-C exit · tokmeter chats/sessions/audit/days/models\033[0m")
                time.sleep(15)
                st = scan_and_save()
        except KeyboardInterrupt:
            print()
    elif cmd == "sessions":
        cmd_sessions(st, c, int(cmdline[1]) if len(cmdline) > 1 else 30)
    elif cmd == "chats":
        cmd_chats(st, c, int(cmdline[1]) if len(cmdline) > 1 else 15)
    elif cmd == "models":
        cmd_models(st, c)
    elif cmd == "days":
        cmd_days(st, c)
    elif cmd == "audit":
        cmd_audit(st, c)
    elif cmd == "line":
        print(line(st, c))
    else:
        print(summary(st, c))


if __name__ == "__main__":
    main()
