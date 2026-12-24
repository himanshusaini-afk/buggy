"""Records proven defects so they can be re-run later.

Deliberately narrower than the TypeScript implementation's Watchlist, which
distilled investigations into prose "lessons" and promoted them through local,
team and global tiers. The useful part of that idea does not need any of it.

A certificate is reproducible evidence: it names an exact call that failed. So
the artifact worth keeping is the trigger itself, because it can be executed
again and give a definitive answer rather than a recollection. That makes this
module a regression suite derived from proven defects:

    buggy investigate ... --record     store the certificate
    buggy recheck                      re-run every stored trigger
    buggy export-tests                 emit them as pytest cases

Every claim it makes is re-verified by execution. Nothing is inferred from
history, which is what made the original's lessons hard to trust.

Two things from that design are left out on purpose. A cross-project global
index writes to the user's home directory for a weak signal. And generating
hooks or steering files from defect counts is config synthesised from thin
evidence; a developer who wants a guardrail is better served by the pytest
export, which is specific and checkable.

The database lives at `.buggy/findings.db` in the project, created on first
use. Recording is opt-in: a tool that inspects your code should not start
writing files to it uninvited.
"""

from __future__ import annotations

import ast
import hashlib
import inspect
import json
import sqlite3
from dataclasses import InitVar, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .models import (Certificate, FunctionInfo, OracleKind, Outcome, ParamKind,
                     Receiver, ReceiverKind, Verdict, _call_literal)

__all__ = ["Store", "Finding", "RecheckResult", "DEFAULT_DIR",
           "project_root_for"]

DEFAULT_DIR = ".buggy"
DB_NAME = "findings.db"


def project_root_for(target: str | Path,
                     explicit: str | Path | None = None) -> Path:
    """Decide which directory owns the `.buggy/` for a given target file.

    An explicit root always wins. Otherwise the target's own directory is used,
    after walking up out of any package it sits in - the same rule Python uses
    to decide where a package begins.

    Both halves matter, and each was wrong at some point:

    - Using the file's directory alone put the database *inside* the package
      under inspection, where no reading command looked for it, so `--record`
      reported an id and `buggy findings` then said nothing was recorded.
    - Using the current directory alone is worse for the MCP server, whose cwd
      is wherever the client happened to launch it rather than the project it
      was asked about. It would scatter databases outside the project entirely.

    Walking out of the package satisfies both: it is independent of cwd, and it
    lands at the project root for a package layout while staying put for a
    standalone script.
    """
    if explicit is not None:
        return Path(explicit).resolve()

    path = Path(target).resolve()
    directory = path.parent if path.is_file() or path.suffix else path
    # Bounded, so a tree full of __init__.py cannot walk to the filesystem root.
    for _ in range(40):
        if not (directory / "__init__.py").exists():
            break
        parent = directory.parent
        if parent == directory:
            break
        directory = parent
    return directory

SCHEMA = """
CREATE TABLE IF NOT EXISTS findings (
  id              TEXT PRIMARY KEY,
  file            TEXT NOT NULL,
  function        TEXT NOT NULL,
  kind            TEXT NOT NULL,
  rule            TEXT NOT NULL,
  detail          TEXT,
  args_json       TEXT NOT NULL,
  observed_json   TEXT,
  receiver_json   TEXT,
  preconditions   TEXT NOT NULL DEFAULT '[]',
  postconditions  TEXT NOT NULL DEFAULT '[]',
  first_seen      TEXT NOT NULL,
  last_seen       TEXT NOT NULL,
  times_seen      INTEGER NOT NULL DEFAULT 1,
  status          TEXT NOT NULL DEFAULT 'open',
  status_at       TEXT NOT NULL,
  fix_applied     TEXT
);

CREATE TABLE IF NOT EXISTS checks (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  finding_id  TEXT NOT NULL REFERENCES findings(id),
  at          TEXT NOT NULL,
  outcome     TEXT NOT NULL,
  detail      TEXT
);

CREATE INDEX IF NOT EXISTS idx_findings_function ON findings(function);
CREATE INDEX IF NOT EXISTS idx_findings_status ON findings(status);
CREATE INDEX IF NOT EXISTS idx_checks_finding ON checks(finding_id);
"""

# Created on record, never on recall or recheck. Old databases and the shape
# of their findings/checks rows need no migration, and old ids stay referable.
_CALL_CONTEXT = """
CREATE TABLE IF NOT EXISTS finding_calls (
  finding_id      TEXT PRIMARY KEY REFERENCES findings(id),
  kwargs_json     TEXT NOT NULL,
  parameter_names TEXT NOT NULL
)
"""

STATUS_OPEN = "open"
STATUS_FIXED = "fixed"
STATUS_REGRESSED = "regressed"
"""Proven again after having been recorded as fixed. The single most useful
signal here: it means a fix did not hold."""
STATUS_UNREACHABLE = "unreachable"
"""The file or function is gone, so the trigger can no longer be run. Reported
rather than assumed fixed; a deleted function is not a repaired one."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _dumps(value: Any) -> str:
    """Serialise, keeping NaN and infinity.

    They are the evidence for a whole class of finding, and `json` round-trips
    them between two Python processes without loss.
    """
    return json.dumps(value, allow_nan=True, default=repr)


@dataclass
class Finding:
    """One recorded defect."""

    id: str
    file: str
    function: str
    kind: str
    rule: str
    detail: str | None
    args: list[Any]
    observed: Any
    receiver: Receiver | None
    preconditions: list[str]
    postconditions: list[str]
    first_seen: str
    last_seen: str
    times_seen: int
    status: str
    status_at: str
    fix_applied: str | None = None
    kwargs: dict[str, Any] = field(default_factory=dict)
    parameter_names: tuple[str, ...] = ()
    keywords_recorded: bool = True
    project_root: InitVar[Path | None] = None

    def __post_init__(self, project_root: Path | None) -> None:
        # The exporter may run from another cwd. Keep the lookup path out of
        # serialised findings; the portable path in the evidence is `file`.
        self._source_path = (project_root or Path()) / self.file

    def certificate(self) -> Certificate:
        """Rebuild a certificate, so the repair and oracle code can be reused.

        The three verification timestamps are the ones from when it was proven,
        carried through unchanged: re-deriving them now would claim a
        verification that did not happen.
        """
        return Certificate(
            function=self.function, file=self.file, args=self.args,
            observed=self.observed, rule=self.rule,
            kind=OracleKind(self.kind),
            admissible_at=self.first_seen, sound_at=self.first_seen,
            reproducible_at=self.first_seen, detail=self.detail,
            receiver=self.receiver, kwargs=self.kwargs,
            parameter_names=self.parameter_names,
        )

    def reproduce(self) -> str:
        """The call to paste into a REPL."""
        return self.certificate().reproduce()


@dataclass
class RecheckResult:
    finding: Finding
    outcome: str
    """`still_failing`, `fixed`, `regressed` or `unreachable`."""
    detail: str | None = None

    @property
    def is_regression(self) -> bool:
        return self.finding.status == STATUS_REGRESSED or self.outcome == STATUS_REGRESSED


class Store:
    """The findings database for one project."""

    def __init__(self, project_root: str | Path = ".",
                 path: str | Path | None = None) -> None:
        self.root = Path(project_root).resolve()
        self.path = (Path(path) if path is not None
                     else self.root / DEFAULT_DIR / DB_NAME)
        self._db: sqlite3.Connection | None = None

    # --- Lifecycle ---

    @property
    def db(self) -> sqlite3.Connection:
        if self._db is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._db = sqlite3.connect(str(self.path))
            self._db.row_factory = sqlite3.Row
            self._db.execute("PRAGMA journal_mode = WAL")
            self._db.execute("PRAGMA foreign_keys = ON")
            self._db.executescript(SCHEMA)
            self._db.commit()
        return self._db

    def close(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def exists(self) -> bool:
        return self.path.exists()

    # --- Paths ---

    def _relative(self, file: str | Path) -> str:
        """Store paths relative to the project, so the database is portable."""
        try:
            return str(Path(file).resolve().relative_to(self.root))
        except ValueError:
            return str(Path(file).resolve())

    def _absolute(self, stored: str) -> Path:
        candidate = Path(stored)
        return candidate if candidate.is_absolute() else self.root / candidate

    # --- Recording ---

    @staticmethod
    def identity(file: str, function: str, rule: str, args: list[Any], *,
                 kwargs: dict[str, Any] | None = None,
                 receiver: Receiver | None = None) -> str:
        """Keep the original positional id; extend it for a non-bare call."""
        material = "\x00".join([file, function, rule, _dumps(args)])
        if kwargs or (receiver is not None and receiver.needed):
            # Sort keyword names for deduplication, not for storage/replay.
            context = [receiver.to_payload() if receiver and receiver.needed else None,
                       sorted((kwargs or {}).items())]
            material += "\x00" + _dumps(context)
        return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]

    def record(
        self,
        certificate: Certificate,
        *,
        preconditions: list[str] | None = None,
        postconditions: list[str] | None = None,
    ) -> tuple[Finding, bool]:
        """Store a certificate.

        @returns (finding, is_regression). `is_regression` is True when this
            defect had previously been recorded as fixed, which is the signal
            worth acting on: the earlier fix did not hold.
        """
        rel = self._relative(certificate.file)
        key = (rel, certificate.function, certificate.rule, certificate.args)
        receiver = certificate.receiver
        fid = self.identity(*key, kwargs=certificate.kwargs, receiver=receiver)
        legacy_id = self.identity(*key)
        legacy = self.get(legacy_id)
        if legacy is not None:
            # Older versions keyed every receiver on the positional id. Adopt
            # that row only for the receiver it actually retained. Never guess
            # that a missing keyword used to have the newly observed value.
            if self.identity(*key, kwargs=legacy.kwargs, receiver=legacy.receiver) == fid:
                fid = legacy.id
            elif fid == legacy_id:
                # A legacy method already owns this id. Even a new bare call
                # must not overwrite its evidence or sever its check history.
                fid = hashlib.sha256(("bare\0" + legacy_id).encode()).hexdigest()[:16]
        previous = legacy if fid == legacy_id else self.get(fid)
        regression = previous is not None and previous.status in (STATUS_FIXED, STATUS_REGRESSED)
        now = _now()

        if previous is None:
            self.db.execute(
                "INSERT INTO findings (id, file, function, kind, rule, detail,"
                " args_json, observed_json, receiver_json, preconditions,"
                " postconditions, first_seen, last_seen, times_seen, status,"
                " status_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?)",
                (fid, rel, certificate.function, certificate.kind.value,
                 certificate.rule, certificate.detail,
                 _dumps(certificate.args), _dumps(certificate.observed),
                 _dumps(receiver.to_payload()) if receiver is not None else None,
                 _dumps(preconditions or []), _dumps(postconditions or []),
                 now, now, STATUS_OPEN, now),
            )
        else:
            status = STATUS_REGRESSED if regression else STATUS_OPEN
            self.db.execute(
                "UPDATE findings SET last_seen = ?, times_seen = times_seen + 1,"
                " status = ?, status_at = ?, observed_json = ?, detail = ?"
                " WHERE id = ?",
                (now, status, now, _dumps(certificate.observed),
                 certificate.detail, fid),
            )
        self.db.execute(_CALL_CONTEXT)
        self.db.execute(
            "INSERT INTO finding_calls (finding_id, kwargs_json, parameter_names)"
            " VALUES (?,?,?) ON CONFLICT(finding_id) DO UPDATE SET"
            " kwargs_json = excluded.kwargs_json, parameter_names = excluded.parameter_names",
            (fid, _dumps(certificate.kwargs), _dumps(certificate.parameter_names)),
        )
        self.db.commit()
        return self.get(fid), regression  # type: ignore[return-value]

    def mark_fixed(self, finding_id: str, fix: str | None = None) -> None:
        """Record that a defect is believed fixed.

        Only `recheck` sets this, from an observed pass. Marking it from a
        generated patch would record an intention as a result.
        """
        self.db.execute(
            "UPDATE findings SET status = ?, status_at = ?, fix_applied = ?"
            " WHERE id = ?",
            (STATUS_FIXED, _now(), fix, finding_id),
        )
        self.db.commit()

    def _log_check(self, finding_id: str, outcome: str,
                   detail: str | None) -> None:
        self.db.execute(
            "INSERT INTO checks (finding_id, at, outcome, detail)"
            " VALUES (?,?,?,?)",
            (finding_id, _now(), outcome, detail),
        )
        self.db.commit()

    # --- Reading ---

    def _select_findings(self) -> str:
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table'"
                           " AND name = 'finding_calls'").fetchone():
            return ("SELECT findings.*, kwargs_json, parameter_names FROM findings"
                    " LEFT JOIN finding_calls ON finding_id = findings.id")
        return ("SELECT findings.*, NULL AS kwargs_json, NULL AS parameter_names"
                " FROM findings")

    def _to_finding(self, row: sqlite3.Row) -> Finding:
        receiver = None
        if row["receiver_json"]:
            payload = json.loads(row["receiver_json"])
            receiver = Receiver(
                kind=ReceiverKind(payload.get("kind", "none")),
                args=tuple(payload.get("args") or ()),
                source=payload.get("source"),
            )
        return Finding(
            id=row["id"], file=row["file"], function=row["function"],
            kind=row["kind"], rule=row["rule"], detail=row["detail"],
            args=json.loads(row["args_json"]),
            kwargs=json.loads(row["kwargs_json"] or "{}"),
            parameter_names=tuple(json.loads(row["parameter_names"] or "[]")),
            keywords_recorded=row["kwargs_json"] is not None,
            project_root=self.root,
            observed=json.loads(row["observed_json"]) if row["observed_json"] else None,
            receiver=receiver,
            preconditions=json.loads(row["preconditions"]),
            postconditions=json.loads(row["postconditions"]),
            first_seen=row["first_seen"], last_seen=row["last_seen"],
            times_seen=row["times_seen"], status=row["status"],
            status_at=row["status_at"], fix_applied=row["fix_applied"],
        )

    def get(self, finding_id: str) -> Finding | None:
        row = self.db.execute(self._select_findings() + " WHERE findings.id = ?",
                              (finding_id,)).fetchone()
        return self._to_finding(row) if row else None

    def findings(
        self,
        *,
        function: str | None = None,
        file: str | Path | None = None,
        status: str | None = None,
    ) -> list[Finding]:
        """Recorded defects, newest first."""
        clauses, params = [], []
        if function:
            # Accept a bare name for a class member, since that is how people
            # refer to one in conversation.
            clauses.append("(function = ? OR function LIKE ?)")
            params += [function, f"%.{function}"]
        if file:
            clauses.append("file = ?")
            params.append(self._relative(file))
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.db.execute(
            self._select_findings() + where + " ORDER BY last_seen DESC", params
        ).fetchall()
        return [self._to_finding(r) for r in rows]

    def summary(self) -> dict[str, Any]:
        counts = {
            r["status"]: r["n"] for r in self.db.execute(
                "SELECT status, COUNT(*) AS n FROM findings GROUP BY status")
        }
        total = sum(counts.values())
        return {
            "database": str(self.path),
            "total": total,
            "by_status": counts,
            "regressed": counts.get(STATUS_REGRESSED, 0),
            "checks_run": self.db.execute(
                "SELECT COUNT(*) AS n FROM checks").fetchone()["n"],
        }

    # --- Rechecking ---

    def recheck(
        self,
        *,
        timeout: float = 2.0,
        function: str | None = None,
        python: str | None = None,
    ) -> list[RecheckResult]:
        """Re-run every stored trigger and report what happened now.

        This is the whole point of recording. Each answer comes from executing
        the call again, so "fixed" means observed to pass, not inferred from a
        patch having been offered.
        """
        results: list[RecheckResult] = []
        for finding in self.findings(function=function):
            still, detail = _replay(finding, self._absolute(finding.file), timeout, python)
            if still is None:
                outcome = STATUS_UNREACHABLE
            elif not still:
                outcome = STATUS_FIXED
            elif finding.status in (STATUS_FIXED, STATUS_REGRESSED):
                outcome = STATUS_REGRESSED
            else:
                outcome = "still_failing"
            results.append(self._settle(finding, outcome, detail))
        return results

    def _settle(self, finding: Finding, outcome: str,
                detail: str | None) -> RecheckResult:
        """Log the check and move the finding's status to match."""
        self._log_check(finding.id, outcome, detail)
        if outcome == STATUS_UNREACHABLE and finding.status in (STATUS_FIXED, STATUS_REGRESSED):
            # Inconclusive replay doesn't erase the last observed fix or
            # regression. The checks table records why we couldn't judge it.
            return RecheckResult(finding, outcome, detail)
        status = {"still_failing": STATUS_OPEN}.get(outcome, outcome)
        self.db.execute(
            "UPDATE findings SET status = ?, status_at = ? WHERE id = ?",
            (status, _now(), finding.id),
        )
        self.db.commit()
        refreshed = self.get(finding.id) or finding
        return RecheckResult(refreshed, outcome, detail)


def _legacy_keywords(finding: Finding, info: FunctionInfo) -> str | None:
    if not finding.keywords_recorded:
        keywords = [p.name for p in info.signature.parameters if p.kind is ParamKind.KEYWORD_ONLY]
        if keywords:
            return ("legacy trigger did not retain keyword arguments; cannot replay "
                    + ", ".join(keywords))
    return None


def _binding_problem(finding: Finding, info: FunctionInfo) -> str | None:
    """Check the call shape without importing the target in this process."""
    if info.is_nested or info.is_property or info.kind.startswith("async"):
        return "the recorded synchronous function is no longer callable as recorded"
    if info.needs_receiver != bool(finding.receiver and finding.receiver.needed):
        return "the recorded receiver no longer matches the method"
    if problem := _legacy_keywords(finding, info):
        return problem
    params = [inspect.Parameter(p.name, getattr(inspect.Parameter, p.kind.name),
                                default=None if p.has_default else inspect.Parameter.empty)
              for p in info.signature.parameters]
    try:
        inspect.Signature(params).bind(*finding.args, **finding.kwargs)
    except (ValueError, TypeError) as exc:
        return f"recorded arguments no longer bind: {exc}"
    return None


def _replay(finding: Finding, path: Path, timeout: float,
            python: str | None) -> tuple[bool | None, str]:
    """Does this exact call still violate its rule? None means we couldn't judge."""
    from . import oracles
    from .executor import Executor, ExecutorError
    from .inspection import AmbiguousFunctionError, find_function, read_source
    from .repair import _still_failing
    from .specs import SpecSyntaxError, compile_condition

    try:
        source = read_source(path)
        info = find_function(source, finding.function, str(path))
    except FileNotFoundError:
        return None, f"file is gone: {finding.file}"
    except AmbiguousFunctionError as exc:
        return None, str(exc)
    except (OSError, SyntaxError, ValueError) as exc:
        return None, f"cannot read or parse {finding.file}: {exc}"
    if info is None or info.qualified_name != finding.function:
        return None, f"function no longer exists: {finding.function}"
    problem = _binding_problem(finding, info)
    if problem:
        return None, problem

    cert = finding.certificate()
    try:
        with Executor(source, filename=str(path), timeout=timeout, python=python) as executor:
            if executor.load_error is not None:
                return None, f"module will not load: {executor.load_error.message}"
            # Nondeterminism is a statement about several calls, never one.
            runs = executor.call_many(finding.function, finding.args,
                                      5 if cert.kind is OracleKind.NONDETERMINISM else 1,
                                      kwargs=finding.kwargs, receiver=finding.receiver)
    except ExecutorError as exc:
        return None, str(exc)

    for run in runs:
        if oracles.is_environment_error(run) or run.outcome is Outcome.HARD_CRASH:
            return None, f"could not execute trigger: {run.exception_type}: {run.message}"
        if run.outcome is Outcome.TIMEOUT and cert.kind is not OracleKind.TIMEOUT:
            return None, run.message or "the replay timed out"
        # A decorator or rebinding can change the runtime callable's signature
        # even if the definition parsed above still accepts the arguments.
        if run.exception_type == "TypeError" and f'File "{path}"' not in (run.traceback_text or ""):
            return None, f"call did not enter target: {run.message}"

    if cert.kind is OracleKind.NONDETERMINISM:
        differs = oracles.outcomes_differ(runs)
        return differs, ("outcomes differed" if differs else "outcomes agreed on five calls")

    result = runs[0]
    names = cert.parameter_names or info.signature.names
    receiver_args = finding.receiver.args if finding.receiver else ()
    if cert.kind in (OracleKind.POSTCONDITION, OracleKind.NON_FINITE):
        if not result.value_is_usable:
            reason = (f"return type {result.value_type} could not be transferred"
                      if result.ok else f"{result.exception_type}: {result.message}")
            return None, f"could not evaluate {cert.rule!r}: {reason}"
        try:
            condition = compile_condition(cert.rule)
        except SpecSyntaxError as exc:
            return None, f"could not evaluate {cert.rule!r}: {exc}"
        # Only this certificate's rule is being tested. Another rule failing
        # is not evidence of a regression; an unchecked rule isn't a fix.
        _, [(_, judged)] = oracles.check_postconditions(
            [condition], result, finding.args, names, receiver_args, kwargs=finding.kwargs)
        if judged.verdict is Verdict.UNEVALUABLE:
            return None, f"could not evaluate {cert.rule!r}: {judged.reason}"
        if cert.kind is OracleKind.POSTCONDITION:
            still = judged.verdict is Verdict.FALSE
        else:
            still = _still_failing(result, cert, [], names, finding.args, (), receiver_args)
    else:
        still = _still_failing(result, cert, [], names, finding.args, (), receiver_args)
    detail = (f"now returns {result.value!r}" if result.ok
              else f"{result.exception_type or result.outcome.value}: {result.message}")
    return still, detail


# --- pytest export ---


_HEADER = '''"""Regression tests generated by buggy from proven defects.

Each test replays an exact call that was observed to fail, so a defect that
comes back fails a test instead of reaching production. Generated by:

    buggy export-tests

Safe to edit. Re-running the command overwrites this file, so move anything you
want to keep. Run in the project's import environment (for a src layout,
install the project or put its src directory on the Python path).
"""

import math
from importlib import import_module
'''


def _export_module(finding: Finding) -> str:
    """Use the regular package name, independent of the database location."""
    path = finding._source_path.resolve()
    parts = path.relative_to(project_root_for(path)).with_suffix("").parts
    return ".".join(parts[:-1] if path.name == "__init__.py" else parts)


def _export_info(finding: Finding) -> FunctionInfo | None:
    # Inspect old positional records with no binding names. Never import the
    # user's code merely to generate a test.
    from .inspection import find_function, read_source

    try:
        source = read_source(finding._source_path)
        return find_function(source, finding.function, finding.file)
    except (OSError, SyntaxError, ValueError):
        return None


def _export_postcondition(finding: Finding, call: str, names: tuple[str, ...]) -> list[str]:
    from .specs import SAFE_NAMES, SpecSyntaxError, build_bindings, compile_condition

    try:
        condition = compile_condition(finding.rule)
    except SpecSyntaxError as exc:
        return [f"    raise AssertionError({str(exc)!r})"]
    bindings = build_bindings(names, finding.args, kwargs=finding.kwargs)
    missing = sorted(condition.names - bindings.keys() - SAFE_NAMES.keys() - {"result"})
    if missing:
        reason = "cannot evaluate stored rule: unknown name(s): " + ", ".join(missing)
        return [f"    raise AssertionError({reason!r})"]
    used = {k: v for k, v in bindings.items() if k in condition.names}
    expr = ast.unparse(ast.parse(condition.source, mode="eval").body)
    assertion = f"assert ({expr}), {f'{finding.function} broke {finding.rule}'!r}"
    lines = [f"    result = {call}"]
    if used:
        # A separate scope lets parameters legitimately shadow names such as
        # `float`, `math` or `result` without changing the call above.
        lines.extend(["", f"    def check({', '.join(used)}):", f"        {assertion}", ""])
        values = ", ".join(f"{k}={_call_literal(v)}" for k, v in used.items())
        lines.append(f"    check({values})")
    else:
        lines.append(f"    {assertion}")
    return lines


def to_pytest(findings: list[Finding]) -> str:
    """Render findings as a pytest module.

    Each test asserts the failure is *gone*, so the file passes once the
    defects are fixed and fails if any returns. That direction matters: a test
    asserting the bug still exists would have to be deleted when fixed, which
    is how regression suites rot.
    """
    lines = [_HEADER]
    seen: set[str] = set()

    for finding in findings:
        name = ("test_" + finding.function.replace(".", "_").lower()
                + "_" + finding.kind + "_" + finding.id)
        if name in seen:
            continue
        seen.add(name)

        cert = finding.certificate()
        doc = (f"{finding.rule}\n\nProven {finding.first_seen[:10]}. "
               f"Trigger: {cert.reproduce()}")
        if finding.detail:
            doc += f"\nObserved: {finding.detail}"
        lines.extend(["", "", f"def {name}():", f"    {doc!r}"])
        names = finding.parameter_names
        if not finding.keywords_recorded or (finding.kind == "postcondition" and finding.args and not names):
            info = _export_info(finding)
            if info is not None:
                if problem := _legacy_keywords(finding, info):
                    lines.extend(["    from unittest import SkipTest", f"    raise SkipTest({problem!r})"])
                    continue
                names = names or info.signature.names
        lines.append(f"    target_module = import_module({_export_module(finding)!r})")
        if cert.receiver is not None and cert.receiver.kind is ReceiverKind.EXPRESSION:
            # The worker resolves explicit receiver expressions (e.g. a factory
            # call) in the target module, not in the caller's globals.
            expr = f"eval({cert.receiver.source!r}, vars(target_module))"
            receiver = replace(cert.receiver, source=expr)
            call = replace(cert, receiver=receiver).reproduce()
        else:
            call = replace(cert, function="target_module." + cert.function).reproduce()

        kind = finding.kind
        if kind == "crash":
            exception = (finding.rule.removeprefix("must not raise ").strip()
                         or "Exception")
            lines.append("    try:")
            lines.append(f"        {call}")
            lines.append("    except Exception as exc:")
            lines.append(f"        if type(exc).__name__ == {exception!r}:")
            lines.append("            import pytest")
            message = f"{finding.function} still raises {exception}: "
            lines.append(f"            pytest.fail({message!r} + str(exc))")
            lines.append("        raise")
        elif kind == "non_finite":
            # The oracle records NaN and infinity under distinct rules. Moving
            # from one to the other doesn't reproduce this particular finding.
            other = "isinf" if cert.rule == "not math.isnan(result)" else "isnan"
            lines.extend([f"    result = {call}",
                          f"    assert math.isfinite(result) or math.{other}(result), "
                          + repr(f"{finding.function} broke {cert.rule}")])
        elif kind == "postcondition":
            lines.extend(_export_postcondition(finding, call, names))
        elif kind == "timeout":
            lines.append("    # Was not terminating. Keep the bound tight so a")
            lines.append("    # regression fails fast rather than hanging CI.")
            lines.append("    import threading")
            lines.append("    done = []")
            lines.append(f"    thread = threading.Thread("
                         f"target=lambda: done.append({call}), daemon=True)")
            lines.append("    thread.start()")
            lines.append("    thread.join(timeout=5)")
            lines.append("    assert done, "
                         f'"{finding.function} did not finish within 5s"')
        elif kind == "nondeterminism":
            lines.extend(["    import json", "", "    def observe():", "        try:",
                          f"            value = {call}", "        except Exception as exc:",
                          "            return 'raised', type(exc).__name__",
                          "        return 'ok', json.dumps(value, sort_keys=True, default=repr)",
                          "", "    assert len({observe() for _ in range(5)}) == 1, "
                          + repr(finding.rule)])
        else:
            lines.append(f"    raise AssertionError({'Unknown rule kind: ' + kind!r})")

    return "\n".join(lines) + "\n"
