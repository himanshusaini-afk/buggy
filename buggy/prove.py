"""Finds a failing input and verifies it three ways before reporting it.

"Proof-carrying" means something limited here: there is no solver and no
symbolic reasoning. A finding is a certificate of observed failure, which is a
strong guarantee against false positives and no guarantee at all about inputs
never tried.

The three pillars:

- Admissibility: the input satisfies every precondition. Otherwise a "bug" may
  be a call the caller promised never to make. A precondition that cannot be
  evaluated blocks certification, because unknown is not the same as satisfied.
- Soundness: the same call must fail again. The receiver is rebuilt, but the
  worker may retain module-level state between calls.
- Reproducibility: at least 2 of 3 further runs reproduce the same failure
  class. The majority rule tolerates a flaky environment without accepting a
  one-off.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import oracles
from .executor import Executor, ExecutorError
from .generate import (
    MAX_COMBINATIONS,
    generate_arguments,
    ordinary_arguments,
    required_keyword_arguments,
    unsynthesisable_parameters,
)
from .inspection import (
    AmbiguousFunctionError,
    SourceSyntaxError,
    deliberate_raises,
    describe_unsupported,
    find_classes,
    find_function,
    find_functions,
    function_support,
    read_source,
)
from .specs import (
    Condition,
    SpecSyntaxError,
    compile_condition,
    preconditions_hold,
)
from .models import (
    SEVERITY_NORMAL,
    Certificate,
    ClassInfo,
    SEVERITY_TYPE_CONFUSION,
    ExecResult,
    FunctionInfo,
    OracleKind,
    Outcome,
    Receiver,
    ReceiverKind,
    Report,
    Signature,
    SpecWarning,
    Verdict,
    Violation,
)

__all__ = ["Config", "investigate", "investigate_file", "candidate_calls"]

REPRODUCTION_ATTEMPTS = 3
REPRODUCTIONS_REQUIRED = 2
"""Two of three. One reproduction could be luck; three in three would reject
findings in any environment with real jitter."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class Config:
    """Search and execution budget."""

    max_executions: int = MAX_COMBINATIONS
    """Inputs actually executed. Inputs rejected by a precondition do not count
    against this: a strict precondition would otherwise exhaust the budget
    before the function had been called more than a handful of times, quietly
    gutting coverage."""

    timeout: float = 2.0
    """Wall-clock budget per call, in seconds."""

    cpu_seconds: int = 10
    """Hard CPU ceiling for a worker, enforced by the OS."""

    determinism_checks: int = 0
    """Repeat executions per input to look for nondeterminism. Costs one extra
    execution per input per check, so it is off by default; the reproducibility
    pillar already re-runs anything that looks like a failure."""

    determinism_sample: int = 16
    """When determinism checking is on, check every Nth input rather than all."""

    stop_at_first: bool = True
    """Stop searching once a violation is certified. Finding the second bug in a
    function is rarely useful before the first one is fixed."""

    python: str | None = None
    address_mb: int | None = None
    seed: int = 0x8066

    receiver: str | None = None
    """An expression that builds the object an instance method is called on,
    e.g. ``Cart(items=[1, 2])``. Evaluated in the target module. When omitted,
    one is constructed from the class's own ``__init__`` signature."""

    max_receiver_attempts: int = 12
    """How many constructions to try before giving up on building a receiver."""


# --- Specification handling ---


@dataclass
class _Spec:
    preconditions: list[Condition] = field(default_factory=list)
    postconditions: list[Condition] = field(default_factory=list)
    warnings: list[SpecWarning] = field(default_factory=list)


def _compile_spec(preconditions: list[str],
                  postconditions: list[str]) -> _Spec:
    """Compile conditions, collecting a warning for each one that cannot be.

    This is the single most important behavioural difference from the original.
    There, conditions were compiled as JavaScript and every failure was
    swallowed, so a Python-syntax condition against a Python target did nothing
    and the investigation reported "no bug found" - indistinguishable from
    genuine safety. Here each failure is surfaced with the reason and, when the
    text looks like JavaScript, the Python equivalent.
    """
    out = _Spec()
    for role, texts, sink in (
        ("precondition", preconditions, out.preconditions),
        ("postcondition", postconditions, out.postconditions),
    ):
        for text in texts:
            try:
                sink.append(compile_condition(text))
            except SpecSyntaxError as exc:
                out.warnings.append(SpecWarning(condition=text, reason=str(exc), role=role))
    return out


# --- Verification ---


def _choose_receiver(
    executor: Executor,
    info: FunctionInfo,
    classes: dict[str, ClassInfo],
    config: Config,
) -> tuple[Receiver | None, str | None]:
    """Find a way to build the object an instance method is called on.

    Candidates are tried in order of how likely they are to produce a *valid*
    object, which is the reverse of how arguments are generated elsewhere: the
    goal here is something to call the method on, not a broken constructor.

    @returns (receiver, reason_if_impossible).
    """
    if config.receiver:
        receiver = Receiver(ReceiverKind.EXPRESSION, source=config.receiver)
        if not info.needs_receiver:
            # Supplying one for a plain function is a mistake worth naming
            # rather than quietly ignoring.
            return Receiver(), None
        ok, why = executor.can_construct(info.owner or "", receiver)
        return (receiver, None) if ok else (None, f"--receiver failed: {why}")

    if not info.needs_receiver:
        return Receiver(), None

    owner = classes.get(info.owner or "")
    if owner is None:
        return None, f"class {info.owner!r} not found"

    candidates: list[tuple[Any, ...]] = []
    init = owner.init
    if init is None or not init.callable_parameters:
        candidates.append(())
    else:
        required = [p for p in init.callable_parameters if not p.has_default]
        if not required:
            candidates.append(())
        candidates.append(tuple(ordinary_arguments(init)))
        for args in generate_arguments(init, limit=config.max_receiver_attempts):
            candidates.append(tuple(args))

    seen: set[str] = set()
    last: str | None = None
    attempts = 0
    for args in candidates:
        key = repr(args)
        if key in seen:
            continue
        seen.add(key)
        attempts += 1
        if attempts > config.max_receiver_attempts:
            break
        receiver = Receiver(ReceiverKind.CONSTRUCT, args=args)
        ok, why = executor.can_construct(owner.qualified_name, receiver)
        if ok:
            return receiver, None
        last = why

    return None, (
        f"could not build a {owner.name} to call the method on after "
        f"{attempts} attempt(s). Last failure: {last}. "
        f"Pass --receiver '{owner.name}(...)' to supply one."
    )


def candidate_calls(
    signature: Signature,
    init: Signature | None = None,
    receiver: Receiver | None = None,
    *,
    limit: int = MAX_COMBINATIONS,
    seed: int = 0x8066,
) -> list[tuple[Receiver | None, list[Any]]]:
    """The calls an investigation would try, for callers that need the same set.

    Used by :mod:`buggy.repair` to re-run exactly what the search ran, so a
    patch is judged against the inputs that actually exercised the function.
    """
    return _candidate_calls(signature, init, receiver, limit=limit, seed=seed)


def _candidate_calls(
    signature: Signature,
    init: Signature | None,
    base: Receiver | None,
    *,
    limit: int,
    seed: int,
) -> list[tuple[Receiver | None, list[Any]]]:
    """Every (receiver, arguments) pair to try, most attributable first.

    A method's input space is the product of its constructor arguments and its
    own. `Cart.average_price()` takes no arguments at all and its
    ZeroDivisionError lives entirely in `Cart([])`, so searching only method
    arguments would report it clean.

    Two phases keep blame legible: a known-good receiver against every argument
    list, so a finding is unambiguously about the method's arguments; then
    generated constructor arguments against ordinary ones, for defects that
    depend on the object's state.
    """
    method_args = generate_arguments(signature, limit=limit, seed=seed)

    # An explicit expression pins the receiver for the whole investigation.
    if base is None or base.kind is not ReceiverKind.CONSTRUCT:
        return [(base, args) for args in method_args]

    pairs: list[tuple[Receiver | None, list[Any]]] = [
        (base, args) for args in method_args
    ]

    if init is not None and init.callable_parameters:
        ordinary_method = ordinary_arguments(signature)
        seen = {repr(base.args)}
        for ctor_args in generate_arguments(init, limit=limit, seed=seed):
            key = repr(tuple(ctor_args))
            if key in seen:
                continue
            seen.add(key)
            pairs.append(
                (Receiver(ReceiverKind.CONSTRUCT, args=tuple(ctor_args)),
                 list(ordinary_method))
            )

    return pairs


def _same_failure(violation: Violation, result: ExecResult, spec: _Spec,
                  names: tuple[str, ...], receiver_args: tuple[Any, ...] = (), *,
                  kwargs: dict[str, Any] | None = None) -> bool:
    """Compare to the recorded rule using the same inputs as the search."""
    return oracles._matches_failure(
        violation.kind, violation.rule, result, violation.args, names,
        spec.postconditions, receiver_args, kwargs=kwargs,
    )


def _certify(
    executor: Executor,
    target: str,
    file: str,
    violation: Violation,
    spec: _Spec,
    names: tuple[str, ...],
    config: Config,
    receiver: Receiver | None = None,
    init_names: tuple[str, ...] = (),
    keywords: dict[str, Any] | None = None,
) -> tuple[Certificate | None, str | None]:
    """Run the three pillars. Returns the certificate, or None and a reason."""
    # Pillar 1: admissibility.
    receiver_args = receiver.args if receiver is not None else ()
    admissible, why = preconditions_hold(
        spec.preconditions, violation.args, names, init_names,
        receiver_args, kwargs=keywords,
    )
    if not admissible:
        return None, f"not certified - {why}"
    admissible_at = _now()

    # Nondeterminism is verified by its own definition rather than by re-running
    # a single expected outcome: the finding *is* that outcomes disagree.
    if violation.kind is OracleKind.NONDETERMINISM:
        results = executor.call_many(
            target, violation.args, oracles.NONDETERMINISM_ATTEMPTS, timeout=config.timeout,
            receiver=receiver, kwargs=keywords,
        )
        if not oracles.outcomes_differ(results):
            return None, "not certified - the outcome was consistent on re-execution"
        stamp = _now()
        return (
            Certificate(
                function=target, file=file, args=violation.args,
                observed=[r.value for r in results], rule=violation.rule,
                kind=violation.kind, admissible_at=admissible_at,
                sound_at=stamp, reproducible_at=stamp,
                reproductions=len(results), attempts=len(results),
                detail=violation.detail, receiver=receiver,
                kwargs=dict(keywords or {}), parameter_names=names,
            ),
            None,
        )

    # Pillar 2: soundness - observe it again on a fresh execution.
    rerun = executor.call(
        target, violation.args, timeout=config.timeout, receiver=receiver,
        kwargs=keywords,
    )
    if not _same_failure(violation, rerun, spec, names, receiver_args, kwargs=keywords):
        return None, "not certified - the failure did not recur on re-execution"
    sound_at = _now()

    # Pillar 3: reproducibility - majority of further attempts.
    repeats = executor.call_many(
        target, violation.args, REPRODUCTION_ATTEMPTS,
        timeout=config.timeout, receiver=receiver, kwargs=keywords,
    )
    reproduced = sum(
        _same_failure(violation, r, spec, names, receiver_args, kwargs=keywords)
        for r in repeats
    )
    if reproduced < REPRODUCTIONS_REQUIRED:
        return None, (
            f"not certified - reproduced only {reproduced} of "
            f"{REPRODUCTION_ATTEMPTS} times"
        )

    return (
        Certificate(
            function=target, file=file, args=violation.args,
            observed=violation.result, rule=violation.rule, kind=violation.kind,
            admissible_at=admissible_at, sound_at=sound_at,
            reproducible_at=_now(), reproductions=reproduced,
            attempts=REPRODUCTION_ATTEMPTS, detail=violation.detail,
            receiver=receiver, kwargs=dict(keywords or {}), parameter_names=names,
        ),
        None,
    )


# --- Entry points ---


def investigate(
    path: str | Path,
    function: str,
    *,
    preconditions: list[str] | None = None,
    postconditions: list[str] | None = None,
    config: Config | None = None,
    executor: Executor | None = None,
) -> Report:
    """Investigate one function.

    @param path: file containing the function.
    @param function: bare or qualified name (``usage`` or ``Budget.usage``).
    @param preconditions: Python expressions over the parameter names.
    @param postconditions: Python expressions, which may also use ``result``.
    @param executor: reuse an existing worker, for investigating several
        functions in one file without reloading the module each time.
    """
    config = config or Config()
    file_path = Path(path)
    started = time.perf_counter()

    def finish(report: Report) -> Report:
        report.duration_ms = (time.perf_counter() - started) * 1000
        return report

    try:
        source = read_source(file_path)
        info = find_function(source, function, str(file_path))
    except OSError as exc:
        return finish(Report(function=function, file=str(file_path),
                             status="skipped", note=f"could not read file: {exc}"))
    except (SourceSyntaxError, AmbiguousFunctionError) as exc:
        return finish(Report(function=function, file=str(file_path),
                             status="skipped", note=str(exc)))

    if info is None:
        available = ", ".join(
            f.qualified_name for f in find_functions(source, str(file_path))
        ) or "none"
        return finish(Report(
            function=function, file=str(file_path), status="skipped",
            note=f"function not found. Available: {available}",
        ))

    classes = find_classes(source, str(file_path))
    unsupported = describe_unsupported(
        info, classes, receiver_supplied=bool(config.receiver)
    )
    if unsupported:
        return finish(Report(function=function, file=str(file_path),
                             status="skipped", note=unsupported))

    return finish(_investigate_supported(
        file_path, function, source, info, classes, config,
        preconditions, postconditions, executor,
    ))


def _investigate_supported(
    file_path: Path, function: str, source: str, info: FunctionInfo,
    classes: dict[str, ClassInfo], config: Config,
    preconditions: list[str] | None, postconditions: list[str] | None,
    executor: Executor | None,
) -> Report:
    """Run the selected definition against the same source that was inspected."""
    spec = _compile_spec(list(preconditions or []),
                         list(postconditions or []))
    names = info.signature.names

    owned = executor is None
    if owned:
        try:
            executor = Executor(
                source, filename=str(file_path), python=config.python,
                timeout=config.timeout, cpu_seconds=config.cpu_seconds,
                address_mb=config.address_mb,
            )
        except ExecutorError as exc:
            return Report(function=function, file=str(file_path),
                          status="skipped", warnings=spec.warnings, note=str(exc))

    assert executor is not None
    try:
        if executor.load_error is not None:
            err = executor.load_error
            return Report(
                function=function, file=str(file_path), status="skipped",
                warnings=spec.warnings,
                note=(f"the module failed to load, so nothing can be proven: "
                      f"{err.exception_type}: {err.message}"),
            )

        receiver, why = _choose_receiver(executor, info, classes, config)
        if receiver is None:
            # Nothing can be called, so say that rather than investigating a
            # method that never runs and calling the silence "unconfirmed".
            return Report(
                function=function, file=str(file_path), status="skipped",
                warnings=spec.warnings, note=why,
            )

        owner = classes.get(info.owner or "")
        return _search(
            executor, info.qualified_name, str(file_path), info.signature,
            spec, names, config, receiver,
            init=owner.init if owner is not None else None,
            keywords=required_keyword_arguments(info.signature),
            deliberate=deliberate_raises(source, info, str(file_path)),
        )
    finally:
        if owned:
            executor.close()


def _weak_finding_note(violation: Violation, signature: Signature) -> str | None:
    """The explanation attached to a finding that is weak, and why.

    Type confusion on a parameter annotated with a project class is worth
    naming specifically. The generic advice says to constrain the parameter
    types, which is no help when the real problem is that the generator could
    not build the type at all: arguments cross a JSON pipe to the worker and an
    instance does not survive it, so the call was made with a stand-in of the
    wrong type and the AttributeError says nothing about the function.
    """
    if violation.severity != SEVERITY_TYPE_CONFUSION:
        return violation.advice

    unbuildable = unsynthesisable_parameters(signature)
    if not unbuildable:
        return violation.advice

    named = ", ".join(f"{name} ({annotation})" for name, annotation in unbuildable)
    return (
        f"this is type confusion, not a defect in the function: "
        f"{named} could not be constructed, so the call was made with a "
        f"stand-in of the wrong type. To cover it properly, call the function "
        f"from a test with real objects, or investigate a function that takes "
        f"plain values."
    )


def _search(
    executor: Executor,
    target: str,
    file: str,
    signature: Signature,
    spec: _Spec,
    names: tuple[str, ...],
    config: Config,
    receiver: Receiver | None = None,
    init: Signature | None = None,
    keywords: dict[str, Any] | None = None,
    deliberate: frozenset[str] = frozenset(),
) -> Report:
    """Generate, filter, execute, check, verify."""
    report = Report(function=target, file=file, status="unconfirmed",
                    warnings=list(spec.warnings), receiver=receiver)
    init_names = init.names if init is not None else ()

    candidates = _candidate_calls(
        signature, init, receiver,
        limit=max(config.max_executions * 2, 32), seed=config.seed,
    )
    report.candidates = len(candidates)

    unevaluable_posts: dict[str, str] = {}
    best: Violation | None = None
    best_receiver: Receiver | None = None
    """The most informative low-severity finding seen so far, used only if
    nothing better is found before the budget runs out."""

    for index, (call_receiver, args) in enumerate(candidates):
        if report.executions >= config.max_executions:
            break

        receiver_args = call_receiver.args if call_receiver is not None else ()
        admissible, _ = preconditions_hold(
            spec.preconditions, args, names, init_names, receiver_args,
            kwargs=keywords,
        )
        if not admissible:
            report.filtered += 1
            continue

        report.executions += 1
        try:
            result = executor.call(
                target, args, timeout=config.timeout, receiver=call_receiver,
                kwargs=keywords,
            )
        except ExecutorError:
            # The input could not be handed to the worker. A harness limit, not
            # a defect: skip it rather than report it.
            report.executions -= 1
            report.environment_errors += 1
            continue

        if result.exception_type == "ReceiverConstructionFailed":
            # The object could not be built with these constructor arguments, so
            # the method never ran. Nothing was learned, and it must not be
            # charged to the budget or blamed on the method.
            report.executions -= 1
            report.environment_errors += 1
            continue

        violation = oracles.check_timeout(result, args, config.timeout)

        if violation is None:
            violation = oracles.check_crash(result, args, deliberate)
            if violation is None and result.outcome in (
                Outcome.RAISED, Outcome.HARD_CRASH
            ):
                report.environment_errors += 1
                continue

        if violation is None:
            # The user's own postconditions are checked before the built-in
            # non-finite oracle. When a function returns NaN *and* the user
            # said `result >= 0`, both are true, and reporting the broken rule
            # in their words is more useful than reporting the NaN.
            violation, outcomes = oracles.check_postconditions(
                spec.postconditions, result, args, names,
                receiver_args=receiver_args, kwargs=keywords,
            )
            for condition, outcome in outcomes:
                if outcome.verdict is Verdict.UNEVALUABLE and outcome.reason:
                    unevaluable_posts.setdefault(condition.source, outcome.reason)

        if violation is None:
            violation = oracles.check_non_finite(
                result, args,
                receiver_args=receiver_args, kwargs=keywords,
            )

        if violation is None and config.determinism_checks > 0 \
                and index % config.determinism_sample == 0:
            repeats = executor.call_many(
                target, args, config.determinism_checks,
                timeout=config.timeout, receiver=call_receiver, kwargs=keywords,
            )
            report.executions += len(repeats)
            violation = oracles.check_determinism([result, *repeats], args)

        if violation is None:
            continue

        report.violations.append(violation)

        if violation.severity < SEVERITY_NORMAL:
            # Informative enough to report if it is all we find, not informative
            # enough to stop looking. Keep searching for something better.
            if best is None or violation.severity > best.severity:
                best, best_receiver = violation, call_receiver
            continue

        certificate, why = _certify(
            executor, target, file, violation, spec, names, config,
            call_receiver, init_names, keywords,
        )
        if certificate is not None:
            report.certificate = certificate
            report.receiver = call_receiver
            report.status = "proven"
            if config.stop_at_first:
                break
        elif why:
            report.note = why

    # The function was never actually called, so nothing was learned about it.
    # Saying "unconfirmed" here would present an absence of evidence as
    # evidence of absence, which is the failure mode this tool is built against.
    if report.executions == 0 and report.filtered > 0:
        report.status = "no_valid_input"
        report.note = (
            f"the preconditions rejected all {report.filtered} candidate "
            "inputs, so the function was never called. Relax them, or widen the "
            "parameter annotations so inputs of the right shape are generated."
        )
        return report

    # Nothing better turned up, so certify the weaker finding rather than
    # discard it. Reporting "unconfirmed" when a genuine failing input is in
    # hand would be the worst of both worlds.
    if report.certificate is None and best is not None:
        certificate, why = _certify(
            executor, target, file, best, spec, names, config,
            best_receiver, init_names, keywords,
        )
        if certificate is not None:
            report.certificate = certificate
            report.receiver = best_receiver
            report.status = "proven"
            report.note = _weak_finding_note(best, signature)
        elif why:
            report.note = why

    # A postcondition that never evaluated is reported, because the user is
    # entitled to know their stated property was not actually checked.
    for source, reason in unevaluable_posts.items():
        report.warnings.append(
            SpecWarning(condition=source, reason=reason, role="postcondition")
        )

    return report


def investigate_file(
    path: str | Path,
    *,
    config: Config | None = None,
    specs: dict[str, dict[str, list[str]]] | None = None,
    preconditions: list[str] | None = None,
    postconditions: list[str] | None = None,
    include_unsupported: bool = True,
    reuse_worker: bool = True,
) -> list[Report]:
    """Inspect one source snapshot, then investigate its functions in source order.

    By default this file API includes static skips and reuses one worker.
    Path scans disable reuse: state changed by one function must not affect
    another. Per-function specs override the corresponding common conditions.
    """
    config = config or Config()
    file_path = Path(path)
    source = read_source(file_path)
    try:
        # ast.parse alone accepts e.g. a module-level return. Check that even
        # a file with no functions can compile, without executing any code.
        compile(source, str(file_path), "exec", dont_inherit=True)
    except SyntaxError as exc:
        raise SourceSyntaxError(
            f"{file_path}:{exc.lineno or 0}:{exc.offset or 0}: {exc.msg}"
        ) from exc

    functions = find_functions(source, str(file_path))
    classes = find_classes(source, str(file_path))
    specs = specs or {}

    reports: list[Report] = []
    executor: Executor | None = None
    try:
        for info, reason in function_support(functions, classes, receiver_supplied=bool(config.receiver)):
            name = info.qualified_name
            if reason:
                if include_unsupported:
                    reports.append(Report(function=name, file=str(file_path),
                                          status="skipped", note=reason))
                continue

            entry = specs.get(name) or specs.get(info.name) or {}
            started = time.perf_counter()
            if reuse_worker and executor is None:
                try:
                    executor = Executor(
                        source, filename=str(file_path), python=config.python,
                        timeout=config.timeout, cpu_seconds=config.cpu_seconds,
                        address_mb=config.address_mb,
                    )
                except ExecutorError as exc:
                    reports.append(Report(function=name, file=str(file_path),
                                          status="skipped", note=str(exc)))
                    continue
            report = _investigate_supported(
                file_path, name, source, info, classes, config,
                entry.get("preconditions", preconditions),
                entry.get("postconditions", postconditions), executor,
            )
            report.duration_ms = (time.perf_counter() - started) * 1000
            reports.append(report)
    finally:
        if executor is not None:
            executor.close()
    return reports
