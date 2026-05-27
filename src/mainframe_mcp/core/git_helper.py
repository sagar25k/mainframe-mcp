"""Workspace git operations.

Every PDS member that mainframe-mcp touches is mirrored on disk under
``workspace/<dataset>/<member>``. The workspace is a plain git repo so
that:

  * every snapshot-before-write becomes a commit ("Claude: snapshot ..."),
  * every applied change becomes a commit ("Claude: <description>"),
  * the user can ``git diff`` / ``git log`` to audit what the AI did.

Operations are thin wrappers around ``git`` via ``subprocess`` — no
external dependency.
"""
from __future__ import annotations

import logging
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from ..config import Config

logger = logging.getLogger("mainframe_mcp.git_helper")


class GitError(RuntimeError):
    """Raised when a git subprocess fails or git is missing."""


_DSN_SAFE_RE = re.compile(r"[^A-Za-z0-9._@$#-]")


def safe_member_path(workspace: Path, dataset: str, member: str | None = None) -> Path:
    """Translate a PDS member to a workspace file path.

    ``ADCDB.SOURCE.COBOL(PAY001)`` → ``<workspace>/ADCDB.SOURCE.COBOL/PAY001``.
    ``ADCDB.SEQ.DS`` (no member) → ``<workspace>/ADCDB.SEQ.DS``.
    """
    ds_clean = _DSN_SAFE_RE.sub("_", dataset.strip().strip("'").upper())
    base = workspace / ds_clean
    if member is None:
        return base
    m_clean = _DSN_SAFE_RE.sub("_", member.strip().upper())
    return base / m_clean


@dataclass(slots=True)
class GitHelper:
    cfg: Config

    @property
    def workspace(self) -> Path:
        return Path(self.cfg.git.workspace_path).resolve()

    # ── lifecycle ───────────────────────────────────────────────────────
    def init_if_needed(self) -> None:
        ws = self.workspace
        ws.mkdir(parents=True, exist_ok=True)
        if (ws / ".git").exists():
            return
        if shutil.which("git") is None:
            raise GitError("git executable not found on PATH")
        self._run(["init", "--initial-branch=main"], cwd=ws)
        self._run(["config", "user.name", self.cfg.git.commit_author_name], cwd=ws)
        self._run(["config", "user.email", self.cfg.git.commit_author_email], cwd=ws)
        # Empty initial commit so subsequent operations have HEAD.
        self._run(["commit", "--allow-empty", "-m", "mainframe-mcp: workspace init"], cwd=ws)

    # ── snapshot / write ────────────────────────────────────────────────
    def write_file(self, dataset: str, member: str | None, content: str) -> Path:
        """Persist ``content`` to the workspace file for the dataset/member."""
        path = safe_member_path(self.workspace, dataset, member)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")
        return path

    def read_file(self, dataset: str, member: str | None) -> str | None:
        path = safe_member_path(self.workspace, dataset, member)
        if not path.is_file():
            return None
        return path.read_text(encoding="utf-8")

    def snapshot_before_write(
        self,
        dataset: str,
        member: str | None,
        current_content: str,
        message: str | None = None,
    ) -> str:
        """Record the current mainframe state of a member as a commit.

        Returns the commit SHA. If the file already matches HEAD after staging
        (i.e. nothing changed), no commit is created and the existing HEAD SHA
        is returned.
        """
        self.init_if_needed()
        path = self.write_file(dataset, member, current_content)
        rel = path.relative_to(self.workspace)
        self._run(["add", "--", str(rel)], cwd=self.workspace)
        if not self._has_staged_changes():
            return self.head_sha()
        if message:
            msg = message
        elif member:
            msg = f"mainframe-mcp: snapshot {dataset}({member})"
        else:
            msg = f"mainframe-mcp: snapshot {dataset}"
        self._run(["commit", "-m", msg], cwd=self.workspace)
        return self.head_sha()

    def commit_change(self, dataset: str, member: str | None, description: str) -> str:
        """Stage the workspace file and commit it with ``description``."""
        self.init_if_needed()
        path = safe_member_path(self.workspace, dataset, member)
        rel = path.relative_to(self.workspace)
        self._run(["add", "--", str(rel)], cwd=self.workspace)
        if not self._has_staged_changes():
            return self.head_sha()
        if member:
            msg = f"Claude: {description} [{dataset}({member})]"
        else:
            msg = f"Claude: {description} [{dataset}]"
        self._run(["commit", "-m", msg], cwd=self.workspace)
        return self.head_sha()

    # ── reads / queries ─────────────────────────────────────────────────
    def diff(self, dataset: str, member: str | None, *, against: str = "HEAD") -> str:
        path = safe_member_path(self.workspace, dataset, member)
        if not path.exists():
            return ""
        rel = path.relative_to(self.workspace)
        # --no-color for clean text; --no-index would compare to /dev/null.
        out = self._run(
            ["diff", "--no-color", against, "--", str(rel)],
            cwd=self.workspace,
            check=False,
        )
        return out.stdout

    def diff_against_proposed(
        self,
        dataset: str,
        member: str | None,
        proposed_content: str,
    ) -> str:
        """Unified diff of HEAD's copy of the member vs. ``proposed_content``."""
        baseline = self.read_file(dataset, member) or ""
        return _unified_diff(baseline, proposed_content, label=f"{dataset}({member})" if member else dataset)

    def head_sha(self) -> str:
        # Workspace may not exist on the very first call of a session.
        # Initialise it lazily so callers can use head_sha as a safe anchor
        # without pre-checking.
        if not self.workspace.is_dir() or not (self.workspace / ".git").exists():
            try:
                self.init_if_needed()
            except Exception:
                return ""
        out = self._run(["rev-parse", "HEAD"], cwd=self.workspace, check=False)
        return out.stdout.strip()

    def reset_hard_to(self, sha: str) -> None:
        """git reset --hard <sha>. Used by write tools to roll back a
        commit that turned out to represent a write that didn't land on
        the host (see WriteVerificationFailed). Caller is responsible for
        capturing the pre-write HEAD sha before the commit.
        """
        if not sha:
            return
        self._run(["reset", "--hard", sha], cwd=self.workspace)

    # ── helpers ─────────────────────────────────────────────────────────
    def _has_changes(self) -> bool:
        out = self._run(["status", "--porcelain"], cwd=self.workspace, check=False)
        return bool(out.stdout.strip())

    def _has_staged_changes(self) -> bool:
        out = self._run(
            ["diff", "--cached", "--name-only"], cwd=self.workspace, check=False
        )
        return bool(out.stdout.strip())

    @staticmethod
    def _run(args: list[str], *, cwd: Path, check: bool = True) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        if check and result.returncode != 0:
            raise GitError(
                f"git {' '.join(args)} failed (rc={result.returncode}): {result.stderr.strip()}"
            )
        return result


def _unified_diff(old: str, new: str, *, label: str) -> str:
    import difflib

    # lineterm="" omits the trailing newline that difflib otherwise adds to
    # header lines; we re-introduce a newline join so each yielded chunk is
    # on its own line for downstream parsers and human readers.
    return "\n".join(
        difflib.unified_diff(
            old.splitlines(),
            new.splitlines(),
            fromfile=f"a/{label}",
            tofile=f"b/{label}",
            lineterm="",
        )
    )
