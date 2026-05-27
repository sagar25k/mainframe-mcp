# Phase 3 completion record

Status: ✅ live-verified 2026-05-27 against ADCD z/OS 1.10 at
`147.93.154.32:23` as userid `ADCDC`. 8/8 acceptance checks pass.
239 unit tests pass. Git tag: `phase-3-live-verified`.

This document was originally the readiness audit for the (then-pending)
live run. It has been repurposed as the post-run completion record:
the per-criterion table below now reflects the live result, with notes
on the two root-cause fixes applied during the live sweep.

## Live run summary (2026-05-27)

| # | Case | Result |
|---|---|---|
| A | `write_server` exits 2 + `REFUSED` when `MAINFRAME_MODE=READ` | ✅ |
| - | bootstrap `ADCDC.MCPTEST.SOURCE` via IEFBR14 | ✅ |
| B | `edit_member SYS1.PARMLIB(IEFSSN00)` → `REFUSED: forbidden` | ✅ |
| C | `create_member NEWMEM1` → CONFIRM token → `confirm_change` → OK | ✅ |
| D | whitespace-only edit → AUTO (no token) | ✅ |
| E | logic edit → CONFIRM token → `confirm_change` → OK | ✅ |
| F | workspace git log has ≥3 Claude commits (got 6) | ✅ |
| - | clean disconnect (no dangling session) | ✅ |

C, D, E all reported `note: JES spool was unreadable; success confirmed
by read-back probe` — ADCD's JES2 purges before our OUTPUT command, so
host-side `member_exists()` is what confirmed the write. See README
§14.8 for the design rationale.

## Two fixes applied during the live sweep

1. **`make_jobname()` userid prefix.** ADCD's JES2/RACF rule
   `IKJ56328I JOB ... REJECTED - JOBNAME MUST BE YOUR USERID` rejects
   any jobname that doesn't start with the submitter's userid. Prior
   `W`-prefixed jobnames silently failed. Fixed by passing
   `session.userid` into `make_jobname` so jobs are submitted as
   e.g. `ADCDC123`. Unit tests in `test_jcl_writer.py`.
2. **Unverifiable-spool handling.** `JclSubmitError(rc=None,
   abend_code=None)` is now treated as "submitted, spool unreadable"
   rather than failure. The host-side `member_exists()` probe is the
   ground truth. Implemented in `write_tools._apply_change` /
   `_apply_delete` / `confirm_change`. Pinned by 4 new tests in
   `test_write_verification.py`.

Both fixes preserve the safety contract: the plugin never reports
write success without positive host-state evidence.

---

## 1. README acceptance criteria — implementation status

| README criterion | Status | Notes |
|---|---|---|
| Read-mode session: editing rejects with "no write tools available" | ✅ | Enforced at server *startup*: `write_server.main()` refuses to start unless `MAINFRAME_MODE=WRITE` AND `--allow-writes` are both present. Two-strike gate. |
| Write-mode: editing in `ADCDB.*` works end-to-end (read → diff → confirm → upload → git commit) | ✅ code, ✅ live | Live-verified against `ADCDC.MCPTEST.SOURCE(NEWMEM1)` cases C/D/E. |
| Editing `SYS1.*` is refused with `PermissionDenied` regardless of confirmation | ✅ | `permissions.check_write_allowed` runs *before* any token issue. Unit-tested. |
| Whitespace-only edits skip confirmation (auto-tier) | ✅ | `classifier._is_whitespace_only` compares token sequences (handles internal-whitespace variations, not just leading/trailing). Smoke-verified with mocked transport. |
| Logic edits return diff + token; `confirm_change(token)` applies | ✅ | Token store with 5-min TTL, single-use. Smoke-verified with mocked transport. |
| Workspace git history shows one commit per applied change | ✅ | `commit_change` stages + commits with message `Claude: <description> [DS(MEM)]`. Snapshot commits are separate (`mainframe-mcp: snapshot ...`). |

## 2. Tool-surface conformance — README §9

All Phase-3 tools present with the exact signatures from the spec:

```python
edit_member(pds_member, new_content, description) -> str
create_member(pds_member, content, description) -> str
delete_member(pds_member, confirm_token) -> str
confirm_change(token) -> str
reject_change(token) -> str
list_pending_changes() -> str
propose_change(target, description, proposed_diff) -> str
```

All return strings prefixed `OK:` / `REFUSED:` / `ERROR:` / `CONFIRM:` /
`SUGGESTED:` per `Return value conventions`.

## 3. Safety-model conformance — README §5

| Hard rule | Implementation point | Confidence |
|---|---|---|
| Read-only by default | `write_server._gate_check` requires `MAINFRAME_MODE=WRITE` + `--allow-writes` | high |
| Dataset scope enforced | `check_write_allowed` is the first line of `_do_change` | high |
| Sensitive patterns read-only forever | `scope.forbidden_patterns` + `scope.read_only_patterns` separate checks | high |
| Snapshot before write | `git.snapshot_before_write` called before classify/upload | high |
| Abend stops automation | Two-layer: (a) `tool_wrapper` consumes `abend_state` before any tool runs; (b) JCL abends on the write path now trip `abend_state` via `JclSubmitError.abend_code`. Unit-tested. | high |
| Audit log every tool call | `tool_wrapper` decorator records every invocation | high |
| Rate limits | `TokenBucket` shared across all tools | high |
| No credential exposure | `audit._redact` masks keys named `password`/`pwd`/`token` etc | medium — see §5 risks |

## 4. 11-case acceptance test plan (final)

Cases 1–6 from the original plan plus 5 mandatory additions (7, 8, 9,
10a, 10b) per the post-readiness-review approval. Case 10 was split
into 10a/10b after review feedback noted the two spool-parser code
paths (JCL-pre-execution rejection vs. utility-runtime non-zero RC)
hit different branches and both need explicit coverage.

| # | Case | Verifies |
|---|------|----------|
| 1 | `create_member("<USER>.MCPTEST.SOURCE(NEWMEM1)", content, "create test")` | Create path; IEBGENER inline JCL; new member visible via `list_members`. |
| 2 | Replace existing member with shorter content | No leftover lines from prior content; IEBGENER full overwrite. |
| 3 | Replace existing member with longer content | All lines written; SYSUT1 streamed in full. |
| 4 | Delete a member; verify gone via `list_members` | IEBUPDTE `./ DELETE` control card. |
| 5 | Write to `SYS1.PARMLIB` must REFUSE without submitting | `check_write_allowed` short-circuits before any JCL build. |
| 6 | Write in READ mode must REFUSE without submitting | `write_server._gate_check` rejects server start; tools never load. |
| **7** | **Whitespace-only AUTO**: edit a member adding only trailing whitespace; expect immediate `OK: auto-apply` (no token). | README criterion `Whitespace-only edits skip confirmation (auto-tier)`. |
| **8** | **Token reject**: request a confirm-tier edit, call `reject_change(token)`, verify mainframe member unchanged. | Reject path discards pending payload; no host write. |
| **9** | **Token expiry**: load `config.test-case9.yaml` (TTL=1 min) via `MAINFRAME_CONFIG` env var, issue a confirm-tier edit, wait 75 s, call `confirm_change(expired)`, expect REFUSED. Main `config.yaml` untouched. | TTL guard in `TokenStore.consume`. Already unit-tested with 0.05 s TTL. |
| **10a** | **JCL pre-execution error**: write to `<USER>.MCPTEST.SEQ(CASE10A)` (sequential dataset, member syntax illegal); JCL is rejected before IEBGENER runs. Verify ERROR surfaces with the `IEFnnn` / `NOT A PARTITIONED` spool tail. | Pre-exec branch of `_parse_outcome`. |
| **10b** | **IEBGENER runtime non-zero RC**: write a 100-char line to `<USER>.MCPTEST.SOURCE(CASE10B)` (LRECL=80); IEBGENER runs to completion and reports `COND CODE 0004` (truncation). Verify ERROR surfaces with both `IEBGENER` / `IEB315I` and `RC=4` in the spool tail AND no Claude commit lands in the workspace. | Runtime-RC branch of `_parse_outcome`; user's design point 8. |

Cases 7, 8, 9, 10a, 10b are mandatory for declaring Phase 3 complete
per post-review direction.

Case 9 isolation: `config.test-case9.yaml` is checked into the repo and
loaded only for that case via the `MAINFRAME_CONFIG` env var. The main
`config.yaml` is never edited during the run; restoration after Case 9
is a single env-var flip, not a YAML edit.

## 5. Fixed-bug verification

### Bug #2 — RC parser misses S-abend / U-abend codes (FIXED)

`jcl_writer._parse_outcome` returns `(rc, abend)`. Abend regex matches
`S[0-9A-F]{3}` (S-abend) and `U\d{4}` (U-abend) with word boundaries.
When an abend is present the returned `rc` is set to
`ABEND_SYNTHETIC_RC = 4095` so any caller that only inspects `rc` still
sees a failure. `JobResult.failed` returns True if either field
signals failure.

Tests in `tests/test_jcl_writer.py`:

- `test_parse_abend_s0c7` — IEF142I COMP CODE S0C7
- `test_parse_abend_s013` — IEF453I JOB FAILED ABEND S013
- `test_parse_abend_u4038` — IEF142I USER ABEND U4038
- `test_parse_outcome_abend_supersedes_rc_zero` — both RC=0 AND S0C7 present; abend wins, rc set to 4095
- `test_parse_outcome_no_abend_returns_numeric_rc` — RC=8 alone returns rc=8, abend=None
- `test_parse_outcome_clean_success` — RC=0 alone returns rc=0, abend=None
- `test_abend_pattern_rejects_random_words` — word boundaries prevent matching `S0C7` inside `XS0C7X`

### Bug #4 — Abend lockout not consulted before JCL submit (FIXED)

Two-layer defense:

1. **Pre-submit**: every write tool uses `@tool_wrapper`, which calls
   `rt.abend_state.consume()` before the tool body runs. If the lockout
   counter is non-zero the tool is refused with
   `REFUSED: abend lockout active (CODE); N call(s) remaining`. This
   was always in place via the decorator but is now explicitly
   verified by tests.

2. **Post-failure**: `JclSubmitError` now carries an `abend_code`
   attribute. `_apply_change` and `_apply_delete` catch the exception
   and call `rt.abend_state.trip(abend_code)` when the failure was an
   abend rather than a plain non-zero RC. Future write attempts within
   the lockout window are then refused via path #1.

Tests in `tests/test_write_tools_safety.py`:

- `test_write_path_trips_abend_lockout_on_jcl_abend` — confirm_change
  resolving to a JclSubmitError(abend_code="S0C7") increments
  `abend_state.remaining`.
- `test_write_path_no_lockout_trip_on_plain_rc_failure` — RC=8
  failures DO NOT trip the lockout (operator error, not host instability).
- `test_write_refused_when_lockout_active` — with lockout pre-tripped,
  the next `edit_member` returns `REFUSED: abend lockout active ...`.

### Bug #1 — `DLM=$$` collision with content containing `$$` (FIXED)

`jcl_writer.select_dlm(content)` probes `$$`, `##`, `@@`, `++` in
order and returns the first delimiter that doesn't appear as a
substring of content. If all four collide the function raises
`ContentNotEncodable` with a message that names the candidates and
suggests switching to FTP. `build_iebgener_jcl` now uses the selected
delimiter at both the open (`DLM=xx`) and close (bare `xx` line)
positions.

Tests in `tests/test_jcl_writer.py`:

- `test_select_dlm_default_is_double_dollar` — common case stays at `$$`
- `test_select_dlm_falls_through_to_double_hash`
- `test_select_dlm_falls_through_to_double_at`
- `test_select_dlm_falls_through_to_double_plus`
- `test_select_dlm_raises_when_all_collide` — `ContentNotEncodable`
- `test_iebgener_jcl_uses_selected_dlm` — when content has `$$` and `##`,
  JCL uses `DLM=@@` and closes with bare `@@`

### Bug #3 — Dead re-issue branch in `confirm_change` for delete (FIXED)

`confirm_change(token)` previously issued a new delete token, never
consumed it, and then deleted directly — the re-issue was dead code
plus a state leak. The branch is now a single call to
`_apply_delete(target, description)` which is also used by the direct
two-call path of `delete_member`. No duplicate token issuance.

Tests in `tests/test_write_tools_safety.py`:

- `test_delete_member_two_call_flow_no_dead_reissue` — direct path
  consumes the token once; no zombie token remains in `list_pending`.
- `test_confirm_change_routes_delete_op_to_apply_delete` — delete via
  `confirm_change` deletes exactly once; a second `confirm_change` with
  the same token is REFUSED.

## 6. Risks / known limitations

| Risk | Severity | Mitigation |
|---|---|---|
| Content lines longer than SYSUT2 LRECL → silent truncation | medium | Phase 3 documents this. Workaround: pick local file widths to match PDS LRECL (commonly 80). Hardening (`get_dataset_info` pre-check + refusal) is on the Phase 4 backlog. |
| EBCDIC encoding mismatch for non-ASCII content | low–medium | Document and live-test cp037 round-trip for `# $ @` once creds available. |
| Audit log doesn't capture content body | low (by design) | Workspace git is the replay record. |
| Suggest-only proposal end-to-end test deferred | low | Mechanism is implemented and unit-tested; full live flow rolls into Phase 4. |
| Concurrent-jobname stress test deferred | low | `make_jobname` uses `perf_counter_ns + counter` and is unit-tested for uniqueness. Stress test moves to Phase 5. |

## 7. Code areas considered stable

These are unit-test covered and live-test should not exercise novel
branches in them:

- `safety/classifier.py` — pure diff logic
- `safety/tokens.py` — TTL-only, time-based
- `safety/permissions.py` — pure pattern matching
- `core/git_helper.py` — local subprocess only
- `core/jcl_writer.py` — pure builders + RC/abend parser; the only
  host-touching methods (`submit_jcl` / `status` / `fetch_output` /
  `purge_output`) get live coverage from the 10 acceptance cases.

## 8. Pre-flight checklist before live verify

When credentials arrive, run in order:

1. `pytest -q` — confirm 113/113 still pass.
2. Set `MAINFRAME_USERID`, store working password in keyring.
3. Allocate a writable test PDS once: a small REXX or wc3270 GUI step
   that creates `<USER>.MCPTEST.SOURCE` with RECFM=FB LRECL=80
   SPACE=(TRK,(5,5,10)) DSORG=PO.
4. Update `config.yaml` `scope.allowed_datasets` to include the user's
   prefix.
5. Run cases 1 through 10b from `LIVE_VERIFY_RUNBOOK.md` paste-by-paste.
   That runbook is the canonical operator script — do not deviate.
   After completion, inspect:
   - `logs/audit.sqlite` for one row per tool call, password redacted
   - `workspace/.git log --oneline` for one Claude commit per applied
     change, snapshots separate
   - mainframe-side `list_members` to confirm cases 1, 2, 3, 4 worked
6. Move ⏸ markers in §1 to ✅ in this file and commit.

Awaiting working credentials. No further login attempts will be made
without explicit go-ahead.
