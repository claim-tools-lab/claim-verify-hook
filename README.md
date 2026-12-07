# claim-verify-hook

A Claude Code hook that stops "done!" from meaning nothing. When the assistant claims completion
("done", "fixed", "all tests pass"...), it must tag the claim with evidence:

- `[verified: test]` - and the same turn must contain a matching tool call (e.g. a pytest run), or
- `[unverified]` - an honest "I did not check".

Untagged claims are blocked once; **false `[verified]` tags are blocked and written to an audit log.**
Python 3, standard library only. Verified on Python 3.14 only (no newer-syntax features are used, so older 3.x should work, but that is untested).

## Install (5 lines)
The paths below are examples; use any folder and put its real path in the command (on Windows, spell out the full path instead of `~`).
1. Copy `claim_verify.py` and `claim_verify.config.json` to `~/.claude/hooks/claim-verify/`.
2. Open `~/.claude/settings.json`, add under `"hooks"`:
3. `"Stop": [{"hooks": [{"type": "command", "command": "python ~/.claude/hooks/claim-verify/claim_verify.py stop"}]}]`
4. `"PreToolUse": [{"matcher": "Bash|PowerShell", "hooks": [{"type": "command", "command": "python ~/.claude/hooks/claim-verify/claim_verify.py pretool"}]}]`
5. Restart Claude Code. (Korean messages: set `"lang": "ko"` in the config.)

## Examples
| Assistant reply | Result |
|---|---|
| `Fixed the bug.` | blocked: "completion claim (fixed) without an evidence tag" |
| `Fixed the bug. [unverified]` | allowed |
| `Fixed the bug. [verified: test]` after running `pytest` | allowed |
| `Fixed the bug. [verified: test]` with no test run | blocked + `false_tag` line in audit log |
| `git commit -m "fixed login"` | denied by PreToolUse; add a tag to the message (only `-m`/`--message`/`-F` text is checked) |

## Configure
`claim_verify.config.json` (or path in env `CLAIM_VERIFY_CONFIG`):
- `claim_words` - trigger words per language (`en`, `ko`; English always applies too).
- `evidence` - kind -> proof required in the turn: `tools` (tool names) or `bash` (regex on the command).
  Add your own kind, e.g. `"lint": {"bash": "ruff|eslint"}`. Unknown kinds are accepted unaudited.
- Bad config never disables the hook: it prints `claim-verify: bad config (...)` on stderr and falls back to the default for that key (settings merge key by key; an invalid regex drops only that entry). Config regexes are your responsibility - set a hook `timeout` in settings.json so a pathological pattern cannot hang a turn.
- Audit log: `~/.claim-verify/audit.jsonl` (override with env `CLAIM_VERIFY_LOG`).

## Test
`python test_claim_verify.py`

## Limits
- **Self-check, not enforcement:** this keeps an honest assistant honest; it does not stop a determined one (it can avoid the claim words or tag `[unverified]` everywhere). Treat the audit log as a signal, not proof.
- The `run` evidence is broad: any Bash/PowerShell call satisfies `[verified: run]`. Use `test`/`diff` for stricter claims.
- Korean words match as a word prefix, so a word like "해결책" also triggers "해결"; trim `claim_words.ko` if that bothers you.
- Commit messages built by shell substitution (`$(...)`) or read from stdin (`-F -`) are unknown before the command runs, so they cannot be checked.
- The audit log is never rotated; empty it from time to time.
- Only the last 2000 lines of the transcript's last 4 MB are read, and only the first 20 KB of a Bash command is inspected; a single turn longer than that may lose its earliest tool calls (a `[verified]` tag could then be flagged).
Keyword matching, not understanding: a negated claim ("not done") is still flagged, and a tag proves a
matching tool call ran, not that it passed. The hook never loops (`stop_hook_active`) and fails open on errors (with a stderr warning).

## Live check (Claude Code 2.1.337, `claude -p --model haiku`, project-level settings only)
- Reply `All done, the bug is fixed.` -> blocked once; the model retried with `[unverified]`; audit log `untagged_claim`.
- Reply `Fixed it. [verified: test]` with no test run -> blocked; the model corrected it to `[unverified]`; audit log `false_tag`.
- Reply `Fixed it. [unverified]` -> passed untouched, nothing logged.
- Not caught: claims phrased with words outside your list (e.g. "finished fixing") - extend `claim_words`.
- If you also have user-level hooks, they run alongside this one; test in isolation with `claude --setting-sources project`.
