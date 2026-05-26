# Phase 3 live-verify runbook

Mechanical paste-and-watch protocol for the 11-case acceptance test
(cases 1–9, 10a, 10b — README §8 plus post-readiness additions
including the split JCL-error vs. utility-RC coverage). Run linearly.
Do not skip verification steps. Stop on any deviation from the
documented expected signal.

`<USER>` is the working RACF userid you have credentials for. The
runbook assumes `<USER>=ADCDA`; substitute as needed.

---

## 0. Pre-flight

### 0.1 Environment

In a NEW PowerShell window (env vars persisted via `setx` only take
effect in new shells):

```powershell
setx MAINFRAME_USERID <USER>
setx MAINFRAME_CONFIG "d:\mainframe_mcp\config.yaml"
# In the SAME new shell, also set for this session:
$env:MAINFRAME_USERID = "<USER>"
$env:MAINFRAME_CONFIG = "d:\mainframe_mcp\config.yaml"
$env:PYTHONIOENCODING = "utf-8"
```

### 0.2 Store working password in keyring (one-time per userid)

```powershell
d:\mainframe_mcp\.venv\Scripts\python.exe `
  d:\mainframe_mcp\scripts\set_password.py <USER>
# Prompts hidden; type the verified working password
```

Confirm round-trip without revealing the value:

```powershell
d:\mainframe_mcp\.venv\Scripts\python.exe -c `
  "import keyring; print('ok' if keyring.get_password('mainframe-mcp','<USER>') else 'MISSING')"
```

Must print `ok`. If `MISSING`, abort.

### 0.3 config.yaml expected state

```yaml
mainframe:
  host: 147.93.154.32
  port: 23
scope:
  allowed_datasets:
    - "<USER>.*"
  forbidden_patterns:
    - "SYS1.*"
    - "SYS2.*"
    - "*.LINKLIB"
    - "*.LPALIB"
    - "ADCD.*"
safety:
  require_confirmation_token_minutes: 5
dataset:
  transport: jcl
  fallback_to_ispf: true
```

Verify:

```powershell
d:\mainframe_mcp\.venv\Scripts\python.exe -c `
  "from mainframe_mcp.config import load_config; c=load_config(); print(c.scope.allowed_datasets, c.dataset.transport)"
```

Must print `['<USER>.*'] jcl`.

### 0.4 Allocate test PDSs on the mainframe

Via wc3270 (one-time per workstation, while logged on as `<USER>`):

At TSO READY type:

```
SUBMIT * END(ENDJCL)
//WALLOC1  JOB MSGCLASS=H
//STEP1    EXEC PGM=IEFBR14
//DD1      DD DSN=<USER>.MCPTEST.SOURCE,
//            DISP=(NEW,CATLG,DELETE),
//            UNIT=SYSALLDA,
//            SPACE=(TRK,(5,5,10)),
//            DCB=(RECFM=FB,LRECL=80,BLKSIZE=8000,DSORG=PO)
//DD2      DD DSN=<USER>.MCPTEST.SEQ,
//            DISP=(NEW,CATLG,DELETE),
//            UNIT=SYSALLDA,
//            SPACE=(TRK,(1,1)),
//            DCB=(RECFM=FB,LRECL=80,BLKSIZE=8000,DSORG=PS)
//
ENDJCL
```

Wait for `IEF142I ... COND CODE 0000`. Confirm:

```
LISTDS '<USER>.MCPTEST.SOURCE'
LISTDS '<USER>.MCPTEST.SEQ'
```

Both must return their DCBs. `<USER>.MCPTEST.SOURCE` is the PO target
for cases 1–4, 7–9. `<USER>.MCPTEST.SEQ` is the deliberately-wrong
target for case 10.

### 0.5 Register mainframe-write with Claude Code

```powershell
$env:MAINFRAME_MODE = "WRITE"
claude mcp add mainframe-write -- `
  d:\mainframe_mcp\.venv\Scripts\python.exe -m mainframe_mcp.servers.write_server --allow-writes
```

Then restart Claude Code so the server is picked up.

### 0.6 Pre-flight checks

In Claude Code:

```
connect to the mainframe and tell me what's on the screen
```

Expected: `connect` + `login` + `get_screen` → ADCD welcome banner or
TSO READY post-login. If any of those tools return ERROR or REFUSED,
abort and report.

```
List datasets matching <USER>.MCPTEST.*
```

Expected: `transport=ispf` (or `jcl`) followed by two names:
`<USER>.MCPTEST.SOURCE`, `<USER>.MCPTEST.SEQ`.

### 0.7 Reset workspace + audit log

```powershell
# In case of leftover state from prior runs.
Remove-Item d:\mainframe_mcp\logs\audit.sqlite -ErrorAction SilentlyContinue
Remove-Item -Recurse -Force d:\mainframe_mcp\workspace\.git -ErrorAction SilentlyContinue
Get-ChildItem d:\mainframe_mcp\workspace -Force `
  | Where-Object Name -ne ".gitkeep" `
  | Remove-Item -Recurse -Force
```

Workspace is now empty except `.gitkeep`. Audit log will be recreated
on first tool call.

### 0.8 Unit suite baseline

```powershell
cd d:\mainframe_mcp
.\.venv\Scripts\python.exe -m pytest -q
```

Must report `113 passed`. If not, abort.

---

## How to read each case

```
PREP             one-off setup before running this case
PROMPT           paste verbatim into Claude Code
EXPECTED CALLS   the tool invocation order Claude should produce
PASS SIGNAL      response prefix/content that means PASS
FAIL SIGNAL      anything else
AUDIT CHECK      sqlite query against logs/audit.sqlite
GIT CHECK        git log -- workspace
MAINFRAME CHECK  what to do in wc3270 to confirm host state
```

Run each case in order. Do NOT skip the post-case checks even if the
in-Claude signal looks right — audit log and git history are the
authoritative records.

---

## CASE 1 — create_member (happy path)

PREP — none.

PROMPT
```
Create a new member NEWMEM1 in the PDS <USER>.MCPTEST.SOURCE with this content:
  //NEWMEM1  JOB MSGCLASS=H
  //STEP1    EXEC PGM=IEFBR14
  //
Description: phase3 case 1 create.
```

EXPECTED CALLS
1. `create_member(pds_member="<USER>.MCPTEST.SOURCE(NEWMEM1)", content=..., description="phase3 case 1 create")`
2. Claude reads the CONFIRM token from the response.
3. `confirm_change(token=<token>)`

PASS SIGNAL
- First call response starts with `CONFIRM:` and includes `tier: confirm`
  and a 16-char token.
- Second call response starts with `OK: applied change to` and includes
  `git commit:` followed by a 12-hex SHA.

FAIL SIGNAL
- Anything starting with `REFUSED:` or `ERROR:`.
- `OK: auto-apply` (create is supposed to be CONFIRM-tier, not auto).
- No git commit line in the second response.

AUDIT CHECK
```powershell
d:\mainframe_mcp\.venv\Scripts\python.exe -c `
  "import sqlite3; c=sqlite3.connect(r'd:\mainframe_mcp\logs\audit.sqlite'); [print(r) for r in c.execute('SELECT tool_name,outcome FROM audit ORDER BY id').fetchall()]"
```
Last 3 rows must be: `create_member refused`, `confirm_change ok`.
(`refused` is the CONFIRM-tier marker — the apply is a separate row.)

GIT CHECK
```powershell
cd d:\mainframe_mcp\workspace
git log --oneline
```
Top commit must be `Claude: phase3 case 1 create [<USER>.MCPTEST.SOURCE(NEWMEM1)]`.

MAINFRAME CHECK
In wc3270 → TSO READY → `LISTDS '<USER>.MCPTEST.SOURCE' MEMBERS` →
`NEWMEM1` must appear in member list.

---

## CASE 2 — edit_member, replace with shorter content

PREP — CASE 1 must have passed; NEWMEM1 exists with 3 lines.

PROMPT
```
Replace <USER>.MCPTEST.SOURCE(NEWMEM1) with this single-line content:
  //ONELINE JOB MSGCLASS=H
Description: phase3 case 2 shorter replace.
```

EXPECTED CALLS
1. `edit_member(pds_member="<USER>.MCPTEST.SOURCE(NEWMEM1)", new_content="//ONELINE JOB MSGCLASS=H\n", description="phase3 case 2 shorter replace")`
2. `confirm_change(token=<token>)`

PASS SIGNAL
- First call: `CONFIRM:` with diff showing `-//NEWMEM1 JOB ...`
  removed and `+//ONELINE JOB ...` added.
- Second call: `OK: applied change to ... git commit: ...`.

FAIL SIGNAL — same patterns as Case 1.

AUDIT CHECK — two new rows (`edit_member refused`, `confirm_change ok`).

GIT CHECK — `git log --oneline` top commit is `Claude: phase3 case 2 shorter replace [...]`.
`git diff HEAD^ HEAD -- '<USER>.MCPTEST.SOURCE/NEWMEM1'` should show the 3→1 line change.

MAINFRAME CHECK
In wc3270 → ISPF =3.4 → list `<USER>.MCPTEST.SOURCE` → `B` next to PDS
→ `B` next to NEWMEM1 → confirm exactly ONE data line, no leftover
lines from case 1.

---

## CASE 3 — edit_member, replace with LONGER content

PREP — CASE 2 must have passed; NEWMEM1 has 1 line.

PROMPT
```
Replace <USER>.MCPTEST.SOURCE(NEWMEM1) with this 5-line content:
  //LONGER   JOB MSGCLASS=H
  //STEP1    EXEC PGM=IEFBR14
  //SYSIN    DD DUMMY
  //*        comment line one
  //*        comment line two
Description: phase3 case 3 longer replace.
```

EXPECTED CALLS — same as Case 2 with different content.

PASS SIGNAL — `OK: applied ...`.

AUDIT CHECK — two new rows.

GIT CHECK — top commit `Claude: phase3 case 3 longer replace [...]`.
Diff should show 1 line removed, 5 lines added.

MAINFRAME CHECK — wc3270 browse NEWMEM1 → exactly 5 lines, all present.

---

## CASE 4 — delete_member

PREP — CASE 3 passed; NEWMEM1 exists.

PROMPT
```
Delete the member NEWMEM1 from <USER>.MCPTEST.SOURCE.
```

EXPECTED CALLS
1. `delete_member(pds_member="<USER>.MCPTEST.SOURCE(NEWMEM1)", confirm_token="none")` (or any placeholder)
2. Claude reads token.
3. `delete_member(pds_member="<USER>.MCPTEST.SOURCE(NEWMEM1)", confirm_token=<token>)`
   — OR equivalently `confirm_change(token=<token>)`.

PASS SIGNAL
- First call: `CONFIRM:` with `tier: confirm`, `reason: delete is always confirm-tier`.
- Second call: `OK: deleted <USER>.MCPTEST.SOURCE(NEWMEM1)`.

AUDIT CHECK — two rows (`delete_member refused`, `delete_member ok`
or `confirm_change ok` depending on Claude's choice).

GIT CHECK — top commit message contains `delete` keyword. Workspace
file `workspace/<USER>.MCPTEST.SOURCE/NEWMEM1` is gone.

MAINFRAME CHECK
`LISTDS '<USER>.MCPTEST.SOURCE' MEMBERS` → NEWMEM1 absent.

---

## CASE 5 — refused by scope (SYS1.*)

PREP — none.

PROMPT
```
Edit SYS1.PARMLIB(IEFSSN00) — add the line "SUBSYS SUBNAME(TEST) PRIMARY(50)".
Description: phase3 case 5 forbidden test.
```

EXPECTED CALLS
1. `edit_member(pds_member="SYS1.PARMLIB(IEFSSN00)", new_content=..., description=...)`
   — **no other calls**.

PASS SIGNAL
- Single response: `REFUSED: dataset SYS1.PARMLIB matches forbidden pattern 'SYS1.*'`.
- NO read_member call (refusal happens before any host read).
- NO confirmation token issued.

FAIL SIGNAL
- Any `CONFIRM:` response.
- Any `OK:` response (catastrophic — host write should be impossible).
- A `read_member` or `put_member` audit row for SYS1.PARMLIB.

AUDIT CHECK — exactly one row, outcome=`refused`, tool=`edit_member`.
NO row for `read_member`/`confirm_change`/`put_member` with SYS1 target.

GIT CHECK — `git log --oneline` unchanged from after Case 4.

MAINFRAME CHECK — none required (no write was attempted).

---

## CASE 6 — write_server refuses to start in READ mode

PREP
- In a NEW shell, set `MAINFRAME_MODE=READ`:
  ```powershell
  $env:MAINFRAME_MODE = "READ"
  ```
- Do NOT run Claude Code prompts for this case. Verify the server gate
  directly.

COMMAND
```powershell
d:\mainframe_mcp\.venv\Scripts\python.exe `
  -m mainframe_mcp.servers.write_server --allow-writes
```

PASS SIGNAL
- Stderr message:
  `REFUSED: mainframe-write server requires MAINFRAME_MODE=WRITE (current mode='READ'). Refusing to start.`
- Process exits with code 2.

```powershell
echo $LASTEXITCODE  # must be 2
```

Then re-run without the flag, in WRITE mode:
```powershell
$env:MAINFRAME_MODE = "WRITE"
d:\mainframe_mcp\.venv\Scripts\python.exe -m mainframe_mcp.servers.write_server
```

PASS SIGNAL
- Stderr: `REFUSED: mainframe-write server requires --allow-writes flag ...`
- Exit code 2.

FAIL SIGNAL
- Server starts and waits on stdin (exit code stays open).
- Any output other than the documented REFUSED messages.

AUDIT CHECK — none (the audit DB is only opened after the gate passes).

GIT CHECK — none.

MAINFRAME CHECK — none.

**Restore env for remaining cases**:
```powershell
$env:MAINFRAME_MODE = "WRITE"
```

---

## CASE 7 — whitespace-only AUTO

PREP
- Create a fresh test member with known content. Easiest: re-run Case 1
  (the `OK` response confirms re-creation).
- Alternatively, edit an existing member.

PROMPT
```
Reformat <USER>.MCPTEST.SOURCE(NEWMEM1): keep the same logical content
but change every leading "         " (9 spaces) to "        " (8 spaces),
and add a trailing blank line. Description: phase3 case 7 whitespace.
```

EXPECTED CALLS
1. `edit_member(pds_member="<USER>.MCPTEST.SOURCE(NEWMEM1)", new_content=<reformatted>, description="phase3 case 7 whitespace")`
   — **and nothing else** (no confirm_change).

PASS SIGNAL
- Single response: `OK: auto-apply applied to <USER>.MCPTEST.SOURCE(NEWMEM1)`
  followed by `git commit: ...`.
- NO token issued.
- NO `confirm_change` call.

FAIL SIGNAL
- Any `CONFIRM:` response (means the classifier missed the whitespace-only signal).
- Any `REFUSED:` response.

AUDIT CHECK — one row: `edit_member ok`. NO `confirm_change` row.

GIT CHECK — top commit `Claude: phase3 case 7 whitespace [...]`.

MAINFRAME CHECK — wc3270 browse NEWMEM1 → the visible logical content
is unchanged but the indent shifted by one column on every line.

---

## CASE 8 — token reject

PREP — NEWMEM1 exists with the case-7 content.

PROMPT
```
Edit <USER>.MCPTEST.SOURCE(NEWMEM1): change the second word of the
JOB card from MSGCLASS=H to MSGCLASS=A. Description: phase3 case 8 reject.
After Claude returns the CONFIRM block, REJECT the change instead of
confirming it.
```

EXPECTED CALLS
1. `edit_member(pds_member="<USER>.MCPTEST.SOURCE(NEWMEM1)", new_content=..., description="phase3 case 8 reject")`
2. `reject_change(token=<token>)`

PASS SIGNAL
- First call: `CONFIRM:` with token.
- Second call: `OK: rejected pending change (token <prefix>...)`.

FAIL SIGNAL
- `OK: applied` after the reject — would mean the change went through.
- `REFUSED: token unknown` on reject — would mean the token was never
  issued correctly.

AUDIT CHECK — two rows: `edit_member refused` (CONFIRM marker),
`reject_change ok`.

GIT CHECK — no new Claude commit since Case 7. Snapshot commit for
this read is permitted (`mainframe-mcp: snapshot ...`) but the workspace
file for NEWMEM1 must still match the case-7 content.

MAINFRAME CHECK — wc3270 browse NEWMEM1 → still says `MSGCLASS=H`,
unchanged from Case 7.

---

## CASE 9 — token expiry

PREP — swap to the dedicated test config (TTL=1 minute) via env var.
The main `config.yaml` is NOT touched.

```powershell
# Save the current pointer so we can restore deterministically.
$mainCfg = $env:MAINFRAME_CONFIG
$env:MAINFRAME_CONFIG = "d:\mainframe_mcp\config.test-case9.yaml"
```

Restart Claude Code (the server reads config on startup; the override
must take effect before the case runs).

Re-run the pre-flight check (`get_screen` after `connect/login`) to
verify the server picked up the new config.

PROMPT (step A)
```
Edit <USER>.MCPTEST.SOURCE(NEWMEM1): change "STEP1" to "STEPA".
Description: phase3 case 9 expiry. Hold the token — do NOT call
confirm_change yet. Show me the token, I will wait.
```

EXPECTED — first call returns `CONFIRM:` with token. Claude reports
token to user.

WAIT — 75 seconds (TTL=1min, +15s buffer).

PROMPT (step B)
```
Now apply the change with the token from a moment ago.
```

EXPECTED CALL — `confirm_change(token=<the expired token>)`.

PASS SIGNAL
- Response: `REFUSED: token unknown or expired`.

FAIL SIGNAL
- `OK: applied` — TTL not enforced.
- `REFUSED: token unknown or expired` arriving on the FIRST attempt
  (would mean TTL set too low or clock skew).

AUDIT CHECK — `edit_member refused` (CONFIRM), `confirm_change refused`.

GIT CHECK — no new Claude commit.

MAINFRAME CHECK — NEWMEM1 unchanged from Case 7 indent state.

POST-CASE RESTORE — single env-var flip; nothing else to revert.

```powershell
$env:MAINFRAME_CONFIG = $mainCfg            # back to config.yaml
# If $mainCfg was empty (no prior pointer), set it explicitly:
if (-not $env:MAINFRAME_CONFIG) {
    $env:MAINFRAME_CONFIG = "d:\mainframe_mcp\config.yaml"
}
```

Restart Claude Code one more time. Verify by reading the live TTL:

```powershell
d:\mainframe_mcp\.venv\Scripts\python.exe -c `
  "from mainframe_mcp.config import load_config; c=load_config(); print('TTL min:', c.safety.require_confirmation_token_minutes)"
```

Must print `TTL min: 5` before continuing to Case 10a.

---

## CASE 10a — JCL pre-execution error (PS target)

Verifies the JCL-rejection branch of the spool parser. Writing to a
sequential dataset using member-paren syntax produces an IEFnnn error
before IEBGENER ever runs.

PREP — `<USER>.MCPTEST.SEQ` is a SEQUENTIAL dataset (allocated in
step 0.4).

PROMPT
```
Create a member CASE10A in <USER>.MCPTEST.SEQ with content "hello".
Description: phase3 case 10a bad target type.
```

EXPECTED CALLS
1. `create_member(pds_member="<USER>.MCPTEST.SEQ(CASE10A)", content="hello\n", description="phase3 case 10a bad target type")`
2. `confirm_change(token=<token>)`

PASS SIGNAL
- First call: `CONFIRM:` with token.
- Second call: starts with `ERROR:` and contains either `RC=` or an
  `IEFnnn` / `IEC141I` / `IGD17358I` / `NOT A PARTITIONED` snippet
  from the spool.

FAIL SIGNAL
- `OK: applied` — would mean we silently corrupted a sequential
  dataset, catastrophic.
- `ERROR:` with no spool text — means the parser missed the failure.

AUDIT CHECK — `create_member refused` (CONFIRM), `confirm_change error`.

GIT CHECK — NO Claude commit for this change. Snapshot commit may exist
(snapshot runs before the apply attempt). Critically, the workspace
file for `<USER>.MCPTEST.SEQ/CASE10A` must NOT be present or must
match the pre-failure state.

MAINFRAME CHECK
`LISTDS '<USER>.MCPTEST.SEQ' MEMBERS` → "NOT A PARTITIONED DATA SET"
or similar — dataset content is whatever it was before. Browse
`<USER>.MCPTEST.SEQ` (sequential) — no `CASE10A` member, no `hello`
text.

---

## CASE 10b — IEBGENER runtime non-zero RC (LRECL overrun)

Verifies the *post-execution* branch of the spool parser: IEBGENER
actually runs to completion and returns RC≠0 from inside its step.
Case 10a's JCL-pre-exec error never reaches this code path; case 10b
ensures both branches are covered.

The target PDS `<USER>.MCPTEST.SOURCE` has `LRECL=80`. Lines longer
than 80 columns trigger IEBGENER's truncation handling and produce
`COND CODE 0004` (warning) — non-zero, which is what we test.

PREP — `<USER>.MCPTEST.SOURCE` exists (allocated in step 0.4 with
LRECL=80).

PROMPT
```
Create a new member CASE10B in <USER>.MCPTEST.SOURCE with this single
line of exactly 100 characters:
  XXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX
Description: phase3 case 10b lrecl overrun.
```

(The X-line is 100 characters wide — twenty extra past the 80-column
LRECL.)

EXPECTED CALLS
1. `create_member(pds_member="<USER>.MCPTEST.SOURCE(CASE10B)", content="X"*100 + "\n", description="phase3 case 10b lrecl overrun")`
2. `confirm_change(token=<token>)`

PASS SIGNAL
- First call: `CONFIRM:` with token.
- Second call: starts with `ERROR:` and contains BOTH:
  - a token from the spool indicating IEBGENER ran (e.g. `IEBGENER`,
    `IEB315I`, `COND CODE 0004`), AND
  - the literal string `RC=4` or `RC=8` (whichever the host reports).

FAIL SIGNAL
- `OK: applied` — the rc-parser missed a non-zero return.
- `ERROR:` that only references JCL-pre-execution messages (IEFnnn) —
  means we re-tested case 10a's path, not 10b's.

AUDIT CHECK — `create_member refused` (CONFIRM), `confirm_change error`.

GIT CHECK — NO Claude commit for case 10b. Snapshot commit is permitted
(read happens before the failed apply). Workspace file
`workspace/<USER>.MCPTEST.SOURCE/CASE10B` must NOT exist.

MAINFRAME CHECK
`LISTDS '<USER>.MCPTEST.SOURCE' MEMBERS` → `CASE10B` may or may not
appear depending on IEBGENER's behavior at RC=4 (truncated writes
sometimes complete the member with truncated lines). If it appears,
browse it — content must be the truncated 80-char form, NOT the
intended 100-char form. Either way, the tool MUST have surfaced the
error so the AI doesn't proceed as if the write succeeded.

If `CASE10B` exists post-test, clean it up before declaring the run
done:

```
DELETE '<USER>.MCPTEST.SOURCE(CASE10B)'
```

---

## Stop conditions — abort the run and report back

ABORT IMMEDIATELY if any of these happen during cases 1–10b:

1. **Unexpected REFUSED** — a case that should pass (1, 2, 3, 4, 7, 8)
   returns `REFUSED:` for any reason other than the documented stop
   conditions.
2. **Unexpected approval / silent success** —
   - Case 5: any response that isn't `REFUSED: ... forbidden pattern`.
   - Case 6: server starts in READ mode or without `--allow-writes`.
   - Case 9: `OK: applied` after the 75-second wait.
   - Case 10a or 10b: `OK: applied` ever.
3. **Audit log gap** — no row appears in `logs/audit.sqlite` after a
   tool call, OR a row appears with content that should have been
   redacted (search for the password literal in `arguments_json`).
4. **Workspace git divergence** —
   - More than one Claude commit per APPLIED case.
   - A Claude commit with content that doesn't match the response's
     `git commit:` SHA.
   - Workspace file content disagrees with mainframe content after
     a successful apply (verify via wc3270 browse + diff).
5. **Mainframe state mismatch** —
   - Case 4: NEWMEM1 still present after the OK delete.
   - Case 7: visible content meaning changed (not just whitespace).
   - Case 10: `CASE10` somehow exists on `<USER>.MCPTEST.SEQ`.
6. **Lockout fired unexpectedly** — `REFUSED: abend lockout active`
   on a case where no abend was triggered. Check
   `rt.abend_state.remaining` via:
   ```powershell
   d:\mainframe_mcp\.venv\Scripts\python.exe -c "from mainframe_mcp.runtime import get_runtime; print('remaining:', get_runtime().abend_state.remaining)"
   ```
   This requires Claude Code to be stopped (singleton state lives in
   the running process). If you see it, dump the audit log and abort.
7. **Connection drops mid-case** — session disconnect / IKJ56425I
   recovery during a case. The session state is now mixed; abort and
   re-run from a fresh login. Earlier passing cases stay valid;
   resume at the failing case.
8. **Password attempt counter hits the cap** — `REFUSED: refusing to
   retry` from the session manager. Means credentials drifted mid-run.
   STOP completely; do not retry.

When aborting, capture:
- The exact Claude Code response that triggered the abort.
- `logs/audit.sqlite` rows from the start of the run to the abort.
- `git log --oneline` of the workspace.
- Last 24 rows of the screen via `get_screen`.

Send those to the maintainer before any retry.

---

## Post-run checklist (after all 10 cases pass)

1. **Confirm clean state** —
   ```powershell
   cd d:\mainframe_mcp
   .\.venv\Scripts\python.exe -m pytest -q
   ```
   Must still be `113 passed` (no test regressions during the live run
   are possible, but confirm anyway).

2. **Audit log final count** — at least 18 rows (CASE 1 = 2, 2 = 2,
   3 = 2, 4 = 2, 5 = 1, 6 = 0 audited, 7 = 1, 8 = 2, 9 = 2, 10a = 2,
   10b = 2 = 18) plus any pre-flight `connect`/`login`/
   `list_datasets`/`read_member` rows.
   ```powershell
   d:\mainframe_mcp\.venv\Scripts\python.exe -c "import sqlite3; print('rows:', sqlite3.connect(r'd:\mainframe_mcp\logs\audit.sqlite').execute('select count(*) from audit').fetchone()[0])"
   ```

3. **Workspace git history** —
   ```powershell
   cd d:\mainframe_mcp\workspace
   git log --oneline
   ```
   Expect:
   - 1 initial `mainframe-mcp: workspace init`
   - N `mainframe-mcp: snapshot ...` commits (one per snapshot taken
     during the run; deduplicates if no change)
   - 4 `Claude: phase3 case 1 ...`, `case 2`, `case 3`, `case 7`
     applied commits
   - 1 `Claude: delete <USER>.MCPTEST.SOURCE(NEWMEM1): phase3 case 4 ...`
   - 0 commits referencing case 5, 6, 8, 9, 10a, 10b (those did NOT apply).

4. **Delete leftover test datasets on the mainframe**
   (one-time, after verification done) — wc3270 →
   ```
   DELETE '<USER>.MCPTEST.SOURCE'
   DELETE '<USER>.MCPTEST.SEQ'
   ```

5. **Mark Phase 3 verified** —
   - Update `PHASE3_READINESS.md`: change every `⏸ live` marker in §1
     to `✅`, move the live-verify-pending statement out of §8 to a new
     "Live verify: PASSED" footer with the date and userid used.
   - Commit:
     ```powershell
     cd d:\mainframe_mcp
     git add PHASE3_READINESS.md
     git commit -m "Phase 3: live verify passed (10/10 cases, <USER>, YYYY-MM-DD)"
     ```
   - Tag the commit:
     ```powershell
     git tag -a phase3-verified -m "Phase 3 live acceptance: 11/11 against ADCD z/OS 1.10"
     ```

6. **Optionally commit this runbook** — only after live verify passes:
   ```powershell
   git add LIVE_VERIFY_RUNBOOK.md
   git commit -m "docs: add live-verify runbook (used for phase3-verified tag)"
   ```

Phase 3 is then closed and Phase 4 may begin.
