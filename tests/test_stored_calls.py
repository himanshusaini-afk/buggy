"""The same stored call must reach proof, recheck, and the exported test."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace

from buggy.cli import main
from buggy.models import Certificate, OracleKind, Receiver, ReceiverKind
from buggy.prove import Config, investigate
from buggy.store import STATUS_FIXED, STATUS_REGRESSED, STATUS_UNREACHABLE, Store, to_pytest


class StoredCallTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="buggy-stored-calls-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.target = self.root / "charges.py"
        self.store = Store(self.root)
        self.addCleanup(self.store.close)

    def write(self, source, path=None):
        path = path or self.target
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
        return path

    def cert(self, **changes):
        return replace(Certificate(
            function="charge", file=str(self.target), args=[3], kwargs={"step": 2},
            parameter_names=("price",), observed=4, rule="result == price + step",
            kind=OracleKind.POSTCONDITION, admissible_at="then", sound_at="then",
            reproducible_at="then"), **changes)

    def legacy(self, cert):
        """Write exactly the old columns and hash, without knowing about call metadata."""
        rel = str(Path(cert.file).relative_to(self.root))
        material = "\0".join([rel, cert.function, cert.rule, json.dumps(cert.args)])
        fid = hashlib.sha256(material.encode()).hexdigest()[:16]
        self.store.db.execute(
            "INSERT INTO findings (id,file,function,kind,rule,args_json,receiver_json,"
            "first_seen,last_seen,status_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (fid, rel, cert.function, cert.kind.value, cert.rule, json.dumps(cert.args),
             json.dumps(cert.receiver.to_payload()) if cert.receiver else None,
             "old-first", "old-last", "old-status"))
        self.store.db.commit()
        return fid

    def run_exports(self, text):
        """Execute the actual generated test bodies without requiring a pytest install."""
        self.write(text, self.root / "test_regressions.py")
        runner = """import json, runpy, unittest
cases = {}
for name, test in runpy.run_path('test_regressions.py').items():
    if name.startswith('test_'):
        try:
            test()
        except unittest.SkipTest as exc:
            cases[name] = 'skipped: ' + str(exc)
        except AssertionError as exc:
            cases[name] = str(exc)
        else:
            cases[name] = None
print(json.dumps(cases))
"""
        run = subprocess.run([sys.executable, "-c", runner], cwd=self.root, text=True,
                             capture_output=True, timeout=20, env={
                                 **os.environ, "PYTHONPATH": "src",  # relative to cwd, even if it contains ':'
                                 "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(run.returncode, 0, run.stderr)
        cases = json.loads(run.stdout)
        self.assertTrue(cases, "no generated tests were executed")
        return cases

    def test_proof_round_trip_replays_required_keyword_and_positional_name(self):
        broken = "def charge(price: int, *, step: int):\n    return price + step - 1\n"
        self.write(broken)
        rule = "result == price + step"
        report = investigate(self.target, "charge", postconditions=[rule],
                             config=Config(max_executions=50, timeout=1))
        self.assertEqual(report.status, "proven", report.note)
        cert = report.certificate
        self.assertEqual(cert.rule, rule)
        self.assertIn("step", cert.kwargs)
        finding, _ = self.store.record(cert)  # no separate copy of the rule required
        self.store.close()
        got = self.store.get(finding.id)
        self.assertEqual(got.kwargs, cert.kwargs)
        self.assertEqual(got.certificate().parameter_names, ("price",))
        self.assertEqual(got.reproduce(), cert.reproduce())
        self.assertEqual(self.store.recheck()[0].outcome, "still_failing")
        text = to_pytest([got])
        self.assertIn(rule, next(iter(self.run_exports(text).values())))
        self.write(broken.replace("price + step - 1", "price + step"))
        self.assertEqual(self.store.recheck()[0].outcome, STATUS_FIXED)
        self.assertEqual(list(self.run_exports(text).values()), [None])

    def test_identity_distinguishes_receiver_and_keyword_values_not_keyword_order(self):
        base = self.cert(function="Cart.charge", args=[], kwargs={"step": 2, "fee": 1},
                         receiver=Receiver(ReceiverKind.CONSTRUCT, (5,)))
        first, _ = self.store.record(base)
        reordered, _ = self.store.record(replace(base, kwargs={"fee": 1, "step": 2}))
        self.assertEqual(reordered.id, first.id)
        self.assertEqual(reordered.times_seen, 2)
        other_kw, _ = self.store.record(replace(base, kwargs={"step": 2, "fee": 2}))
        other_receiver, _ = self.store.record(replace(base, receiver=Receiver(ReceiverKind.CONSTRUCT, (7,))))
        self.assertEqual(len({first.id, other_kw.id, other_receiver.id}), 3)
        self.assertEqual(len(self.store.findings()), 3)

    def test_old_positional_id_and_name_based_rule_survive(self):
        self.write("def charge(price):\n    return price - 1\n")
        cert = self.cert(kwargs={}, rule="result == price")
        fid = self.legacy(cert)
        old = self.store.get(fid)
        self.assertEqual(old.reproduce(), "charge(3)")
        self.assertEqual(self.store.recheck()[0].outcome, "still_failing")
        text = to_pytest([old])
        self.assertIn(cert.rule, next(iter(self.run_exports(text).values())))
        finding, _ = self.store.record(cert)
        self.assertEqual((finding.id, finding.times_seen, finding.first_seen), (fid, 2, "old-first"))
        self.assertEqual(self.store.summary()["checks_run"], 1)

    def test_legacy_receiver_keeps_its_id_only_for_its_own_call(self):
        base = self.cert(function="Meter.charge", kwargs={},
                         receiver=Receiver(ReceiverKind.CONSTRUCT, (10,)))
        fid = self.legacy(base)
        other, _ = self.store.record(replace(base, receiver=Receiver(ReceiverKind.CONSTRUCT, (20,))))
        bare, _ = self.store.record(replace(base, receiver=None))
        bare_again, _ = self.store.record(replace(base, receiver=Receiver()))
        match, _ = self.store.record(base)
        self.assertEqual((match.id, match.times_seen), (fid, 2))
        self.assertEqual(bare_again.id, bare.id)
        self.assertEqual(len({fid, other.id, bare.id}), 3)
        self.assertEqual(match.receiver.args, (10,))

    def test_legacy_missing_keywords_are_not_invented_or_reported_fixed(self):
        self.write("def charge(price, *, step):\n    return price / step\n")
        cert = self.cert(kwargs={"step": 0}, kind=OracleKind.CRASH, rule="must not raise ZeroDivisionError")
        old_id = self.legacy(cert)
        new, _ = self.store.record(cert)
        self.assertNotEqual(new.id, old_id)
        checks = {r.finding.id: r for r in self.store.recheck()}
        self.assertEqual(checks[new.id].outcome, "still_failing")
        self.assertEqual(checks[old_id].outcome, STATUS_UNREACHABLE)
        self.assertIn("step", checks[old_id].detail)
        # Giving it a default now does not tell us what the old proof supplied.
        self.write("def charge(price, *, step=1):\n    return price / step\n")
        checks = {r.finding.id: r for r in self.store.recheck()}
        self.assertEqual(checks[old_id].outcome, STATUS_UNREACHABLE)
        cases = self.run_exports(to_pytest([self.store.get(old_id)]))
        self.assertIn("skipped: legacy trigger", next(iter(cases.values())))

    def test_changed_signature_or_failed_constructor_is_not_a_fix(self):
        cert = self.cert(rule="must not raise ZeroDivisionError", kind=OracleKind.CRASH)
        self.store.record(cert)
        for declaration in ["price, *, scale", "price, /, extra, *, step", "price"]:
            with self.subTest(declaration=declaration):
                self.write(f"def charge({declaration}):\n    return 0\n")
                self.assertEqual(self.store.recheck()[0].outcome, STATUS_UNREACHABLE)
        self.store.record(replace(cert, function="Cart.charge", receiver=Receiver(ReceiverKind.CONSTRUCT)))
        self.write("class Cart:\n    def __init__(self, rate):\n        self.rate = rate\n"
                   "    def charge(self, price, *, step):\n        return self.rate\n")
        check = self.store.recheck(function="Cart.charge")[0]
        self.assertEqual(check.outcome, STATUS_UNREACHABLE)
        self.assertIn("ReceiverConstructionFailed", check.detail)

    def test_changed_runtime_callable_is_not_a_fix(self):
        self.write("def charge(price, *, step):\n    return price - step\n"
                   "def replacement(price, *, size):\n    return price + size\ncharge = replacement\n")
        self.store.record(self.cert(kind=OracleKind.CRASH, rule="must not raise ZeroDivisionError"))
        check = self.store.recheck()[0]
        self.assertEqual(check.outcome, STATUS_UNREACHABLE)
        self.assertIn("step", check.detail)

    def test_only_the_stored_rule_can_demonstrate_its_regression(self):
        self.write("def charge(price, *, step):\n    return price + step\n")
        self.store.record(self.cert(), postconditions=["result < 0", "result == price + step"])
        self.assertEqual(self.store.recheck()[0].outcome, STATUS_FIXED)
        self.write("def charge(price, *, step):\n    return price - step\n")
        self.assertEqual(self.store.recheck()[0].outcome, STATUS_REGRESSED)

    def test_unchecked_rule_is_never_a_passing_recheck(self):
        self.write("def charge(price, *, step):\n    return object()\n")
        self.store.record(self.cert())
        check = self.store.recheck()[0]
        self.assertEqual(check.outcome, STATUS_UNREACHABLE)
        self.assertIn("could not be transferred", check.detail)
        self.write("def charge(price, *, step):\n    return 0\n")
        for rule in ["result > lost_name", "result === step", "1 / result > 0"]:
            with self.subTest(rule=rule):
                finding, _ = self.store.record(self.cert(rule=rule))
                checks = {r.finding.id: r for r in self.store.recheck()}
                self.assertEqual(checks[finding.id].outcome, STATUS_UNREACHABLE)
                self.assertIn("could not evaluate", checks[finding.id].detail)

    def test_sticky_regression_including_record_and_cli_json(self):
        self.write("def charge(price, *, step):\n    return price + step\n")
        cert = self.cert()
        self.store.record(cert)
        self.assertEqual(self.store.recheck()[0].outcome, STATUS_FIXED)
        self.write("def charge(price, *, step):\n    return price - step\n")
        argv = ["recheck", "--root", str(self.root)]
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(main([*argv, "--json"]), 1)
        self.assertEqual(json.loads(stdout.getvalue())["results"][0]["outcome"], STATUS_REGRESSED)
        found, regressed = self.store.record(cert)
        self.assertEqual(found.status, STATUS_REGRESSED)
        self.assertTrue(regressed)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(argv), 1)
        self.write("def charge(price, *, other):\n    return 3\n")
        check = self.store.recheck()[0]
        self.assertEqual(check.outcome, STATUS_UNREACHABLE)
        self.assertTrue(check.is_regression)
        self.write("def charge(price, *, step):\n    return price + step\n")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main([*argv, "--json"]), 0)

    def test_method_uses_the_recorded_receiver_and_exact_keywords(self):
        source = ("class Cart:\n    def __init__(self, fee):\n        self.fee = fee\n"
                  "    def charge(self, price, *, step):\n"
                  "        return price + step + self.fee\n"
                  "def example_cart():\n    return Cart(3)\n")
        self.write(source)
        cert = self.cert(function="Cart.charge")
        healthy, _ = self.store.record(replace(cert, receiver=Receiver(ReceiverKind.CONSTRUCT, (0,))))
        broken, _ = self.store.record(replace(cert, receiver=Receiver(ReceiverKind.EXPRESSION,
                                                                      source="example_cart()")))
        checks = {r.finding.id: r.outcome for r in self.store.recheck()}
        self.assertEqual(checks, {healthy.id: STATUS_FIXED, broken.id: "still_failing"})
        text = to_pytest(self.store.findings())
        self.assertCountEqual(self.run_exports(text).values(), [None, "Cart.charge broke " + cert.rule])
        self.write(source.replace("price + step + self.fee", "price + step"))
        self.assertEqual(list(self.run_exports(text).values()), [None, None])

    def test_nondeterminism_replays_the_keyword_call_more_than_once(self):
        source = ("total = 0\ndef charge(price, *, step):\n"
                  "    global total\n    total += step\n    return price + total\n")
        self.write(source)
        cert = self.cert(kind=OracleKind.NONDETERMINISM, rule="same input must produce the same result")
        finding, _ = self.store.record(cert)
        self.assertEqual(self.store.recheck()[0].outcome, "still_failing")
        text = to_pytest([finding])
        self.assertEqual(list(self.run_exports(text).values()), [cert.rule])
        self.write(source.replace("return price + total", "return price + step"))
        self.assertEqual(self.store.recheck()[0].outcome, STATUS_FIXED)
        self.assertEqual(list(self.run_exports(text).values()), [None])

    def test_nan_and_infinity_do_not_reproduce_each_others_finding(self):
        source = "def charge(price, *, step):\n    return float('nan')\n"
        self.write(source)
        cert = self.cert(kind=OracleKind.NON_FINITE, rule="not math.isnan(result)")
        found, _ = self.store.record(cert)
        text = to_pytest([found])
        self.assertEqual(self.store.recheck()[0].outcome, "still_failing")
        self.assertIn(cert.rule, next(iter(self.run_exports(text).values())))
        self.write(source.replace("'nan'", "'inf'"))
        self.assertEqual(self.store.recheck()[0].outcome, STATUS_FIXED)
        self.assertEqual(list(self.run_exports(text).values()), [None])

    def test_export_keeps_flat_submodule_and_src_package_initializer_distinct(self):
        pkg = self.root / "src" / "fees"
        init = self.write("def charge(price, *, step):\n    return __name__, price - step\n",
                          pkg / "__init__.py")
        sub = self.write("from . import charge as base\n"
                         "def charge(price, *, step):\n    return base(price, step=step)[1] * step\n",
                         pkg / "other.py")
        self.write("def charge(price, *, step):\n    return price * step\n")
        certs = [self.cert(file=str(init), rule='result == ("fees", price + step)'),
                 self.cert(file=str(sub), rule="result == (price + step) * step"),
                 self.cert(rule="result == price * step")]
        for cert in certs:
            self.store.record(cert)
        text = to_pytest(self.store.findings())
        bad = [v for v in self.run_exports(text).values() if v]
        self.assertCountEqual(bad, [f"charge broke {c.rule}" for c in certs[:2]])
        self.write("def charge(price, *, step):\n    return __name__, price + step\n", init)
        self.assertEqual(list(self.run_exports(text).values()), [None] * 3)


if __name__ == "__main__":
    unittest.main()
