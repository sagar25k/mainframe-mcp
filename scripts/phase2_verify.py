"""Phase 2 acceptance sweep — dataset read tools against ADCD.

README §8 Phase 2 acceptance (transport=ispf path):
  A. "List datasets matching ADCDC.*" returns user's datasets.
  B. "List members of ADCD.Z110S.PROCLIB" returns a member list.
  C. "Read PROCLIB(ISPFPROC)" returns the JCL text.
  D. Reading a non-existent member returns ERROR: member not found.
  E. get_dataset_info returns DCB attributes.

Single login attempt. Stops on failure.
"""
from __future__ import annotations

import sys

from mainframe_mcp.tools import session_tools, dataset_tools


def step(label: str, body: str) -> None:
    print(f"\n--- {label} ---")
    print(body)


def expect(label: str, condition: bool, detail: str = "") -> bool:
    mark = "✓" if condition else "✗"
    print(f"  {mark} {label}{(': ' + detail) if detail else ''}")
    return condition


def main() -> int:
    print("=== Phase 2 acceptance sweep ===")

    step("connect", session_tools.connect()[:120])
    login_out = session_tools.login("ADCDC")
    step("login(ADCDC)", login_out[:200])
    if login_out.startswith("ERROR"):
        print("STOP: login failed; refusing further work.")
        return 2

    results: list[bool] = []

    # A) list_datasets ADCDC.*
    step("A) list_datasets ADCDC.*", "")
    out = dataset_tools.list_datasets("ADCDC.*")
    print(out[:600])
    results.append(expect(
        "transport tag present", out.startswith("transport="), out.splitlines()[0][:80]
    ))
    results.append(expect(
        "at least one ADCDC.* match", "ADCDC." in out,
    ))

    # E) get_dataset_info ADCD.Z110S.PROCLIB
    step("E) get_dataset_info ADCD.Z110S.PROCLIB", "")
    out = dataset_tools.get_dataset_info("ADCD.Z110S.PROCLIB")
    print(out[:400])
    results.append(expect("recfm present", "recfm=" in out.lower()))
    results.append(expect("lrecl present", "lrecl=" in out.lower()))
    results.append(expect("dsorg=PO", "dsorg=PO" in out))

    # B) list_members ADCD.Z110S.PROCLIB
    step("B) list_members ADCD.Z110S.PROCLIB", "")
    out = dataset_tools.list_members("ADCD.Z110S.PROCLIB")
    print(out[:600])
    results.append(expect(
        "member count > 0", "members=" in out and "members=0" not in out
    ))

    # C) read_member ADCD.Z110S.PROCLIB(ISPFPROC)
    step("C) read_member ADCD.Z110S.PROCLIB(ISPFPROC)", "")
    out = dataset_tools.read_member("ADCD.Z110S.PROCLIB(ISPFPROC)")
    print(out[:1000])
    print(f"...(total length: {len(out)} chars)")
    results.append(expect("not ERROR", not out.startswith("ERROR")))
    results.append(expect("content includes JCL marker", "//" in out or "EXEC" in out.upper()))
    results.append(expect("length > 200 chars", len(out) > 200))

    # D) non-existent member
    step("D) read_member ADCDC.NOTHING(NOPE9999)", "")
    out = dataset_tools.read_member("ADCDC.NOTHING(NOPE9999)")
    print(out[:300])
    results.append(expect(
        "clean ERROR/not-found response", out.startswith("ERROR") and "not found" in out.lower()
    ))

    # disconnect
    step("disconnect", session_tools.disconnect())

    print("\n=== Phase 2 sweep result ===")
    passed = sum(1 for r in results if r)
    total = len(results)
    print(f"{passed}/{total} checks passed")
    return 0 if passed == total else 3


if __name__ == "__main__":
    raise SystemExit(main())
