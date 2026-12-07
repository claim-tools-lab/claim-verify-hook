import json, os, subprocess, sys, tempfile, time
from pathlib import Path
import claim_verify as cv

CFG = cv.load_config()
tmp = Path(tempfile.mkdtemp())
os.environ["CLAIM_VERIFY_LOG"] = str(tmp / "audit.jsonl")


def transcript(text, tools=()):
    rows = [{"type": "user", "message": {"content": "please fix"}}]
    blocks = [{"type": "tool_use", "name": n, "input": i} for n, i in tools]
    rows.append({"type": "assistant", "message": {"content": blocks + [{"type": "text", "text": text}]}})
    p = tmp / "t.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    return {"transcript_path": str(p), "session_id": "s"}


def test_untagged_claim_blocks():
    assert "evidence tag" in cv.check_stop(transcript("All done."), CFG)

def test_no_claim_passes():
    assert cv.check_stop(transcript("Looking at the file now."), CFG) is None

def test_unverified_passes():
    assert cv.check_stop(transcript("Fixed it [unverified]"), CFG) is None

def test_verified_with_evidence_passes():
    t = transcript("Fixed [verified: test]", [("Bash", {"command": "python -m pytest -q"})])
    assert cv.check_stop(t, CFG) is None

def test_false_tag_blocks_and_is_logged():
    assert "no matching tool call" in cv.check_stop(transcript("Fixed [verified: test]"), CFG)
    assert "false_tag" in (tmp / "audit.jsonl").read_text()

def test_code_block_and_loop_guard():
    assert cv.check_stop(transcript("use `done` flag"), CFG) is None
    t = transcript("All done."); t["stop_hook_active"] = True
    assert cv.check_stop(t, CFG) is None

def test_korean_option():
    ko = dict(CFG, lang="ko")
    assert "근거 태그" in cv.check_stop(transcript("수정 완료했습니다"), ko)
    assert cv.check_stop(transcript("완료 [미검증]"), ko) is None

def test_pretool_commit():
    d = {"tool_name": "Bash", "tool_input": {"command": 'git commit -m "fixed login"'}}
    assert cv.check_pretool(d, CFG)
    d["tool_input"]["command"] = 'git commit -m "fixed login [unverified]"'
    assert cv.check_pretool(d, CFG) is None
    assert cv.check_pretool({"tool_name": "Bash", "tool_input": {"command": "ls"}}, CFG) is None

import contextlib, io


def load_with(content, raw=False):
    p = tmp / "cfg.json"
    p.write_bytes(content if raw else content.encode("utf-8"))
    os.environ["CLAIM_VERIFY_CONFIG"] = str(p)
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            return cv.load_config(), err.getvalue()
    finally:
        del os.environ["CLAIM_VERIFY_CONFIG"]

def test_config_bom_is_read():
    cfg, err = load_with(b"\xef\xbb\xbf" + b'{"lang": "ko"}', raw=True)
    assert cfg["lang"] == "ko" and err == ""

def test_config_broken_json_warns_and_uses_defaults():
    cfg, err = load_with("{not json")
    assert "claim-verify: bad config" in err and cfg["lang"] == "en" and cfg["evidence"]["test"]

def test_config_wrong_types_warn():
    cfg, err = load_with('["a list"]')
    assert "bad config" in err and cfg["claim_words"]["en"]
    cfg, err = load_with('{"claim_words": {"en": "done"}, "evidence": {"x": 5}, "lang": 7}')
    assert err.count("bad config") == 3 and "x" not in cfg["evidence"] and cfg["claim_words"]["en"] != "done"

def test_unknown_lang_falls_back_to_en():
    assert load_with('{"lang": ["ko"]}')[0]["lang"] == "en"   # unhashable type must not crash
    cfg, err = load_with('{"lang": "xx"}')
    assert cfg["lang"] == "en" and "unknown lang" in err
    assert "evidence tag" in cv.check_stop(transcript("All done."), cfg)

def test_partial_config_keeps_defaults():
    cfg, err = load_with('{"claim_words": {"en": ["shipped"]}, "evidence": {"lint": {"bash": "ruff"}}}')
    assert err == "" and cfg["claim_words"]["en"] == ["shipped"] and cfg["claim_words"]["ko"]
    assert "test" in cfg["evidence"] and "lint" in cfg["evidence"]

def test_bad_regex_is_ignored_and_default_kept():
    cfg, err = load_with('{"evidence": {"test": {"bash": "("}}}')
    assert "evidence.test invalid" in err and "pytest" in cfg["evidence"]["test"]["bash"]

def test_commit_only_message_args_count():
    d = lambda c: {"tool_name": "Bash", "tool_input": {"command": c}}
    assert cv.check_pretool(d('git commit -m "wip" && echo fixed'), CFG) is None   # claim word outside -m
    assert cv.check_pretool(d("git commit -am 'bug fixed'"), CFG)                   # combined -am
    assert cv.check_pretool(d('git commit --message="all done"'), CFG)
    f = tmp / "msg.txt"; f.write_text("fixed login", encoding="utf-8")
    assert cv.check_pretool(d(f'git commit -F "{f}"'), CFG)
    assert cv.check_pretool(d("git commit"), CFG) is None

def test_commit_forms():
    d = lambda c: {"tool_name": "Bash", "tool_input": {"command": c}}
    assert cv.check_pretool(d('git commit -m"fixed it"'), CFG)                  # no space after -m
    assert cv.check_pretool(d("git -c user.name=x commit -m 'all done'"), CFG)   # global option before commit
    assert cv.check_pretool(d("git -C some/dir commit -m done"), CFG)
    assert cv.check_pretool(d('git log --grep=commit -m "fixed"'), CFG) is None   # not a commit
    assert cv.check_pretool(d('grep commit -m "fixed" file'), CFG) is None
    assert cv.check_pretool(d('echo done && git status'), CFG) is None

def test_korean_prefix_match_documented():
    assert cv.find_claims("좋은 해결책", dict(CFG, lang="ko")) == ["해결"]   # known limit, see README

def test_korean_word_boundary():
    ko = dict(CFG, lang="ko")
    assert cv.find_claims("버그 수정 완료했습니다", ko) == ["완료"]
    assert cv.find_claims("아직 미완료 상태", ko) == []

def test_tail_read_of_huge_transcript():
    p = tmp / "big.jsonl"
    rows = [{"type": "user", "message": {"content": "hi"}}, {"type": "assistant", "message": {"content": [{"type": "text", "text": "All done."}]}}]
    p.write_text(("x" * 1000 + "\n") * 5000 + "\n".join(json.dumps(r) for r in rows), encoding="utf-8")  # ~5MB > tail
    cv.TAIL_BYTES = 1024 * 1024
    try:
        assert cv.last_turn(str(p))[0] == "All done."
    finally:
        cv.TAIL_BYTES = 4 * 1024 * 1024

def test_line_cap_and_f_file_cap():
    p = tmp / "junk.jsonl"
    rows = [{"type": "user", "message": {"content": "hi"}}, {"type": "assistant", "message": {"content": [{"type": "text", "text": "All done."}]}}]
    p.write_text("junk\n" * 500000 + "\n".join(json.dumps(r) for r in rows), encoding="utf-8")  # ~3MB of broken lines
    t0 = time.time()
    assert cv.last_turn(str(p))[0] == "All done." and time.time() - t0 < 3
    big = tmp / "big.txt"; big.write_text("ok " * 100 + "x" * 5000000 + " fixed", encoding="utf-8")   # claim word beyond the 20000-char cap
    d = {"tool_name": "Bash", "tool_input": {"command": f'git commit -F "{big}"'}}
    assert cv.check_pretool(d, CFG) is None
    assert len(cv.commit_message(d["tool_input"]["command"])) <= 20000

def test_no_redos_in_git_commit_regex():
    d = lambda c: {"tool_name": "Bash", "tool_input": {"command": c}}
    for cmd in ("git " + "--a " * 5000 + "status", "git " + "--no-pager " * 3000 + "log", "git " + "--o=v " * 3000 + "x",
                "git " + "-c " * 3000 + "status", "git " + "-c -d " * 2000 + "status", "git " + "-C x " * 2000 + "status"):
        t0 = time.time()
        assert cv.check_pretool(d(cmd), CFG) is None
        assert time.time() - t0 < 1, cmd[:30]
    assert cv.check_pretool(d("git --no-pager --o=v commit -m 'all done'"), CFG)   # variants still detected

def test_commit_scope_only():
    d = lambda c: {"tool_name": "Bash", "tool_input": {"command": c}}
    assert cv.check_pretool(d('git commit -m ok && git tag -m "fixed" v1'), CFG) is None   # -m of another command
    assert cv.check_pretool(d('git commit -m ok; git commit -m "all done"'), CFG)            # second commit is checked
    assert cv.check_pretool(d('git commit -m "a && b done"'), CFG)                           # && inside quotes stays in scope
    assert cv.check_pretool(d("git --git-dir x commit -m done"), CFG)

def test_line_continuation_and_scan_cost():
    d = lambda c: {"tool_name": "Bash", "tool_input": {"command": c}}
    assert cv.check_pretool(d('git commit \\\n  -m "fixed login"'), CFG)              # backslash + newline continuation
    assert cv.check_pretool(d('git commit `\r\n  -m "all done"'), CFG)               # PowerShell backtick continuation
    assert cv.check_pretool(d('git commit -m ok\ngit tag -m "fixed" v1'), CFG) is None   # a real newline still ends the command
    t0 = time.time()
    assert cv.check_pretool(d("git commit " * 5000), CFG) is None
    assert time.time() - t0 < 1, "quadratic scan"
    t0 = time.time()
    assert cv.check_pretool(d("git commit -m x " + "a " * 200000 + "&& echo done"), CFG) is None
    assert time.time() - t0 < 1

def test_cli_end_to_end():
    p = subprocess.run([sys.executable, "claim_verify.py", "stop"], input=json.dumps(transcript("It is done.")),
                       capture_output=True, text=True, cwd=Path(__file__).parent)
    assert json.loads(p.stdout)["decision"] == "block" and p.returncode == 0
    p = subprocess.run([sys.executable, "claim_verify.py", "stop"], input="garbage", capture_output=True, text=True,
                       cwd=Path(__file__).parent)
    assert p.returncode == 0 and p.stdout == ""

if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for f in fns:
        f(); print("ok", f.__name__)
    print(len(fns), "passed")
