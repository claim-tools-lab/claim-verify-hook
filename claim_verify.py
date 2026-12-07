#!/usr/bin/env python3
"""claim-verify-hook: make Claude Code tag every completion claim with its evidence.

Usage (in settings.json hooks):  python claim_verify.py stop   |   python claim_verify.py pretool
A reply containing a claim word ("done", "fixed", ...) must carry either
  [verified: <kind>]  - and the turn must really contain matching tool calls, or
  [unverified]
Otherwise the Stop hook blocks once and asks for a tag. False [verified] tags are logged.
Python stdlib only.
"""
import json, os, re, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT = {
    "lang": "en",
    "claim_words": {
        "en": ["done", "fixed", "completed", "resolved", "all tests pass", "works now", "implemented"],
        "ko": ["완료", "고쳤", "수정했", "해결", "구현했", "통과"],
    },
    # kind -> evidence a tool call in the same turn must provide
    "evidence": {
        "test": {"bash": r"pytest|unittest|npm (run )?test|cargo test|go test|jest|vitest"},
        "run": {"bash": r"."},
        "read": {"tools": ["Read", "Grep", "Glob"]},
        "diff": {"bash": r"git (diff|status|log|show)"},
        "edit": {"tools": ["Edit", "Write", "MultiEdit"]},
    },
}
MSG = {
    "en": {
        "block": "Your reply makes a completion claim ({words}) without an evidence tag. Add "
                 "[verified: {kinds}] after actually running/reading it, or [unverified] if you did not.",
        "false": "Tag [verified: {kind}] has no matching tool call in this turn. Run the check or use [unverified].",
        "commit": "Commit message makes a completion claim ({words}) without [verified: kind] / [unverified].",
    },
    "ko": {
        "block": "완료 주장({words})에 근거 태그가 없습니다. 실제로 실행/확인한 뒤 [verified: {kinds}] 를, "
                 "안 했다면 [unverified] 를 붙이세요.",
        "false": "[verified: {kind}] 태그에 맞는 도구 호출이 이번 턴에 없습니다. 확인을 실행하거나 [unverified] 로 바꾸세요.",
        "commit": "커밋 메시지에 완료 주장({words})이 있으나 [verified: 종류] / [unverified] 태그가 없습니다.",
    },
}
VERIFIED = re.compile(r"\[(?:verified|검증)\s*:\s*([\w가-힣-]+)\s*\]", re.I)
UNVERIFIED = re.compile(r"\[(?:unverified|미검증)\]", re.I)
TAIL_BYTES = 4 * 1024 * 1024
MAX_LINES = 2000  # parse at most the last N transcript lines (a 4MB tail of junk lines would be slow)
CODE = re.compile(r"```.*?```|`[^`\n]*`", re.S)


def load_config():
    """Defaults, overridden key by key by the user config. Bad input warns on stderr, never disables the hook."""
    cfg = json.loads(json.dumps(DEFAULT))
    p = Path(os.environ.get("CLAIM_VERIFY_CONFIG", HERE / "claim_verify.config.json"))
    try:
        user = json.loads(p.read_text(encoding="utf-8-sig"))  # utf-8-sig: tolerate a BOM
    except FileNotFoundError:
        return cfg
    except (OSError, ValueError) as e:
        warn(f"bad config ({e}); using defaults")
        return cfg
    if not isinstance(user, dict):
        warn("bad config (top level must be an object); using defaults")
        return cfg
    if isinstance(user.get("lang", "en"), str) and user.get("lang", "en") in MSG:
        cfg["lang"] = user.get("lang", "en")
    else:
        warn(f"bad config (unknown lang {user.get('lang')!r}); using en")
    for lang, words in (user.get("claim_words") if isinstance(user.get("claim_words"), dict) else {}).items():
        if isinstance(words, list) and all(isinstance(w, str) for w in words):
            cfg["claim_words"][lang] = words
        else:
            warn(f"bad config (claim_words.{lang} must be a list of strings); ignored")
    for kind, spec in (user.get("evidence") if isinstance(user.get("evidence"), dict) else {}).items():
        try:
            ok = isinstance(spec, dict) and set(spec) <= {"tools", "bash"} and spec and \
                all(isinstance(t, str) for t in spec.get("tools", [])) and re.compile(spec.get("bash", "")) is not None
            if ok and not isinstance(spec.get("tools", []), list):
                ok = False
        except (re.error, TypeError):
            ok = False
        if ok:
            cfg["evidence"][kind.lower()] = spec
        else:
            warn(f"bad config (evidence.{kind} invalid); ignored")
    return cfg


def warn(msg):
    print("claim-verify: " + msg, file=sys.stderr)


def find_claims(text, cfg):
    text = CODE.sub(" ", text)
    words = cfg["claim_words"].get(cfg["lang"], []) + (cfg["claim_words"]["en"] if cfg["lang"] != "en" else [])
    hits = []
    for w in words:
        # non-ASCII words: must start at a word boundary (so "미완료" does not match "완료"), any suffix allowed
        pat = r"(?<![\w])" + re.escape(w) if re.search(r"[^\x00-\x7f]", w) else r"\b" + re.escape(w) + r"\b"
        if re.search(pat, text, re.I):
            hits.append(w)
    return hits


def last_turn(transcript):
    """Return (final assistant text, tool_use list) of the current turn."""
    rows = []
    with open(transcript, "rb") as f:  # only the tail: long sessions have huge transcripts
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - TAIL_BYTES))
        raw = f.read().decode("utf-8", "replace")
    lines = raw.splitlines()[1:] if size > TAIL_BYTES else raw.splitlines()  # first line may be cut
    for line in lines[-MAX_LINES:]:
        try:
            rows.append(json.loads(line))
        except ValueError:
            pass
    text, tools = "", []
    for r in reversed(rows):
        msg, content = r.get("message") or {}, (r.get("message") or {}).get("content", "")
        if r.get("type") == "user":
            if isinstance(content, str) or any(b.get("type") != "tool_result" for b in content):
                break
            continue
        if r.get("type") == "assistant" and isinstance(content, list):
            for b in reversed(content):
                if b.get("type") == "text" and not text:
                    text = b.get("text", "")
                elif b.get("type") == "tool_use":
                    tools.append(b)
    return text, tools


def has_evidence(kind, tools, cfg):
    spec = cfg["evidence"].get(kind.lower())
    if spec is None:
        return True  # ponytail: unknown custom kind is trusted; add it to config "evidence" to audit it
    for t in tools:
        if t.get("name") in spec.get("tools", []):
            return True
        if "bash" in spec and t.get("name") in ("Bash", "PowerShell") and \
                re.search(spec["bash"], str(t.get("input", {}).get("command", "")), re.I):
            return True
    return False


def audit(entry):
    p = Path(os.environ.get("CLAIM_VERIFY_LOG", Path.home() / ".claim-verify" / "audit.jsonl"))
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), **entry}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def check_stop(data, cfg):
    """Return a block reason or None."""
    if data.get("stop_hook_active"):
        return None  # never loop
    text, tools = last_turn(data["transcript_path"])
    m = MSG[cfg["lang"]]
    kinds = "|".join(cfg["evidence"])
    claims = find_claims(text, cfg)
    tags = VERIFIED.findall(text)
    for kind in tags:
        if not has_evidence(kind, tools, cfg):
            audit({"event": "false_tag", "kind": kind, "session": data.get("session_id")})
            return m["false"].format(kind=kind)
    if claims and not tags and not UNVERIFIED.search(text):
        audit({"event": "untagged_claim", "words": claims, "session": data.get("session_id")})
        return m["block"].format(words=", ".join(claims), kinds=kinds)
    return None


COMMIT_MSG = re.compile(r"""(?:^|\s)(?:-[a-zA-Z]*m|--message)(?:\s+|=|(?=["']))(?:"((?:[^"\\]|\\.)*)"|'([^']*)'|(\S+))""", re.S)
COMMIT_FILE = re.compile(r"""(?:^|\s)(?:-[a-zA-Z]*F|--file)(?:\s+|=|(?=["']))(?:"([^"]*)"|'([^']*)'|(\S+))""")


# `git commit`, also with global options in between: git -c a=b -C dir commit
#   Every option word is matched by exactly one alternative (an option's value may not start with "-"), so there is
#   no ambiguity and no catastrophic backtracking: `git --a --a --a ... status` stays linear.
GIT_COMMIT = re.compile(r"\bgit(?:\s+(?:-[cC]|--git-dir|--work-tree)\s+[^\s-]\S*|\s+-\S+)*\s+commit\b")


def _scope(rest):
    """Text up to the end of this shell command (first unquoted & | ; or newline)."""
    quote = ""
    for i, ch in enumerate(rest):
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "\"'":
            quote = ch
        elif ch in "&|;\n":
            return rest[:i]
    return rest


MAX_CMD_CHARS = 20000  # only the first 20 KB of a command is inspected (keeps the hook fast on huge commands)
CONTINUATION = re.compile(r"(?:\\|`)[ \t]*\r?\n[ \t]*")  # shell line continuation: backslash (sh) or backtick (PowerShell) + newline


def commit_message(cmd):
    """Only the text each `git commit` would record: its -m/--message args and -F/--file contents."""
    cmd = CONTINUATION.sub(" ", cmd[:MAX_CMD_CHARS])
    parts = []
    starts = [(c.start(), c.end()) for c in GIT_COMMIT.finditer(cmd)]
    for i, (_, end) in enumerate(starts):
        stop = starts[i + 1][0] if i + 1 < len(starts) else len(cmd)   # a scope never reaches into the next `git commit`
        scope = _scope(cmd[end:stop])
        parts += ["".join(g or "" for g in m.groups()) for m in COMMIT_MSG.finditer(scope)]
        for m in COMMIT_FILE.finditer(scope):
            try:
                with open("".join(g or "" for g in m.groups()), encoding="utf-8", errors="replace") as f:
                    parts.append(f.read(20000))  # real cap: never load a huge file
            except OSError:
                pass  # "-" (stdin) or missing file: nothing to check
    return "\n".join(parts)


def check_pretool(data, cfg):
    """Deny `git commit` whose message claims completion without a tag."""
    cmd = str(data.get("tool_input", {}).get("command", ""))
    if data.get("tool_name") not in ("Bash", "PowerShell") or not GIT_COMMIT.search(cmd[:MAX_CMD_CHARS]):
        return None
    msg = commit_message(cmd)
    claims = find_claims(msg, cfg)
    if claims and not VERIFIED.search(msg) and not UNVERIFIED.search(msg):
        return MSG[cfg["lang"]]["commit"].format(words=", ".join(claims))
    return None


def main(argv):
    mode = argv[1] if len(argv) > 1 else "stop"
    try:
        data = json.load(sys.stdin)
        cfg = load_config()
        reason = (check_stop if mode == "stop" else check_pretool)(data, cfg)
    except Exception as e:  # a broken hook must never block the user
        print(f"claim-verify: skipped ({e})", file=sys.stderr)
        return 0
    if reason:
        if mode == "stop":
            print(json.dumps({"decision": "block", "reason": reason}, ensure_ascii=False))
        else:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                  "permissionDecision": "deny", "permissionDecisionReason": reason}}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
