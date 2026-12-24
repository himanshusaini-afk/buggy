"""Scan orchestration against small, disposable projects with known contents."""

import io
import json
import os
import tempfile
import tokenize
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from buggy import cli, mcp
from buggy.prove import Config, investigate, investigate_file
from buggy.repair import propose
from buggy.scanning import scan_path
from buggy.store import Store


@contextmanager
def project(files):
    with tempfile.TemporaryDirectory(prefix=".buggy-scan-", dir=".") as tmp:
        root = Path(tmp).resolve() / "project"
        root.mkdir()
        for name, source in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(source if isinstance(source, bytes) else source.encode())
        yield root


def cli_scan(path, *options):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(["scan", str(path), "--budget", "1", *options])
    return code, out.getvalue(), err.getvalue()


class TestFileScan(unittest.TestCase):
    def test_file_frontends_keep_static_and_runtime_skips_distinct(self):
        source = ("raise RuntimeError('cannot load fixture')\n"
                  "async def unsupported(): return 1\n"
                  "def supported(): return 1\n")
        with project({"module.py": source}) as root:
            path = root / "module.py"
            code, text, _ = cli_scan(path)
            self.assertEqual(code, 0)
            self.assertNotIn("unsupported", text)
            self.assertIn("supported", text)
            code, data, _ = cli_scan(path, "--json")
            self.assertEqual(code, 0)
            payload = json.loads(data)
            self.assertEqual(set(payload), {"file", "reports"})
            self.assertEqual(payload["file"], str(path))
            self.assertEqual([(r["function"], r["status"]) for r in payload["reports"]],
                             [("unsupported", "skipped"), ("supported", "skipped")])
            m = mcp.tool_scan({"file": str(path), "budget": 1})
            self.assertEqual(set(m), {"file", "investigated", "proven", "results"})
            self.assertEqual((m["investigated"], m["proven"]), (1, 0))
            row, = m["results"]
            self.assertEqual(set(row), {"function", "status", "note"})
            self.assertEqual((row["function"], row["status"]), ("supported", "skipped"))
            self.assertIn("cannot load fixture", row["note"])

    def test_investigate_file_keeps_shared_state_and_per_function_specs(self):
        source = ("state = 0\n"
                  "def first():\n    global state\n    state = 7\n    return state\n"
                  "def second(): return state\n")
        with project({"state.py": source}) as root:
            reports = investigate_file(
                root / "state.py", config=Config(max_executions=1),
                specs={"second": {"postconditions": ["result == 7"]}})
            self.assertEqual([(r.function, r.status, r.executions) for r in reports],
                             [("first", "unconfirmed", 1), ("second", "unconfirmed", 1)])
            self.assertFalse(reports[1].violations)


class TestDirectoryScan(unittest.TestCase):
    def test_order_package_context_and_identity_across_frontends(self):
        files = {"z/model.py": "def same(): return 1\n",
                 "pkg/model.py": "from .values import ZERO\n"
                                 "def same(): return 1 / ZERO\n"
                                 "async def unsupported(): return 2\n"
                                 "def other(): return 3\n",
                 "pkg/values.py": "ZERO = 0\n", "pkg/__init__.py": ""}
        with project(files) as root:
            expected = [(str(root / "pkg/model.py"), "same", "proven"),
                        (str(root / "pkg/model.py"), "other", "unconfirmed"),
                        (str(root / "z/model.py"), "same", "unconfirmed")]
            scan = scan_path(root, config=Config(max_executions=1))
            self.assertTrue(scan.is_directory)
            self.assertEqual(scan.errors, [])
            self.assertEqual([(r.file, r.function, r.status) for r in scan.reports], expected)
            m = mcp.tool_scan({"file": str(root), "budget": 1})
            self.assertEqual([(r["file"], r["function"], r["status"]) for r in m["results"]],
                             expected)
            self.assertEqual((m["investigated"], m["proven"], m["errors"]), (3, 1, []))
            code, text, _ = cli_scan(root)
            self.assertEqual(code, 0)
            self.assertIn("pkg/model.py:same", text)
            self.assertIn("z/model.py:same", text)
            self.assertNotIn("unsupported", text)
            code, data, _ = cli_scan(root, "--json")
            self.assertEqual(code, 0)
            result = json.loads(data)
            self.assertEqual(result["errors"], [])
            self.assertEqual([(r["file"], r["function"], r["status"]) for r in result["reports"]],
                             expected[:1] + [(expected[0][0], "unsupported", "skipped")]
                             + expected[1:])

    def test_pruned_trees_and_discovery_never_start_a_worker(self):
        # A bad source in an excluded subtree would show up as an error even
        # if no function in it were ever executed.
        dirs = (".git", "pkg/.cache", "pkg/build", "dist", "vendor", "node_modules",
                "__pycache__", ".venv", "env", "venv", "venvs", "virtualenv", "virtualenvs")
        files = {f"{d}/nested/bad.py": "def broken(:" for d in dirs}
        files.update({".hidden.py": "!", "not-python.txt": "!",
                      "custom/pyvenv.cfg": "home = /example",
                      "custom/bad.py": "!", "custom/nested/bad.py": "!",
                      "pkg/only_static.py": "raise RuntimeError('must never load')\n"
                                            "async def skipped(): return 1\n",
                      "pkg/empty.py": "raise RuntimeError('must never load')\n"})
        with project(files) as root, patch("buggy.prove.Executor") as worker:
            result = scan_path(root, include_unsupported=True)
            self.assertEqual(result.errors, [])
            self.assertEqual([(r.file, r.function, r.status) for r in result.reports],
                             [(str(root / "pkg/only_static.py"), "skipped", "skipped")])
            for excluded_root in (root / "custom", root / "pkg/.cache", root / "dist"):
                nested = scan_path(excluded_root)
                self.assertEqual((nested.errors, nested.reports), ([], []))
            worker.assert_not_called()

    def test_symlinks_are_not_scan_targets_or_a_way_out_of_the_tree(self):
        with project({"target/ok.py": "def ok(): return 1\n", "other/bad.py": "!"}) as root:
            target = root / "target"
            try:
                (target / "linked.py").symlink_to(root / "other/bad.py")
                (target / "broken.py").symlink_to(root / "missing.py")
                (target / "outside").symlink_to(root / "other", target_is_directory=True)
                (target / "loop").symlink_to(target, target_is_directory=True)
            except (NotImplementedError, OSError) as exc:
                self.skipTest(f"symlinks unavailable: {exc}")
            result = scan_path(target, config=Config(max_executions=1))
            self.assertEqual(result.errors, [])
            self.assertEqual([r.file for r in result.reports], [str(target / "ok.py")])
            for link in (target / "linked.py", target / "outside", target / "broken.py"):
                with self.assertRaisesRegex(OSError, "symbolic link"):
                    scan_path(link)

    def test_path_errors_survive_alongside_results(self):
        files = {"b.py": "def broken(:", "c.py": "return 3\n", "d.py": b"# coding: utf-8\n\xff",
                 "a.py": "def unreadable(): return 1\n", "e.py": "def ok(): return 1\n"}
        real_open = tokenize.open

        def open_fixture(path):
            if Path(path).name == "a.py":
                # Works even when the tests run as a user that bypasses chmod.
                raise PermissionError(13, "permission denied by fixture", str(path))
            return real_open(path)

        with project(files) as root, patch("tokenize.open", side_effect=open_fixture):
            expected_errors = [str(root / name) for name in ("a.py", "b.py", "c.py", "d.py")]
            code, data, _ = cli_scan(root, "--json")
            self.assertEqual(code, 1)
            payload = json.loads(data)
            self.assertEqual([e["file"] for e in payload["errors"]], expected_errors)
            self.assertTrue(all(e["error"] for e in payload["errors"]))
            self.assertEqual([r["function"] for r in payload["reports"]], ["ok"])
            code, text, stderr = cli_scan(root)
            self.assertEqual(code, 1)
            for name in expected_errors:
                self.assertIn(name, stderr)
            self.assertIn("e.py:ok", text)
            self.assertNotIn("[pass]", text)
            self.assertIn("4 path error(s)", text)
            m = mcp.tool_scan({"file": str(root), "budget": 1})
            self.assertEqual(m["errors"], payload["errors"])
            self.assertEqual((m["investigated"], m["proven"]), (1, 0))
            self.assertEqual([r["file"] for r in m["results"]], [str(root / "e.py")])

    def test_unlistable_subdirectory_is_a_path_error(self):
        real_scandir = os.scandir
        with project({"closed/bad.py": "!", "open/ok.py": "def ok(): return 1\n"}) as root:
            def list_fixture(path):
                if Path(path) == root / "closed":
                    raise PermissionError(13, "permission denied by fixture", str(path))
                return real_scandir(path)

            with patch("os.scandir", side_effect=list_fixture):
                result = scan_path(root, config=Config(max_executions=1))
            self.assertEqual([e.file for e in result.errors], [str(root / "closed")])
            self.assertEqual([r.function for r in result.reports], ["ok"])

    def test_cli_and_mcp_isolate_functions_even_in_the_same_module(self):
        source = ("denominator = 0\n"
                  "def change():\n    global denominator\n    denominator = 1\n    return 1\n"
                  "def check(): return 1 / denominator\n")
        with project({"state.py": source}) as root:
            for path in (root / "state.py", root):
                code, text, _ = cli_scan(path, "--json")
                self.assertEqual(code, 0)
                m = mcp.tool_scan({"file": str(path), "budget": 1})
                for rows in (json.loads(text)["reports"], m["results"]):
                    self.assertEqual([(r["function"], r["status"]) for r in rows],
                                     [("change", "unconfirmed"), ("check", "proven")])

    def test_common_conditions_and_budget_apply_to_each_function(self):
        source = "def one(n: int): return n\ndef two(n: int): return n\n"
        with project({"module.py": source}) as root:
            code, text, _ = cli_scan(root, "--pre", "False", "--json")
            self.assertEqual(code, 0)
            self.assertEqual([r["status"] for r in json.loads(text)["reports"]],
                             ["no_valid_input", "no_valid_input"])
            m = mcp.tool_scan({"file": str(root), "budget": 1,
                               "preconditions": ["n == 0"], "postconditions": ["result != 0"]})
            self.assertEqual([r["status"] for r in m["results"]], ["proven", "proven"])
            for row in m["results"]:
                self.assertEqual(row["input"], [0])

    def test_overload_stubs_do_not_hide_or_duplicate_the_implementation(self):
        source = ("from typing import overload\n"
                  "@overload\ndef fetch(x: int): ...\n"
                  "@overload\ndef fetch(x: str): ...\n"
                  "def fetch(x, y): return 1 / 0\n")
        with project({"overloaded.py": source}) as root:
            result = scan_path(root, config=Config(max_executions=1), include_unsupported=True)
            self.assertEqual([r.status for r in result.reports], ["skipped", "skipped", "proven"])
            cert = result.reports[-1].certificate
            self.assertEqual(len(cert.args), 2)
            m = mcp.tool_scan({"file": str(root), "budget": 1})
            self.assertEqual((m["investigated"], m["proven"]), (1, 1))

    def test_ambiguous_definitions_are_not_certified_against_the_wrong_body(self):
        source = ("if True:\n    def f(): return 0\nelse:\n    def f(): return 1\n")
        with project({"conditional.py": source}) as root, patch("buggy.prove.Executor") as worker:
            result = scan_path(root, include_unsupported=True)
            self.assertEqual([r.status for r in result.reports], ["skipped", "skipped"])
            self.assertTrue(all("multiple implementations" in r.note for r in result.reports))
            worker.assert_not_called()

    def test_python_source_encodings(self):
        files = {"bom.py": b"\xef\xbb\xbfdef value(): return '\xc3\xa9'\n",
                 "cookie.py": b"# coding: latin-1\ndef value(): return '\xe9'\n"}
        with project(files) as root:
            result = scan_path(root, config=Config(max_executions=1),
                               postconditions=["result == 'é'"])
            self.assertEqual(result.errors, [])
            self.assertEqual([(r.status, r.executions) for r in result.reports],
                             [("unconfirmed", 1), ("unconfirmed", 1)])

    def test_invalid_explicit_file_is_still_a_tool_or_command_error(self):
        with project({"bad.py": "def broken(:"}) as root:
            for path in (root / "bad.py", root / "missing.py"):
                code, data, stderr = cli_scan(path, "--json")
                self.assertEqual((code, data), (1, ""))
                self.assertIn(str(path), stderr)
                wire = io.StringIO()
                mcp.Server(wire).call_tool(1, {"name": "buggy_scan", "arguments": {"file": str(path)}})
                reply = json.loads(wire.getvalue())["result"]
                self.assertTrue(reply["isError"])
                self.assertIn(str(path), reply["structuredContent"]["error"])
            with self.assertRaisesRegex(OSError, "expected a Python file"):
                mcp.tool_functions({"file": str(root)})
            with self.assertRaises(KeyError):
                mcp.tool_scan({})
            self.assertEqual(cli_scan("")[0], 1)


class TestScanReplay(unittest.TestCase):
    source = ("# coding: latin-1\n"
              "from typing import overload\n"
              "from .units import UNIT\n"
              "@overload\ndef share(value: int): ...\n"
              "@overload\ndef share(value: str): ...\n"
              "def share(count: int, /, *, units: int) -> float:\n"
              "    '''Prix du café.'''\n"
              "    return UNIT * units / count\n")
    files = {"shop/__init__.py": "from .rates import share\n",
             "shop/units.py": "UNIT = 2\n", "shop/rates.py": source.encode("latin-1")}

    def test_scanned_call_can_be_proven_repaired_and_rechecked(self):
        with project(self.files) as root:
            config = Config(max_executions=1)
            scan = scan_path(root, config=config)
            self.assertEqual(scan.errors, [])
            scanned, = scan.reports
            path = root / "shop/rates.py"
            self.assertEqual((scanned.file, scanned.function, scanned.status),
                             (str(path), "share", "proven"))
            trigger = "share(0, units=1)"
            self.assertEqual(scanned.certificate.reproduce(), trigger)
            direct = investigate(scanned.file, scanned.function, config=config)
            self.assertEqual(direct.status, "proven", direct.note)
            self.assertEqual(direct.certificate.reproduce(), trigger)
            self.assertEqual(direct.certificate.rule, "must not raise ZeroDivisionError")

            result = propose(path, scanned.function, certificate=direct.certificate)
            guard, evidence = next((p, e) for p, e in result.verified if p.strategy == "early_return")
            self.assertGreater(evidence.checked, 0)
            self.assertIn("café", guard.diff(self.source))  # implementation, not an overload stub
            self.assertEqual(path.read_bytes(), self.files["shop/rates.py"])
            with Store(root) as store:
                finding, _ = store.record(scanned.certificate)
                self.assertEqual(finding.reproduce(), trigger)
                self.assertEqual(store.recheck()[0].outcome, "still_failing")
                path.write_bytes(guard.apply_to(self.source).encode("latin-1"))
                checked, = store.recheck()
                self.assertEqual((checked.outcome, checked.finding.id), ("fixed", finding.id))

    def test_file_frontends_inventory_diff_and_render_the_same_call(self):
        with project(self.files) as root:
            path = root / "shop/rates.py"
            args = {"file": str(path), "function": "share", "budget": 1}
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(cli.main(["functions", str(path), "--json"]), 0)
            for payload in (json.loads(out.getvalue()), mcp.tool_functions(args)):
                self.assertEqual([f["investigable"] for f in payload["functions"]], [False, False, True])
            code, text, _ = cli_scan(path)
            self.assertEqual(code, 0)
            self.assertIn("share(0, units=1)", text)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(cli.main(["repair", "share", "-f", str(path), "--budget", "1", "--json"]), 0)
            for payload in (json.loads(out.getvalue()), mcp.tool_repair(args)):
                self.assertTrue(any("café" in c["diff"] and c["verdict"] == "verified"
                                    for c in payload["candidates"]))

    def test_explicit_receiver_precedes_static_filter_and_unknown_is_not_a_pass(self):
        source = ("class Basket:\n"
                  "    def __init__(self, *items): self.items = items\n"
                  "    def first(self): return self.items[0]\n"
                  "def steady(): return 1\n")
        with project({"basket.py": source}) as root:
            path = root / "basket.py"
            reports = investigate_file(path, config=Config(max_executions=1, receiver="Basket()"),
                                       include_unsupported=False)
            self.assertEqual([(r.function, r.status) for r in reports],
                             [("Basket.first", "proven"), ("steady", "unconfirmed")])
            self.assertEqual(reports[0].certificate.reproduce(), "Basket().first()")
            code, text, _ = cli_scan(path, "--receiver", "Basket()")
            self.assertEqual(code, 0)
            self.assertIn("Basket().first()", text)
            self.assertIn("[?]", text)
            self.assertNotIn("[pass]", text)

    def test_ambiguous_redefinition_is_neither_proven_nor_a_fix(self):
        with project({"rates.py": "def rate(n: int): return 1 / n\n"}) as root:
            path = root / "rates.py"
            config = Config(max_executions=1)
            cert = investigate(path, "rate", config=config).certificate
            with Store(root) as store:
                store.record(cert)
                path.write_text("if True:\n    def rate(n): return 0\n"
                                "else:\n    def rate(n): return 1 / n\n", encoding="utf-8")
                direct = investigate(path, "rate", config=config)
                self.assertEqual((direct.status, direct.executions), ("skipped", 0))
                self.assertIn("multiple implementations", direct.note)
                with self.assertRaisesRegex(ValueError, "multiple implementations"):
                    propose(path, "rate", certificate=cert)
                checked, = store.recheck()
                self.assertEqual(checked.outcome, "unreachable")
                self.assertIn("multiple implementations", checked.detail)
