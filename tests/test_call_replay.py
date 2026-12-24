"""Exact-call regressions. The targets in this package module only do arithmetic."""

import io
import math
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from buggy import cli, mcp, oracles
from buggy.inspection import body_insertion_point, find_function
from buggy.models import (
    Certificate, ExecResult, OracleKind, Outcome, Receiver, ReceiverKind,
    SEVERITY_PROPAGATED,
)
from buggy.prove import Config, investigate
from buggy.repair import Patch, _still_failing, propose
from buggy.specs import compile_condition

TARGET = Path(__file__)


def shifted(value: int, /, *, step: int, unused=10) -> int:
    return value - step


def divide(total: int, divisor: int, /, *, scale: int) -> float:
    return total * scale / divisor


class Meter:
    def __init__(self, amount: float):
        self.amount = amount

    def share(self, *, total: int):
        return total / self.amount

    def reading(self):
        return self.amount


# Deterministic alternation, so these tests don't depend on random timing.
_turn = False


def alternating(*, step: int):
    global _turn
    _turn = not _turn
    return -step if _turn else step


def alternating_crash():
    return 1 / 0 if alternating(step=1) < 0 else [][0]


def alternating_non_finite():
    return float('nan') if alternating(step=1) < 0 else float('inf')


class ExactCallTests(unittest.TestCase):
    def test_certificate_defaults_preserve_positional_callers(self):
        fields = ('shifted', 'example.py', [2], 1, 'result > 1',
                  OracleKind.POSTCONDITION, 'a', 's', 'r')
        cert = Certificate(*fields)
        self.assertEqual(cert.parameter_names, ())
        self.assertEqual(cert.kwargs, {})
        self.assertIsNot(cert.kwargs, Certificate(*fields).kwargs)
        self.assertEqual(cert.reproduce(), 'shifted(2)')

    def test_reproduction_is_python_for_expressions_and_non_finite_values(self):
        cert = Certificate(
            'Meter.share', 'example.py', [], None, 'must not raise ValueError',
            OracleKind.CRASH, 'a', 's', 'r',
            receiver=Receiver(ReceiverKind.EXPRESSION, source='Meter(0) if choice else Meter(1)'),
            kwargs={'total': [math.inf, 'inf']},
        )
        self.assertEqual(cert.reproduce(),
                         "(Meter(0) if choice else Meter(1)).share(total=[float('inf'), 'inf'])")

    def test_repair_checks_the_recorded_postcondition_even_if_another_fails(self):
        rule = 'result >= step + value'
        cert = Certificate('shifted', 'example.py', [1], 0, rule,
                           OracleKind.POSTCONDITION, 'a', 's', 'r', kwargs={'step': 7})
        other = compile_condition('result < 0')
        for posts in ([], [other, compile_condition(rule)]):
            with self.subTest(posts=[c.source for c in posts]):
                # Use Store's existing positional calling convention.
                def fails(value):
                    return _still_failing(ExecResult(Outcome.OK, value), cert,
                                          posts, ('value',), cert.args, (), ())
                self.assertTrue(fails(0))
                self.assertFalse(fails(8))  # Only the other rule fails now.

    def test_conditions_and_displays_use_the_proven_keywords(self):
        report = investigate(TARGET, 'shifted', preconditions=['value == step'],
                             postconditions=['result >= step'],
                             config=Config(max_executions=4))
        self.assertEqual(report.status, 'proven', report.note)
        cert = report.certificate
        self.assertEqual(cert.rule, 'result >= step')
        self.assertEqual(cert.parameter_names, ('value',))
        self.assertEqual(cert.args, [1])
        self.assertEqual(cert.kwargs, {'step': 1})
        self.assertEqual(shifted(*cert.args, **cert.kwargs), cert.observed)
        self.assertEqual(cert.reproduce(), 'shifted(1, step=1)')
        payload = mcp._report_payload(report)['certificate']
        self.assertEqual(payload['input'], [1])
        self.assertEqual(payload['kwargs'], cert.kwargs)
        self.assertEqual(payload['reproduce'], cert.reproduce())
        output = io.StringIO()
        with redirect_stdout(output):
            cli._print_report(report, verbose=False)
        self.assertIn(cert.reproduce(), output.getvalue())

    def test_an_explicit_receiver_is_not_replaced_by_generated_ones(self):
        report = investigate(TARGET, 'Meter.share',
                             config=Config(receiver='Meter(2)', max_executions=16))
        self.assertEqual(report.status, 'unconfirmed', report.note)
        self.assertEqual(report.executions, 1)
        report = investigate(TARGET, 'Meter.share',
                             config=Config(receiver='Meter(0)', max_executions=1))
        self.assertEqual(report.certificate.reproduce(), 'Meter(0).share(total=1)')

    def test_propagation_and_determinism_use_each_candidate_receiver(self):
        report = investigate(TARGET, 'Meter.reading', config=Config(
            max_executions=20, determinism_checks=1, determinism_sample=1))
        self.assertGreater(report.executions, 2, 'exercise more than the base receiver')
        self.assertEqual(report.status, 'unconfirmed', report.note)
        self.assertEqual(report.violations, [])

    def test_non_finite_keyword_values_count_as_inputs(self):
        result = ExecResult(Outcome.OK, math.nan)
        kwargs = {'values': [math.inf]}
        self.assertIsNone(oracles.check_non_finite(result, [], kwargs=kwargs))
        found, _ = oracles.check_postconditions(
            [compile_condition('result == values[0]')], result, [], (), kwargs=kwargs)
        self.assertEqual(found.severity, SEVERITY_PROPAGATED)

    def test_a_different_rule_or_exception_does_not_certify_the_first(self):
        for function, posts in (('alternating_crash', []),
                                ('alternating', ['result >= 0', 'result <= 0']),
                                ('alternating_non_finite', [])):
            with self.subTest(function=function):
                report = investigate(TARGET, function, postconditions=posts,
                                     config=Config(max_executions=1))
                self.assertTrue(report.violations, 'the first call really failed')
                self.assertEqual(report.status, 'unconfirmed')
                self.assertIsNone(report.certificate)

    def test_nondeterminism_certificate_retains_keywords(self):
        report = investigate(TARGET, 'alternating', config=Config(
            max_executions=2, determinism_checks=1, determinism_sample=1))
        self.assertIs(report.certificate.kind, OracleKind.NONDETERMINISM)
        self.assertEqual(report.certificate.reproduce(), 'alternating(step=1)')
        noop = Patch('noop', 'no change', 'control', 1, [])
        repaired = propose(TARGET, 'alternating', certificate=report.certificate,
                           patches=[noop])
        evidence = repaired.candidates[0][1]
        self.assertEqual(evidence.verdict, 'rejected')
        self.assertEqual(evidence.checked, 0, 'an alternating call is not a working baseline')

    def test_no_op_is_rejected_and_a_domain_guard_is_verified(self):
        # Use a non-default generated value: repair must replay the certificate,
        # not generate a fresh value from the current annotation.
        with patch('buggy.prove.required_keyword_arguments', return_value={'scale': 7}):
            report = investigate(TARGET, 'divide', config=Config(max_executions=1))
        cert = report.certificate
        self.assertEqual(cert.rule, 'must not raise ZeroDivisionError')
        source = TARGET.read_text(encoding='utf-8')
        info = find_function(source, 'divide')
        line, indent = body_insertion_point(source, info)
        noop = Patch('noop', 'no change', 'control', line, [])
        guard = Patch('guard', 'handle zero divisor in the stated domain', 'fix', line,
                      [indent + 'if divisor == 0 and total in (0, 1) and scale == 7:',
                       indent + '    return 0.0'])
        result = propose(TARGET, 'divide', certificate=cert, patches=[noop, guard],
                         preconditions=['scale == 7 and total in (0, 1)'],
                         baseline_inputs=[(None, [0, 0]), (None, [1, 2]), (None, [-1, 2])])
        evidence = {p.strategy: e for p, e in result.candidates}
        self.assertEqual(evidence['noop'].verdict, 'rejected')
        self.assertFalse(evidence['noop'].fixes_trigger)
        self.assertEqual(evidence['guard'].verdict, 'verified', evidence['guard'].reason)
        self.assertEqual(evidence['guard'].checked, 1)
        self.assertEqual(evidence['guard'].siblings_total, 1)
        self.assertEqual(evidence['guard'].siblings_fixed, 1)
