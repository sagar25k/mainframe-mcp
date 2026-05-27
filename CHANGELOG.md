# Changelog

## v1.0.0 — Initial release (2026-05-27)

Three-server MCP plugin for IBM z/OS mainframes — read-only, write,
and test modes — with three-tier autonomy, audit logging, dataset
scope enforcement, abend lockout, snapshot-before-write, write
verification via host-state read-back, and a password retry cap.

### Verified phases

- **Phase 1 — Read-only TN3270 MCP server.** Live-verified against
  IBM ADCD z/OS 1.10 as userid ADCDC. Session lifecycle (connect,
  login, ISPF navigation, disconnect), screen reading, abend
  detection.
- **Phase 2 — Dataset reads.** Dual transport (ISPF 3.4 scrape + FTP)
  with reachability probe and fallback. Live-verified against the
  same host.
- **Phase 3 — Write operations with three-tier autonomy.**
  Live-verified 8/8 acceptance cases (tag `phase-3-live-verified`):
  READ-mode gate refusal, SYS1.\* scope refusal, create/edit (AUTO,
  CONFIRM, SUGGEST tiers), confirmation token lifecycle, workspace
  git history, clean disconnect.

### Partially verified phases

- **Phase 4 — Job submission and monitoring.** Code complete. 1/12
  live cases verified (READ-mode gate refusal). Remaining 11 cases
  deferred pending uninterrupted ADCD login window. 40 unit tests
  cover the deferred-case code paths; the gap is environmental, not
  a code blocker.
- **Phase 5 — Testing automation.** Code complete with 23/23
  offline acceptance sweep passing via `scripts/phase5_verify.py`
  (mock-session record/replay, ignore-pattern masking, baseline CRUD,
  delete CONFIRM lifecycle, corruption resilience). The single live
  runbook case — capturing a real ADCD ISPF banner with a time-of-day
  ignore region — is deferred to the same future live window as the
  remaining Phase 4 cases. 51 unit tests cover the offline mechanism.

### Safety bugs found and fixed during live verification

Three real safety-relevant bugs surfaced only when the plugin met a
real host, not in offline testing. All three are pinned by regression
tests so they cannot return silently:

1. **rc-None tolerance in `_submit_and_verify`** — would have falsely
   reported write success when JES2 purged the spool before the
   plugin could parse a return code. Fixed by treating
   `JclSubmitError(rc=None, abend_code=None)` as "submitted, JES
   spool unreadable" and falling through to a `member_exists()`
   ground-truth probe. Host state is now authoritative; JES output
   is best-effort diagnostic. README §14.8.
2. **Bare-word "ABEND" false positive in `detect_abend`** — would
   have frozen legitimate work the first time a screen contained
   the word "ABEND" in a non-failure context (a PDS member named
   ABEND, a help-text mention, a JES rejection message about a job
   whose jobname happened to be ABEND). Fixed by requiring a
   structural context marker (IEF450I / IEF472I / "JOB FAILED" /
   "COMPLETION CODE" / "STEP ABENDED" / etc.) alongside the bare
   word. Exact-code and Sxxx/Uxxxx regex paths still fire
   unconditionally. README §14.8 + `safety/abend.py` docstring.
3. **JES2/RACF jobname-prefix rule on ADCD** — internally-generated
   `make_jobname()` jobnames were silently rejected with
   `IKJ56328I JOB ... REJECTED - JOBNAME MUST BE YOUR USERID`. Fixed
   by passing the session userid into `make_jobname` so jobnames
   are always 8-char userid-prefixed hex. README §7a.1.

### Testing

- **260 unit tests passing.**
- Offline acceptance sweeps:
  - `scripts/phase3_verify.py` — 8/8 (was live; runs offline-style
    when the host is unavailable).
  - `scripts/phase5_verify.py` — 23/23 offline, mock-session.
- Live acceptance:
  - Phase 3: 8/8 (tag `phase-3-live-verified`).
  - Phase 4: 1/12 (READ-mode gate).

### Known environmental requirements (host-side)

Documented in README §7a — none are plugin bugs:

- **§7a.1** JES2/RACF rule: JOB-card jobnames must start with the
  submitter's userid. Plugin's internally-generated jobnames comply;
  user-supplied JCL members must too.
- **§7a.2** Aggressive JES2 spool purge on z/OS 1.10. Plugin handles
  via host-state read-back verification (§14.8).
- **§7a.3** TSO session-table saturation from accumulated dirty
  disconnects. In-band `force_cleanup()` tries recovery; only host
  TSO timeout or operator-console `F TSO,USER=<userid>,LOGOFF`
  clears full saturation.

### Acknowledged future work

Tracked in README §14.10. None are correctness blockers; all are
quality-of-life or completeness improvements for the live
verification surface. Highlights:

- Phase 4 + Phase 5 remaining live cases — pending host availability.
- `cleanup_pds` RC verification — currently fire-and-forget.
- Run-ID-suffixed bootstrap PDS names — eliminates §14.9 residue.
- Idempotent bootstrap for PDS-exists-empty case.

### Tags

- `phase-3-live-verified` (commit f5cbc1b) — Phase 3 8/8 live pass.
- `v1.0.0` (this release).
