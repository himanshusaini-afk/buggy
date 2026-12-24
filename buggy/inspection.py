"""Reads function signatures and spans out of Python source, via `ast`.

The stdlib rather than tree-sitter, deliberately: `ast` is always present,
always correct for the running Python, gives exact spans, and cannot be
configured into the wrong language. The TypeScript original loaded a native
grammar chosen once per process and fell back silently to the TypeScript
grammar when the Python one failed to load, producing confidently wrong results.

Two things it gets right that the original did not:

- `self` and `cls` are not parameters. Counting them made every method's arity
  one too high, so the fuzzer called with a spare argument and got a TypeError
  that looks exactly like the defect it is meant to find.
- Nested and class-scoped functions are distinguished. A function defined
  inside another cannot be reached by name after the module runs, so it is
  reported rather than investigated and found "clean".
"""

from __future__ import annotations

import ast
import re
import tokenize
from collections.abc import Iterator
from pathlib import Path

from .models import ClassInfo, FunctionInfo, Parameter, ParamKind, Signature

__all__ = [
    "find_functions",
    "find_function",
    "find_classes",
    "function_source",
    "non_code_lines",
    "parse",
    "describe_unsupported",
    "typevar_names",
    "read_source",
    "function_support",
    "SourceSyntaxError",
    "AmbiguousFunctionError",
]

_RECEIVERS = ("self", "cls")
_MULTIPLE_IMPLEMENTATIONS = "multiple implementations share this qualified name in the file"


class SourceSyntaxError(SyntaxError):
    """The target file is not valid Python. Reported with line and column."""


class AmbiguousFunctionError(ValueError):
    """A name can bind to more than one concrete definition in this file."""


def read_source(path: str | Path) -> str:
    """Read Python source using its encoding cookie or UTF-8 BOM, as Python does."""
    try:
        with tokenize.open(path) as stream:
            return stream.read()
    except UnicodeError as exc:
        raise OSError(f"could not decode {path}: {exc}") from exc
    except SyntaxError as exc:  # invalid or conflicting encoding cookie
        raise SourceSyntaxError(
            f"{path}:{exc.lineno or 0}:{exc.offset or 0}: {exc.msg}"
        ) from exc


def parse(source: str, filename: str = "<target>") -> ast.Module:
    """Parse source into a module tree.

    @raises SourceSyntaxError: with the position, so the caller can point at it.
    """
    try:
        return ast.parse(source, filename=filename)
    except SyntaxError as exc:
        raise SourceSyntaxError(
            f"{filename}:{exc.lineno or 0}:{(exc.offset or 0)}: {exc.msg}"
        ) from exc


# --- Signatures ---


def _annotation_text(node: ast.expr | None) -> str | None:
    """Render an annotation back to source text, e.g. ``list[int]``."""
    if node is None:
        return None
    try:
        return ast.unparse(node)
    except Exception:  # pragma: no cover - unparse is total in practice
        return None


def _is_empty_body(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Whether the body is only a docstring, `...` or `pass`."""
    for statement in node.body:
        if isinstance(statement, ast.Pass):
            continue
        if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant):
            if statement.value.value is Ellipsis or isinstance(statement.value.value, str):
                continue
        return False
    return True


def _decorator_names(node: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[str, ...]:
    names: list[str] = []
    for dec in node.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        try:
            names.append(ast.unparse(target))
        except Exception:  # pragma: no cover
            continue
    return tuple(names)


def _signature(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    drop_receiver: bool,
    typevars: frozenset[str] = frozenset(),
) -> Signature:
    a = node.args
    params: list[Parameter] = []

    # Defaults align to the END of posonly+args, so index from the right.
    positional = list(a.posonlyargs) + list(a.args)
    first_default = len(positional) - len(a.defaults)

    for index, arg in enumerate(positional):
        kind = (
            ParamKind.POSITIONAL_ONLY
            if index < len(a.posonlyargs)
            else ParamKind.POSITIONAL_OR_KEYWORD
        )
        params.append(
            Parameter(
                name=arg.arg,
                annotation=_annotation_text(arg.annotation),
                has_default=index >= first_default,
                kind=kind,
            )
        )

    if a.vararg is not None:
        params.append(
            Parameter(a.vararg.arg, _annotation_text(a.vararg.annotation),
                      False, ParamKind.VAR_POSITIONAL)
        )

    for arg, default in zip(a.kwonlyargs, a.kw_defaults):
        params.append(
            Parameter(arg.arg, _annotation_text(arg.annotation),
                      default is not None, ParamKind.KEYWORD_ONLY)
        )

    if a.kwarg is not None:
        params.append(
            Parameter(a.kwarg.arg, _annotation_text(a.kwarg.annotation),
                      False, ParamKind.VAR_KEYWORD)
        )

    if drop_receiver and params and params[0].name in _RECEIVERS:
        params = params[1:]

    # A definition may introduce its own PEP 695 type parameters on top of
    # the module's, as in `def first[T](xs: list[T]) -> T`.
    own = frozenset(
        name for name in (getattr(p, 'name', None)
                          for p in getattr(node, 'type_params', ()) or ())
        if isinstance(name, str)
    )
    return Signature(
        parameters=tuple(params),
        return_annotation=_annotation_text(node.returns),
        typevars=typevars | own,
    )


# --- Discovery ---


def typevar_names(source: str, filename: str = "<target>") -> frozenset[str]:
    """Names bound to a type variable in this module.

    A type variable is a wildcard, not a type: `def first(xs: list[_T]) -> _T`
    says the element type is unconstrained, so the honest corpus for it is the
    one used when there is no annotation at all. Treated as a class name
    instead, `_T` looked like a project type that could not be constructed, and
    157 parameters across 38 real packages were described that way.

    Both spellings are collected: the assignment form `_T = TypeVar("_T")`, and
    the PEP 695 parameter lists in `def f[T](...)` and `class C[T]:`.
    """
    return _typevars_of_tree(parse(source, filename))


def _typevars_of_tree(tree: ast.AST) -> frozenset[str]:
    """The same, for a tree already parsed by the caller."""
    names: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            func = node.value.func
            called = (func.attr if isinstance(func, ast.Attribute)
                      else func.id if isinstance(func, ast.Name) else "")
            if called in ("TypeVar", "TypeVarTuple", "ParamSpec"):
                names.update(t.id for t in node.targets
                             if isinstance(t, ast.Name))
        # PEP 695: the type parameters are attached to the definition itself.
        for attribute in ("type_params",):
            for param in getattr(node, attribute, ()) or ():
                name = getattr(param, "name", None)
                if isinstance(name, str):
                    names.add(name)

    return frozenset(names)


def find_classes(source: str, filename: str = "<target>") -> dict[str, ClassInfo]:
    """Every class in the file, keyed by qualified name, with its constructor.

    The constructor signature is what makes instance methods reachable: to call
    ``Cart.total`` something has to build a ``Cart`` first.
    """
    tree = parse(source, filename)
    typevars = _typevars_of_tree(tree)
    classes: dict[str, ClassInfo] = {}

    def visit(node: ast.AST, stack: tuple[str, ...]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                qualified = ".".join(stack + (child.name,))
                init = None
                variadic_only = False
                for member in child.body:
                    if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                            and member.name == "__init__":
                        init = _signature(member, drop_receiver=True,
                                          typevars=typevars)
                        variadic_only = (
                            not init.callable_parameters
                            and any(p.is_variadic for p in init.parameters)
                        )
                        break
                classes[qualified] = ClassInfo(
                    name=child.name, qualified_name=qualified, line=child.lineno,
                    init=init, init_is_variadic=variadic_only,
                )
                visit(child, stack + (child.name,))
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue  # classes inside functions are not reachable by name
            else:
                visit(child, stack)

    visit(tree, ())
    return classes


def find_functions(source: str, filename: str = "<target>") -> list[FunctionInfo]:
    """Every function and method in the file, in source order.

    Walks the tree explicitly rather than with ``ast.walk`` so that each
    function's enclosing classes and functions are known, which is what
    determines its qualified name, whether it takes a receiver, and whether it
    is reachable by name at all.
    """
    tree = parse(source, filename)
    typevars = _typevars_of_tree(tree)
    found: list[FunctionInfo] = []

    def visit(node: ast.AST, class_stack: tuple[str, ...], in_function: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                visit(child, class_stack + (child.name,), in_function)
                continue

            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                decorators = _decorator_names(child)
                is_method = bool(class_stack) and not in_function
                is_static = "staticmethod" in decorators
                is_class_method = "classmethod" in decorators
                is_property = "property" in decorators

                # An instance method's first parameter is the receiver, and so
                # is a classmethod's. A staticmethod has none.
                drop_receiver = is_method and not is_static
                signature = _signature(child, drop_receiver=drop_receiver,
                                       typevars=typevars)

                is_async = isinstance(child, ast.AsyncFunctionDef)
                if is_method:
                    kind = "async_method" if is_async else "method"
                else:
                    kind = "async_function" if is_async else "function"

                # An overload signature or an empty placeholder is not the
                # implementation. click declares get_current_context three
                # times, two of them @t.overload stubs, and investigating a
                # stub reports the real function's documented RuntimeError as
                # a defect three times over.
                is_stub = (
                    any(d.split(".")[-1] == "overload" for d in decorators)
                    or _is_empty_body(child)
                )

                qualified = ".".join(class_stack + (child.name,))

                found.append(
                    FunctionInfo(
                        name=child.name,
                        qualified_name=qualified,
                        kind=kind,
                        line=child.lineno,
                        end_line=getattr(child, "end_lineno", child.lineno) or child.lineno,
                        signature=signature,
                        is_nested=in_function,
                        needs_receiver=is_method and not (is_static or is_class_method),
                        decorators=decorators,
                        is_property=is_property,
                        is_stub=is_stub,
                        owner=".".join(class_stack) if class_stack else None,
                        is_dunder=(
                            child.name.startswith("__") and child.name.endswith("__")
                        ),
                    )
                )
                visit(child, class_stack, True)
                continue

            visit(child, class_stack, in_function)

    visit(tree, (), False)
    return found


def _implementations(functions: list[FunctionInfo]) -> dict[str, FunctionInfo | None]:
    """Index reachable concrete bodies by qualified name. None means ambiguous."""
    by_name: dict[str, FunctionInfo | None] = {}
    for info in functions:
        if not info.is_nested and not info.is_stub:
            name = info.qualified_name
            by_name[name] = None if name in by_name else info
    return by_name


def find_function(
    source: str,
    name: str,
    filename: str = "<target>",
) -> FunctionInfo | None:
    """Locate one function by bare or qualified name, preferring its concrete body.

    A bare name prefers a module-level function over a method. Without an
    implementation, return the declaration so the caller can explain the skip.
    Raise AmbiguousFunctionError when distinct bodies may bind the same name.
    """
    functions = find_functions(source, filename)
    match = next((f for f in functions if f.qualified_name == name), None)
    if match is None:
        match = next((f for f in functions if f.name == name), None)
    if match is None:
        return None
    implementation = _implementations(functions).get(match.qualified_name, match)
    if implementation is None:
        raise AmbiguousFunctionError(f"{match.qualified_name}: {_MULTIPLE_IMPLEMENTATIONS}")
    return implementation


def function_support(
    functions: list[FunctionInfo], classes: dict[str, ClassInfo], *, receiver_supplied: bool = False,
) -> Iterator[tuple[FunctionInfo, str | None]]:
    """Yield each declaration and its static skip reason, in source order."""
    implementations = _implementations(functions)
    for info in functions:
        reason = describe_unsupported(info, classes, receiver_supplied=receiver_supplied)
        if reason is None and implementations[info.qualified_name] is None:
            reason = _MULTIPLE_IMPLEMENTATIONS
        yield info, reason


def function_source(source: str, info: FunctionInfo) -> str:
    """The function's own source text, decorators included."""
    lines = source.splitlines()
    start = info.line - 1
    for dec in range(start - 1, -1, -1):
        if lines[dec].lstrip().startswith("@"):
            start = dec
        elif lines[dec].strip():
            break
    return "\n".join(lines[start:info.end_line])


def body_insertion_point(
    source: str,
    info: FunctionInfo,
    filename: str = "<target>",
) -> tuple[int, str] | None:
    """Where a guard belongs, and how far to indent it.

    @returns (1-based line to insert *before*, indent string), or None when the
        function body cannot be located.

    The point is after any docstring, which is where a Python guard goes and
    what every style guide expects. Taken from the tree rather than guessed from
    text: a docstring line reading ``BUG: people == 0 raises`` contains ``==``
    and looks like code to any heuristic.
    """
    tree = parse(source, filename)

    target = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and node.lineno == info.line:
            target = node
            break
    if target is None or not target.body:
        return None

    first = target.body[0]
    indent = " " * first.col_offset

    # Skip a leading docstring so the guard lands after it.
    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) \
            and isinstance(first.value.value, str):
        end = getattr(first, "end_lineno", first.lineno) or first.lineno
        if len(target.body) == 1:
            return end + 1, indent
        return target.body[1].lineno, " " * target.body[1].col_offset

    return first.lineno, indent


def non_code_lines(source: str, filename: str = "<target>") -> set[int]:
    """1-based lines holding no executable code: comments and docstrings.

    Needed by patch generation, which must not "fix" prose. Deriving this from
    the tree is exact, where guessing from text is not: a docstring line such as
    ``BUG: budget == 0 raises ZeroDivisionError`` contains ``==`` and reads like
    code to any heuristic.
    """
    lines: set[int] = set()

    for index, text in enumerate(source.splitlines(), start=1):
        stripped = text.strip()
        if not stripped or stripped.startswith("#"):
            lines.add(index)

    tree = parse(source, filename)
    for node in ast.walk(tree):
        if not isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            continue
        body = getattr(node, "body", [])
        if not body:
            continue
        first = body[0]
        # A bare string expression in leading position is a docstring. A string
        # used as a value (``return "hello"``) leaves its line executable.
        if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) \
                and isinstance(first.value.value, str):
            end = getattr(first, "end_lineno", first.lineno) or first.lineno
            lines.update(range(first.lineno, end + 1))

    return lines


_EXCEPTION_BASE = re.compile(r"(Error|Exception|Warning)$")

# Only STRUCTURED declarations count: an @raises or :raises: tag, or a Google
# or NumPy style "Raises" section. Matching free prose is actively harmful -
# an earlier version accepted a bare "raises X" anywhere in the docstring, and
# promptly suppressed a real defect whose docstring read
# "BUG: denominator == 0 raises ZeroDivisionError". Documenting a bug is not
# declaring a contract.
_RAISES_TAG = re.compile(r"(?:@raises?|:raises?:?)\s+([A-Za-z_]\w*)")
_RAISES_SECTION = re.compile(
    r"^[ \t]*Raises[ \t]*:?[ \t]*\n((?:[ \t]+\S.*\n?)*)", re.MULTILINE)
_SECTION_ENTRY = re.compile(r"^[ \t]+([A-Za-z_]\w*)\s*(?::|$)", re.MULTILINE)


def _declared_exceptions(docstring: str) -> set[str]:
    """Exception names the author declared, from structured markup only."""
    names = {m.group(1) for m in _RAISES_TAG.finditer(docstring)}
    for section in _RAISES_SECTION.finditer(docstring):
        names.update(m.group(1) for m in _SECTION_ENTRY.finditer(section.group(1)))
    return {n for n in names if _EXCEPTION_BASE.search(n)}


def _module_exceptions(tree: ast.Module) -> set[str]:
    """Exception types this module owns: defined here, or imported from a sibling.

    One of a package's own exception types coming out of one of its functions
    is that package's contract, not an accident, even when the `raise` sits in
    a callee.

    Imports count, and only relative ones. A package almost always keeps its
    exceptions in a dedicated module, so looking only at locally-defined
    classes missed the common case: `click.types` raises `BadParameter` via
    `self.fail()`, and the class lives in `click.exceptions`. Restricting this
    to relative imports is what keeps it honest, since a name reached by
    `from .exceptions import X` is by construction part of the same package.
    """
    found: set[str] = set()

    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        bases = [b.id if isinstance(b, ast.Name) else
                 b.attr if isinstance(b, ast.Attribute) else ""
                 for b in node.bases]
        if any(_EXCEPTION_BASE.search(b) for b in bases) \
                or _EXCEPTION_BASE.search(node.name):
            found.add(node.name)

    for node in ast.walk(tree):
        # `level > 0` means a relative import: from . or from .. onwards.
        if isinstance(node, ast.ImportFrom) and node.level > 0:
            for alias in node.names:
                name = alias.asname or alias.name
                # Class-like names only, which excludes imported functions and
                # submodules. A match still has to be the runtime class name of
                # a raised exception, so this stays narrow.
                if name[:1].isupper():
                    found.add(name)

    return found


def deliberate_raises(source: str, info: FunctionInfo,
                      filename: str = "<target>") -> frozenset[str]:
    """Exception names this function raises on purpose.

    A function that rejects bad input is honouring a contract, not failing, and
    on real code those findings outnumbered everything else: `parse('oops')`
    raising SourceSyntaxError is the documented behaviour.

    Three sources of evidence, all read from the code rather than guessed:

    - an explicit `raise X` in the function body;
    - X declared in an `@raises`/`:raises:` tag or a `Raises:` section, which
      is the author saying so. Structured markup only, never prose: reading a
      bare "raises X" from any sentence suppressed a real defect documented as
      "BUG: denominator == 0 raises ZeroDivisionError";
    - X being an exception class **this module defines**, which covers
      propagating a module's own error from a helper. Six functions in buggy's
      own source re-raise SourceSyntaxError from `parse` without mentioning it
      in their own body. A builtin such as ZeroDivisionError can never qualify
      this way, which is what keeps the rule safe.
    """
    tree = parse(source, filename)
    target = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and node.lineno == info.line:
            target = node
            break
    if target is None:
        return frozenset()

    names: set[str] = set()

    for node in ast.walk(target):
        if not isinstance(node, ast.Raise) or node.exc is None:
            continue
        exc = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
        if isinstance(exc, ast.Name):
            names.add(exc.id)
        elif isinstance(exc, ast.Attribute):
            names.add(exc.attr)

    names.update(_declared_exceptions(ast.get_docstring(target) or ""))
    names.update(_module_exceptions(tree))
    return frozenset(names)


def describe_unsupported(
    info: FunctionInfo,
    classes: dict[str, ClassInfo] | None = None,
    receiver_supplied: bool = False,
) -> str | None:
    """Why this function cannot be investigated, or None if it can.

    Said plainly and up front. The alternative is investigating something that
    cannot be called, finding nothing, and reporting "clean" - which reads as
    evidence of safety and is the most damaging thing this tool can do.

    @param classes: the file's classes, needed to judge whether an instance
        method's receiver can be constructed. Omitting it makes every instance
        method unsupported, which is the safe default for callers that only
        want a quick verdict.
    @param receiver_supplied: the caller passed an explicit receiver expression,
        which overrides every objection about constructing one.
    """
    if info.is_nested:
        return (
            "defined inside another function, so it is not reachable by name "
            "after the module loads"
        )
    if info.is_stub:
        return (
            "a stub with no body: a typing.overload signature or a "
            "placeholder, not the real implementation"
        )
    if info.is_dunder:
        return (
            f"{info.name} is a special method; their calling conventions vary "
            "and are out of scope"
        )
    if info.kind.startswith("async"):
        return "async function: not supported yet (needs an event loop in the worker)"
    if info.is_property:
        return "property accessor: not callable with generated arguments"

    if info.needs_receiver and not receiver_supplied:
        if classes is None:
            return "instance method: a receiver is needed to call it"
        owner = classes.get(info.owner or "")
        if owner is None:
            return f"instance method whose class {info.owner!r} could not be found"
        if owner.init_is_variadic:
            return (
                f"instance method: {owner.name}.__init__ takes only *args/**kwargs, "
                "so a receiver cannot be constructed from its signature "
                "(pass --receiver to supply one)"
            )

    if not info.signature.callable_parameters and any(
        p.kind is ParamKind.VAR_POSITIONAL for p in info.signature.parameters
    ):
        return "only *args: arity cannot be determined from the signature"
    return None
