"""Exercise Buggy on a disposable fulfillment project: python3 -m examples.run_fulfillment.

The walkthrough runs with the standard library. Install pytest in the same Python
for the additional red/green checks on the exported tests.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from importlib.util import find_spec
from pathlib import Path
from xml.etree import ElementTree

from buggy.prove import Config, investigate
from buggy.repair import Patch, propose

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "fulfillment"
BUDGET = 120
MONEY = "type(fee_cents) is int and 0 <= fee_cents <= 100000"
CREDIT, CHARGE = "FreightCredit.apply", "unit_charge"


@dataclass(frozen=True)
class Case:
    filename: str
    pre: list[str]
    post: str
    call: str
    guard: list[str]


CASES = {
    CREDIT: Case("credits.py", [MONEY, "type(percent) is int and 0 <= percent <= 200"],
                 "result >= 0 and result <= fee_cents", "FreightCredit(101).apply(1)",
                 ["        if self.percent > 100:", "            return 0"]),
    CHARGE: Case("settlement.py", [MONEY, "type(units) is int and 0 <= units <= 2000",
                                   "type(quantum) is int and quantum > 0"],
                 "result == (0 if units == 0 else ((fee_cents + units * quantum - 1) // (units * quantum)) * quantum)",
                 "unit_charge(0, 0, quantum=1)", ["    if units == 0:", "        return 0"]),
}


def expect(actual, expected, label):
    if actual != expected:
        raise AssertionError(f"{label}: expected {expected!r}, got {actual!r}")


def python(*argv, cwd=ROOT, code=0, stdin=None):
    # cwd selects the checkout or the copied application; no PYTHONPATH to split at a colon.
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
           "BUGGY_PYTHON": sys.executable}
    run = subprocess.run([sys.executable, *map(str, argv)], cwd=cwd, input=stdin,
                         text=True, capture_output=True, timeout=90, env=env)
    if run.returncode != code:
        raise RuntimeError(f"{argv}: exit {run.returncode}, expected {code}\n{run.stdout}\n{run.stderr}")
    return run.stdout


def cli(*args, code=0):
    return json.loads(python("-m", "buggy.cli", *args, "--json", code=code))


def mcp_calls(calls):
    """Use a fresh stdio server from this checkout, independent of IDE settings."""
    messages = [{"id": 0, "method": "initialize", "params": {"protocolVersion": "2025-06-18",
                 "capabilities": {}, "clientInfo": {"name": "fulfillment", "version": "1"}}},
                {"method": "notifications/initialized"}]
    for i, (name, arguments) in enumerate(calls, 1):
        messages.append({"id": i, "method": "tools/call", "params": {
            "name": "buggy_" + name, "arguments": arguments}})
    wire = "".join(json.dumps({"jsonrpc": "2.0", **m}) + "\n" for m in messages)
    replies = [json.loads(line) for line in python("-m", "buggy.mcp", stdin=wire).splitlines()]
    expect([r.get("id") for r in replies], list(range(len(calls) + 1)), "MCP reply IDs")
    results = []
    for reply in replies[1:]:
        result = reply["result"]
        expect(result["isError"], False, "MCP: " + result["content"][0]["text"][:200])
        results.append(result["structuredContent"])
    return results


def exported_tests(root, expected):
    """Check each pytest outcome and failure message, not just the exit code."""
    if find_spec("pytest") is None:
        return None
    report = root / "pytest.xml"
    python("-m", "pytest", "-q", "-o", "addopts=", "-p", "no:cacheprovider",
           f"--junitxml={report}", "test_regressions.py", cwd=root, code=int(any(expected.values())))
    cases = ElementTree.parse(report).findall(".//testcase")
    expect(len(cases), len(expected), "exported test count")
    for prefix, reason in expected.items():
        case, = (c for c in cases if c.get("name", "").startswith(prefix))
        expect(case.find("error") is None and case.find("skipped") is None, True, prefix)
        failure = case.find("failure")
        expect(failure is not None, reason is not None, prefix)
        if reason:
            expect(reason in failure.get("message", ""), True, f"{prefix}: {failure.attrib}")
    failed = sum(c.find("failure") is not None for c in cases)
    return f"{failed} failed, {len(cases) - failed} passed"


def check_orders(root):
    """Exercise the public package using normal imports, independently of Buggy."""
    program = """import json
from dispatch import plan_dispatch, plan_wave
stock = [2, 0, 6]
wave = plan_wave([4, 3, 2], [3, 2], 'local', 25)
print(json.dumps([plan_dispatch(7, stock, 'regional', 20), stock,
                  plan_dispatch(3, [], 'local'), plan_dispatch(2, [1], 'local', 101),
                  [row['picks'] for row in wave['orders']], wave['remaining'], wave['net_cents']]))
"""
    expect(json.loads(python("-c", program, cwd=root)), [
        dict(picks=[2, 0, 5], shipped=7, backordered=0, freight_cents=1025, net_cents=820, unit_cents=118),
        [2, 0, 6],  # the caller's stock is not mutated
        dict(picks=[], shipped=0, backordered=3, freight_cents=0, net_cents=0, unit_cents=0),
        dict(picks=[1], shipped=1, backordered=1, freight_cents=300, net_cents=0, unit_cents=0),
        [[3, 1], [0, 1], [0, 0]], [0, 0], 675,
    ], "order receipts and closing inventory")


def _walkthrough(root):
    """Only run() creates this root. Never take a path to an existing project."""
    billing = root / "dispatch" / "billing"
    ledger = root / "dispatch" / "inventory.py"
    rows = cli("functions", billing / "settlement.py")["functions"]
    expect([(r["name"], r["investigable"]) for r in rows], [(CHARGE, True)], "inventory")
    expect(cli("findings", "--root", root)["total"], 0, "initial store")
    scan = cli("scan", root, "--budget", 32)
    expect(scan["errors"], [], "project scan")
    targets = {r["function"] for r in scan["reports"] if r["status"] != "skipped"}
    expect(targets, {CREDIT, CHARGE, "StockLedger.reserve", "freight_cents", "plan_dispatch", "plan_wave"}, "scan targets")
    expect((root / ".buggy").exists(), False, "scan must not record")

    config = Config(max_executions=BUDGET, python=sys.executable)
    control = investigate(ledger, "StockLedger.reserve", preconditions=["type(requested) is int and 0 <= requested <= 50"],
                          postconditions=["0 <= sum(result) <= requested"], config=config)
    expect((control.status, control.executions > 0, control.warnings), ("unconfirmed", True, []), "stock control")
    notes = [f"Project scan: {len(targets)} supported targets. Stock reservation control: {control.executions} admissible calls, no failure found."]
    originals, fixes, tools = {}, {}, {}
    for name, case in CASES.items():
        path = billing / case.filename
        flags = [a for condition in case.pre for a in ("--pre", condition)] + ["--post", case.post, "--budget", BUDGET]
        proof = cli("investigate", name, "-f", path, *flags, "--root", root, "--record")
        expect((proof["status"], proof["warnings"]), ("proven", []), name)
        cert = investigate(path, name, preconditions=case.pre, postconditions=[case.post], config=config).certificate
        expect(cert is not None, True, name)
        expect(cert.reproduce(), case.call, name)
        expect(cert.rule, case.post if name == CREDIT else "must not raise ZeroDivisionError", name)
        expect((cert.args, cert.kwargs), (proof["certificate"]["args"], proof["certificate"]["kwargs"]), "CLI vs API")
        if name == CREDIT:
            expect(cert.observed, -1, case.call)
        originals[name] = path.read_text(encoding="utf-8")
        candidates = cli("repair", name, "-f", path, *flags)["candidates"]
        expect(any(c["verdict"] == "verified" for c in candidates), True, f"{name} candidates")
        # Verify our own business fix after validation, without mutating the credit.
        # Never apply arbitrary generated patches, even in this example.
        line, = (i for i, s in enumerate(originals[name].splitlines(), 1) if "# Seeded defect:" in s)
        patch = Patch("example_guard", "honor the documented billing policy", "", line, case.guard)
        checked = propose(path, name, certificate=cert, preconditions=case.pre, postconditions=[case.post],
                          patches=[patch], python=sys.executable)
        evidence = checked.candidates[0][1]
        expect((evidence.verdict, evidence.checked > 0, evidence.siblings_total > 0),
               ("verified", True, True), evidence.reason)
        expect(path.read_text(encoding="utf-8"), originals[name], "repair changed source")
        fixes[name] = patch.apply_to(originals[name])
        tools[name] = dict(file=str(path), function=name, preconditions=case.pre, postconditions=[case.post], budget=BUDGET)
        notes.append(f"{case.call}: {cert.rule} ({cert.reproductions}/{cert.attempts}). Reviewed fix: {evidence.reason}.")

    store = {"root": str(root)}
    inventory, scan_mcp, repeated, repairs, known, replay = mcp_calls([
        ("functions", {"file": str(ledger)}), ("scan", {"file": str(root), "budget": 32}),
        ("investigate", {**tools[CHARGE], **store, "record": True}), ("repair", tools[CREDIT]),
        ("recall", store), ("recheck", store)])
    expect((inventory["count"], scan_mcp["investigated"], scan_mcp["errors"]), (2, len(targets), []), "MCP inventory and scan")
    expect(repeated["certificate"]["reproduce"], CASES[CHARGE].call, "MCP reproduction")
    expect(repairs["verified_count"] > 0, True, "MCP repair")
    expect({f["function"]: (f["status"], f["times_seen"], f["reproduce"]) for f in known["findings"]},
           {CREDIT: ("open", 1, CASES[CREDIT].call), CHARGE: ("open", 2, CASES[CHARGE].call)}, "deduplicated findings")
    expect([r["outcome"] for r in replay["results"]], ["still_failing"] * 2, "original triggers")
    notes.append("Both original triggers still failed on recheck; recording the same charge twice kept one finding.")

    test_file = root / "test_regressions.py"
    exported = cli("export-tests", "--root", root, "-o", test_file)
    expect(exported["tests"], 2, "export count")
    compile(test_file.read_bytes(), str(test_file), "exec")
    charge_test, credit_test = "test_unit_charge_crash", "test_freightcredit_apply_postcondition"
    failures = {charge_test: "still raises ZeroDivisionError", credit_test: CASES[CREDIT].post}
    passing = dict.fromkeys(failures)
    trials = {"original": exported_tests(root, failures)}

    def recheck(charge_status):
        result = cli("recheck", "--root", root, code=int(charge_status == "regressed"))
        expect({r["finding"]["function"]: r["outcome"] for r in result["results"]},
               {CHARGE: charge_status, CREDIT: "fixed"}, "stored outcomes")

    for name, case in CASES.items():
        path = billing / case.filename
        path.write_text(fixes[name], encoding="utf-8")
        report = investigate(path, name, preconditions=case.pre, postconditions=[case.post], config=config)
        expect((report.status, report.executions > 0, report.warnings), ("unconfirmed", True, []), name)
    recheck("fixed")
    trials["fixed"] = exported_tests(root, passing)
    check_orders(root)
    notes.append("Both triggers rechecked fixed. Single orders and a three-order wave returned the expected charges and stock balances.")

    path = billing / CASES[CHARGE].filename
    path.write_text(fixes[CHARGE].replace("quantum", "increment"), encoding="utf-8")
    recheck("unreachable")  # The old call cannot bind; that's not an observed fix.
    path.write_text(originals[CHARGE], encoding="utf-8")
    recheck("regressed")
    recheck("regressed")
    trials["regressed"] = exported_tests(root, {**passing, charge_test: failures[charge_test]})
    path.write_text(fixes[CHARGE], encoding="utf-8")
    recheck("fixed")
    trials["restored"] = exported_tests(root, passing)
    notes.append("Changed keyword: unreachable. Restored defective body: regressed (exit 1 twice). Restored fix: fixed (exit 0).")
    if trials["original"] is None:
        notes.append("Exported tests were not executed: install pytest in this interpreter and rerun for the red/green checks.")
    else:
        notes.append("Exported pytest tests: " + "; ".join(f"{stage}: {outcome}" for stage, outcome in trials.items()) + ".")
    return notes


def run():
    with tempfile.TemporaryDirectory(prefix=".fulfillment-", dir=ROOT) as tmp:
        root = Path(tmp) / "project"
        shutil.copytree(EXAMPLE / "dispatch", root / "dispatch", ignore=shutil.ignore_patterns(".*", "__pycache__"))
        shutil.copy2(EXAMPLE / "pyproject.toml", root)
        return _walkthrough(root)


if __name__ == "__main__":
    print("\n".join(run()))
