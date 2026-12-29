"""AST rewriter: validates and transforms Python AST for sandboxed execution."""

import __future__

import ast
import copy
import sys
from collections.abc import Iterator
from typing import TypeVar, cast

from .errors import StValidationError

_N = TypeVar("_N", bound=ast.AST)


# Names that cannot be assigned to, deleted, or declared global/nonlocal.
_BLOCKED_NAMES = frozenset({"exec", "eval", "compile", "__import__"})

# Names that cannot be read (Load context).  __builtins__ is blocked so
# sandboxed code cannot fish out the real __import__ via
# __builtins__["__import__"] -- that one lives in builtins for C extension
# support (see Sandbox._build_namespace) and must never reach user code.
_BLOCKED_LOAD_NAMES = frozenset({"__builtins__"})

# Reading __import__ is rewritten to the policy-gated __st_dynimport__
# rather than blocked.  The `import` statement resolves __import__ from the
# frame's *builtins*, so the real one stays reachable for C extensions
# importing their transitive deps, while a source-level __import__ is an
# ordinary name load that this rewrite redirects to the gate.  Storing to
# or deleting the name stays blocked (_BLOCKED_NAMES), so the redirect
# cannot be shadowed out of the way.
_DYNAMIC_IMPORT_GATE = "__st_dynimport__"


def take_future(tree: ast.Module) -> int:
    """Remove ``tree``'s leading ``from __future__ import ...`` statements
    (after its docstring, where Python allows them), and return the
    compiler flags they ask for.

    They are directives to the compiler, not imports: left in, the
    rewriter would turn them into runtime imports the compiler never
    sees (so ``annotations`` would silently not apply), and an async
    execution wraps the body in a function, where they are not allowed.
    The caller passes the flags to ``compile`` instead. A feature Python
    doesn't have is a ``SyntaxError``, as it is to Python.
    """
    body = tree.body
    start = 1 if body and _is_docstring(body[0]) else 0
    end = start
    flags = 0
    while end < len(body) and _is_future(body[end]):
        node = cast(ast.ImportFrom, body[end])
        for alias in node.names:
            feature = getattr(__future__, alias.name, None)
            if alias.name not in __future__.all_feature_names or feature is None:
                error = SyntaxError(f"future feature {alias.name} is not defined")
                error.lineno, error.offset = node.lineno, node.col_offset + 1
                raise error
            flags |= feature.compiler_flag
        end += 1
    del body[start:end]
    return flags


def _is_docstring(node: ast.stmt) -> bool:
    return (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    )


def _is_future(node: ast.stmt) -> bool:
    return (
        isinstance(node, ast.ImportFrom)
        and node.module == "__future__"
        and not node.level
    )


def _tuple(*parts: "ast.expr | str") -> ast.Tuple:
    elts = [ast.Constant(value=p) if isinstance(p, str) else p for p in parts]
    return ast.Tuple(elts=elts, ctx=ast.Load())


def _reads_attributes(pattern: ast.pattern) -> bool:
    """Whether matching ``pattern`` reads an attribute: of the subject, for a
    class pattern with anything in it, or to find a dotted class or value."""
    return any(
        isinstance(node, ast.Attribute)
        or (isinstance(node, ast.MatchClass) and (node.patterns or node.kwd_attrs))
        for node in ast.walk(pattern)
    )


def _check_patterns(node: ast.Match) -> None:
    """Compile the patterns as written, for the errors only the compiler finds
    (a name bound twice, a case that can't be reached). Once rewritten, they
    are no longer patterns to it."""
    cases = [
        ast.match_case(
            pattern=copy.deepcopy(case.pattern),
            guard=None if case.guard is None else ast.Constant(value=True),
            body=[ast.Pass()],
        )
        for case in node.cases
    ]
    match = ast.Match(subject=ast.Constant(value=None), cases=cases)
    module = ast.Module(body=[ast.copy_location(match, node)], type_ignores=[])
    compile(ast.fix_missing_locations(module), "<sandtrap>", "exec")


class Rewriter(ast.NodeTransformer):
    """Fail-closed AST rewriter.

    Validates and transforms a Python AST to inject security gates.
    Any AST node without an explicit visit_X handler is rejected
    in generic_visit.
    """

    def __init__(self, *, echo: str = "none") -> None:
        super().__init__()
        self._tmp_counter = 0
        self._echo = echo
        self.future_flags = 0
        """The compiler flags the source's ``__future__`` imports ask for,
        set by whoever took them off the tree (:func:`take_future`)."""

    @property
    def _postponed(self) -> bool:
        """Whether annotations are postponed (``from __future__ import
        annotations``): the compiler then stores each annotation's source
        as a string and never evaluates it."""
        return bool(self.future_flags & __future__.annotations.compiler_flag)

    def _hold_annotations(
        self, node: ast.AnnAssign | ast.FunctionDef | ast.AsyncFunctionDef
    ) -> list[tuple[ast.AST, str, ast.expr]]:
        """Take ``node``'s annotations off it, to put back after it is
        rewritten (:meth:`_put_back`), when they are postponed.

        A postponed annotation is stored as its source, so it must stay as
        written: rewritten, ``typing.ClassVar[int]`` would be stored as a
        gate call that ``dataclasses`` and anything reading annotations
        don't recognise. Each is still checked as any code is, on a copy
        thrown away after, so a name the sandbox refuses is refused there
        too."""
        if not self._postponed:
            return []
        if isinstance(node, ast.AnnAssign):
            owners: list[tuple[ast.AST, str]] = [(node, "annotation")]
        else:
            a = node.args
            params = [*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg]
            owners = [(p, "annotation") for p in params if p is not None]
            owners.append((node, "returns"))
        held = []
        for owner, attr in owners:
            annotation = getattr(owner, attr)
            if annotation is None:
                continue
            self.visit(copy.deepcopy(annotation))
            setattr(owner, attr, None)
            held.append((owner, attr, annotation))
        return held

    @staticmethod
    def _put_back(held: list[tuple[ast.AST, str, ast.expr]]) -> None:
        for owner, attr, annotation in held:
            setattr(owner, attr, annotation)

    def _new_tmp(self) -> str:
        name = f"__st_tmp_{self._tmp_counter}"
        self._tmp_counter += 1
        return name

    def _recurse(self, node: ast.AST) -> ast.AST:
        """Delegate to the default NodeTransformer recursion."""
        return super().generic_visit(node)

    def generic_visit(self, node: ast.AST) -> ast.AST:
        """Reject any AST node type not explicitly handled."""
        raise StValidationError(
            f"Unsupported syntax: {type(node).__name__}",
            lineno=getattr(node, "lineno", None),
            col=getattr(node, "col_offset", None),
        )

    # ------------------------------------------------------------------
    # Validation helpers
    # ------------------------------------------------------------------

    def _check_reserved(self, name: str | None, node: ast.AST) -> None:
        """Refuse a name of sandtrap's own, wherever a statement binds one
        without a ``Name`` node: a parameter, ``except ... as``, an import, a
        definition, a pattern. The gates are looked up by these names."""
        if name is not None and name.startswith("__st_"):
            raise StValidationError(
                f"Cannot assign to reserved name '{name}'",
                lineno=getattr(node, "lineno", None),
                col=getattr(node, "col_offset", None),
            )

    def _check_name_store(self, name: str, node: ast.AST) -> None:
        """Block assignment/deletion of reserved names."""
        self._check_reserved(name, node)
        if name in _BLOCKED_NAMES:
            raise StValidationError(
                f"Cannot assign to '{name}'",
                lineno=getattr(node, "lineno", None),
                col=getattr(node, "col_offset", None),
            )

    def _check_name_del(self, name: str, node: ast.AST) -> None:
        """Block deletion of reserved names."""
        if name.startswith("__st_"):
            raise StValidationError(
                f"Cannot delete reserved name '{name}'",
                lineno=getattr(node, "lineno", None),
                col=getattr(node, "col_offset", None),
            )
        if name in _BLOCKED_NAMES:
            raise StValidationError(
                f"Cannot delete '{name}'",
                lineno=getattr(node, "lineno", None),
                col=getattr(node, "col_offset", None),
            )

    def _check_assign_targets(self, target: ast.AST) -> None:
        """Recursively check assignment targets for blocked names."""
        if isinstance(target, ast.Name) and isinstance(
            target.ctx, (ast.Store, ast.Del)
        ):
            self._check_name_store(target.id, target)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for elt in target.elts:
                self._check_assign_targets(elt)

    # ------------------------------------------------------------------
    # Attribute gate helpers
    # ------------------------------------------------------------------

    def _has_attr_in_target(self, target: ast.AST) -> bool:
        """Check if a target tree contains any Attribute nodes."""
        if isinstance(target, ast.Attribute):
            return True
        if isinstance(target, (ast.Tuple, ast.List)):
            return any(self._has_attr_in_target(e) for e in target.elts)
        if isinstance(target, ast.Starred):
            return self._has_attr_in_target(target.value)
        return False

    def _make_getattr(self, obj: ast.expr, attr: str, loc: ast.AST) -> ast.Call:
        """Build __st_getattr__(obj, attr) call node."""
        call = ast.Call(
            func=ast.Name(id="__st_getattr__", ctx=ast.Load()),
            args=[obj, ast.Constant(value=attr)],
            keywords=[],
        )
        return ast.copy_location(call, loc)

    def _make_setattr(
        self, obj: ast.expr, attr: str, value: ast.expr, loc: ast.AST
    ) -> ast.Expr:
        """Build Expr(__st_setattr__(obj, attr, value)) statement node."""
        call = ast.Call(
            func=ast.Name(id="__st_setattr__", ctx=ast.Load()),
            args=[obj, ast.Constant(value=attr), value],
            keywords=[],
        )
        return ast.copy_location(ast.Expr(value=call), loc)

    def _make_delattr(self, obj: ast.expr, attr: str, loc: ast.AST) -> ast.Expr:
        """Build Expr(__st_delattr__(obj, attr)) statement node."""
        call = ast.Call(
            func=ast.Name(id="__st_delattr__", ctx=ast.Load()),
            args=[obj, ast.Constant(value=attr)],
            keywords=[],
        )
        return ast.copy_location(ast.Expr(value=call), loc)

    def _emit_target_assign(
        self,
        target: ast.AST,
        value: ast.expr,
        stmts: list[ast.stmt],
        loc: ast.AST,
    ) -> None:
        """Recursively emit assignment statements for a target, gating Attributes."""
        if isinstance(target, ast.Attribute):
            obj = self.visit(target.value)
            stmts.append(self._make_setattr(obj, target.attr, value, loc))
        elif isinstance(target, (ast.Tuple, ast.List)):
            # Python unpacks into temporaries, then each is assigned in turn.
            leaves: list[tuple[ast.expr, str]] = []

            def unpacked(part: ast.expr) -> ast.expr:
                if isinstance(part, (ast.Tuple, ast.List)):
                    elts = [unpacked(e) for e in part.elts]
                    return ast.Tuple(elts=elts, ctx=ast.Store())
                if isinstance(part, ast.Starred):
                    return ast.Starred(value=unpacked(part.value), ctx=ast.Store())
                leaves.append((part, self._new_tmp()))
                return ast.Name(id=leaves[-1][1], ctx=ast.Store())

            names = unpacked(target)
            stmts.append(
                ast.copy_location(ast.Assign(targets=[names], value=value), loc)
            )
            for leaf, tmp in leaves:
                tmp_ref = ast.Name(id=tmp, ctx=ast.Load())
                self._emit_target_assign(leaf, tmp_ref, stmts, loc)
        else:
            # Name, Subscript, etc. — normal assignment
            visited = cast(ast.expr, self.visit(target))
            stmts.append(
                ast.copy_location(ast.Assign(targets=[visited], value=value), loc)
            )

    # ------------------------------------------------------------------
    # Statements
    # ------------------------------------------------------------------

    visit_Expr = _recurse

    def visit_Module(self, node: ast.Module) -> ast.AST:
        # Recurse first so inner expressions are already gated
        # (obj.attr → __st_getattr__(...)) before display wrapping.
        node = cast(ast.Module, self._recurse(node))
        if self._echo != "none":
            self._inject_display(node)
        return node

    def _inject_display(self, node: ast.Module) -> None:
        """Wrap top-level expression statements in ``__st_display__(...)``.

        REPL/notebook echo semantics: only direct children of the module
        body are wrapped — a bare expression inside a function, loop, or
        ``if`` block never echoes. ``echo="last"`` matches Jupyter's
        ``last_expr``: it wraps only the module's *final* statement, and
        only when that statement is an expression. A leading string is
        treated as a module docstring (not echoed) only when other
        statements follow it — a program that is *just* a string literal
        is a value query and echoes, as in a notebook cell.
        """

        def is_docstring(i: int, stmt: ast.stmt) -> bool:
            return (
                i == 0
                and len(node.body) > 1
                and isinstance(stmt, ast.Expr)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            )

        idxs = [
            i
            for i, s in enumerate(node.body)
            if isinstance(s, ast.Expr) and not is_docstring(i, s)
        ]
        if self._echo == "last":
            # Only when the final statement is an expression.
            idxs = [i for i in idxs if i == len(node.body) - 1]
        for i in idxs:
            stmt = cast(ast.Expr, node.body[i])
            stmt.value = ast.copy_location(
                ast.Call(
                    func=ast.Name(id="__st_display__", ctx=ast.Load()),
                    args=[stmt.value],
                    keywords=[],
                ),
                stmt,
            )

    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.AST | list[ast.stmt]:
        if isinstance(node.target, ast.Attribute) and node.value is not None:
            # obj.attr: annotation = value → __st_setattr__(obj, 'attr', value)
            obj = self.visit(node.target.value)
            value = self.visit(node.value)
            return self._make_setattr(obj, node.target.attr, value, node)
        held = self._hold_annotations(node)
        if isinstance(node.target, ast.Attribute):
            # obj.attr: annotation, with no value, evaluates obj and sets nothing
            node.target.value = self.visit(node.target.value)
            if node.annotation is not None:
                node.annotation = self.visit(node.annotation)
            rewritten: ast.AST = node
        else:
            rewritten = self._recurse(node)
        self._put_back(held)
        return rewritten

    visit_Return = _recurse
    visit_Raise = _recurse
    visit_Assert = _recurse
    visit_Pass = _recurse
    visit_Break = _recurse
    visit_Continue = _recurse

    def visit_Assign(self, node: ast.Assign) -> ast.AST | list[ast.stmt]:
        for target in node.targets:
            self._check_assign_targets(target)

        if not any(self._has_attr_in_target(t) for t in node.targets):
            return self._recurse(node)

        # At least one target involves attribute assignment — decompose.
        value = self.visit(node.value)
        stmts: list[ast.stmt] = []

        # Store value in temp if multiple targets or tuple unpacking
        needs_tmp = len(node.targets) > 1 or isinstance(
            node.targets[0], (ast.Tuple, ast.List)
        )
        if needs_tmp:
            tmp = self._new_tmp()
            stmts.append(
                ast.copy_location(
                    ast.Assign(
                        targets=[ast.Name(id=tmp, ctx=ast.Store())], value=value
                    ),
                    node,
                )
            )
            value_ref: ast.expr = ast.Name(id=tmp, ctx=ast.Load())
        else:
            value_ref = value

        for target in node.targets:
            self._emit_target_assign(target, value_ref, stmts, node)

        return stmts

    def visit_AugAssign(self, node: ast.AugAssign) -> ast.AST | list[ast.stmt]:
        if not isinstance(node.target, ast.Attribute):
            return self._recurse(node)

        # obj.attr OP= value →
        #   __st_tmp = obj
        #   __st_setattr__(__st_tmp, 'attr', __st_getattr__(__st_tmp, 'attr') OP value)
        obj = self.visit(node.target.value)
        value = self.visit(node.value)
        attr_name = node.target.attr

        stmts: list[ast.stmt] = []

        # Evaluate obj once into temp
        tmp = self._new_tmp()
        stmts.append(
            ast.copy_location(
                ast.Assign(targets=[ast.Name(id=tmp, ctx=ast.Store())], value=obj),
                node,
            )
        )
        tmp_ref = ast.Name(id=tmp, ctx=ast.Load())

        # __st_getattr__(tmp, 'attr') OP value
        get_call = self._make_getattr(tmp_ref, attr_name, node)
        binop = ast.copy_location(
            ast.BinOp(left=get_call, op=node.op, right=value), node
        )

        # __st_setattr__(tmp, 'attr', result)
        stmts.append(self._make_setattr(tmp_ref, attr_name, binop, node))

        return stmts

    def visit_Delete(self, node: ast.Delete) -> ast.AST | list[ast.stmt]:
        if not any(self._has_attr_in_target(t) for t in node.targets):
            return self._recurse(node)

        def each(targets: list[ast.expr]) -> Iterator[ast.expr]:
            for target in targets:
                if isinstance(target, (ast.Tuple, ast.List)):
                    yield from each(target.elts)  # del (a, b) is del a, b
                else:
                    yield target

        stmts: list[ast.stmt] = []
        for target in each(node.targets):
            if isinstance(target, ast.Attribute):
                obj = self.visit(target.value)
                stmts.append(self._make_delattr(obj, target.attr, node))
            else:
                target = self.visit(target)
                stmts.append(ast.copy_location(ast.Delete(targets=[target]), node))

        return stmts

    def visit_Import(self, node: ast.Import) -> ast.AST | list[ast.stmt]:
        # import math → math = __st_import__('math')
        # import math as m → m = __st_import__('math', alias='m')
        # import a.b → a = __st_import__('a.b')
        # import a.b as x → x = __st_import__('a.b', alias='x')
        stmts: list[ast.stmt] = []
        for alias in node.names:
            keywords = []
            if alias.asname is not None:
                bind_name = alias.asname
                keywords.append(
                    ast.keyword(arg="alias", value=ast.Constant(value=alias.asname))
                )
            else:
                # import a.b binds 'a' (the top-level)
                bind_name = alias.name.split(".")[0]
            self._check_reserved(bind_name, node)

            call = ast.Call(
                func=ast.Name(id="__st_import__", ctx=ast.Load()),
                args=[ast.Constant(value=alias.name)],
                keywords=keywords,
            )
            assign = ast.Assign(
                targets=[ast.Name(id=bind_name, ctx=ast.Store())],
                value=call,
            )
            stmts.append(ast.copy_location(assign, node))

        if len(stmts) == 1:
            return stmts[0]
        return stmts

    def visit_ImportFrom(self, node: ast.ImportFrom) -> ast.AST | list[ast.stmt]:
        if _is_future(node):
            # the leading ones were taken off already (take_future)
            raise StValidationError(
                "from __future__ imports must occur at the beginning of the file",
                lineno=node.lineno,
                col=node.col_offset,
            )
        if node.names and any(alias.name == "*" for alias in node.names):
            raise StValidationError(
                "Wildcard imports are not allowed",
                lineno=node.lineno,
                col=node.col_offset,
            )

        # from math import sqrt → sqrt = __st_importfrom__('math', 'sqrt')
        # from math import sqrt as s → s = __st_importfrom__('math', 'sqrt')
        # from .foo import bar → bar = __st_importfrom__('foo', 'bar', _level=1)
        module_name = node.module or ""
        level = node.level or 0
        stmts: list[ast.stmt] = []
        for alias in node.names:
            bind_name = alias.asname if alias.asname else alias.name
            self._check_reserved(bind_name, node)
            keywords = []
            if level > 0:
                keywords.append(
                    ast.keyword(arg="_level", value=ast.Constant(value=level))
                )
            call = ast.Call(
                func=ast.Name(id="__st_importfrom__", ctx=ast.Load()),
                args=[
                    ast.Constant(value=module_name),
                    ast.Constant(value=alias.name),
                ],
                keywords=keywords,
            )
            assign = ast.Assign(
                targets=[ast.Name(id=bind_name, ctx=ast.Store())],
                value=call,
            )
            stmts.append(ast.copy_location(assign, node))

        if len(stmts) == 1:
            return stmts[0]
        return stmts

    def visit_Global(self, node: ast.Global) -> ast.AST:
        for name in node.names:
            if name.startswith("__st_") or name in _BLOCKED_NAMES:
                raise StValidationError(
                    f"Cannot declare '{name}' as global",
                    lineno=node.lineno,
                    col=node.col_offset,
                )
        return self._recurse(node)

    def visit_Nonlocal(self, node: ast.Nonlocal) -> ast.AST:
        for name in node.names:
            if name.startswith("__st_") or name in _BLOCKED_NAMES:
                raise StValidationError(
                    f"Cannot declare '{name}' as nonlocal",
                    lineno=node.lineno,
                    col=node.col_offset,
                )
        return self._recurse(node)

    # ------------------------------------------------------------------
    # Definitions
    # ------------------------------------------------------------------

    def _prepend_checkpoint(self, node: _N) -> _N:
        """Recurse into node, then insert __st_checkpoint__() into its body.

        Preserves docstrings by inserting after any leading string literal.
        """
        node = cast(_N, self._recurse(node))
        checkpoint = ast.copy_location(
            ast.Expr(
                value=ast.Call(
                    func=ast.Name(id="__st_checkpoint__", ctx=ast.Load()),
                    args=[],
                    keywords=[],
                )
            ),
            node,
        )
        # Insert after docstring if present — all callers pass nodes with .body
        body: list[ast.stmt] = node.body  # type: ignore[attr-defined]
        insert_idx = 0
        first = body[0] if body else None
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            insert_idx = 1
        body.insert(insert_idx, checkpoint)
        return node

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST | list[ast.stmt]:
        self._check_reserved(node.name, node)
        held = self._hold_annotations(node)
        node = self._prepend_checkpoint(node)
        self._put_back(held)
        return self._wrap_context_capture(node)

    def visit_AsyncFunctionDef(
        self, node: ast.AsyncFunctionDef
    ) -> ast.AST | list[ast.stmt]:
        self._check_reserved(node.name, node)
        held = self._hold_annotations(node)
        node = self._prepend_checkpoint(node)
        self._put_back(held)
        return self._wrap_context_capture(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.AST | list[ast.stmt]:
        self._check_reserved(node.name, node)
        # Reject __del__ — prevent pointers to the real runtime and
        # ensure deterministic resource cleanup in sandboxed code.
        for item in node.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if item.name == "__del__":
                    raise StValidationError(
                        "__del__ methods are not allowed in sandboxed classes",
                        lineno=item.lineno,
                        col=item.col_offset,
                    )
        return cast(ast.ClassDef, self._recurse(node))

    def _wrap_context_capture(
        self, node: ast.FunctionDef | ast.AsyncFunctionDef
    ) -> list[ast.stmt]:
        """Wrap a function def with __st_capture_context__.

        Captures sandbox ContextVars (filesystem, network) at definition time
        so that callbacks fired outside sb.exec() retain isolation.

        For decorated functions, context capture is inserted *between* the bare
        function def and the decorators so that decorator APIs (like .refresh()
        on @ui.refreshable) are preserved on the outermost object.
        """
        capture_call = ast.Call(
            func=ast.Name(id="__st_capture_context__", ctx=ast.Load()),
            args=[ast.Name(id=node.name, ctx=ast.Load())],
            keywords=[],
        )
        capture_assign = ast.Assign(
            targets=[ast.Name(id=node.name, ctx=ast.Store())],
            value=capture_call,
        )
        ast.copy_location(capture_assign, node)

        if not node.decorator_list:
            return [node, capture_assign]

        # Strip decorators from the node and re-apply them as explicit
        # calls after context capture so decorator APIs are preserved.
        decorators = node.decorator_list[:]
        node.decorator_list = []

        result: list[ast.stmt] = [node, capture_assign]
        for deco in reversed(decorators):
            deco_call = ast.Call(
                func=deco,
                args=[ast.Name(id=node.name, ctx=ast.Load())],
                keywords=[],
            )
            deco_assign = ast.Assign(
                targets=[ast.Name(id=node.name, ctx=ast.Store())],
                value=deco_call,
            )
            ast.copy_location(deco_assign, node)
            result.append(deco_assign)
        return result

    def visit_Lambda(self, node: ast.Lambda) -> ast.AST:
        node = self._recurse(node)
        return ast.Call(
            func=ast.Name(id="__st_capture_context__", ctx=ast.Load()),
            args=[node],
            keywords=[],
        )

    # ------------------------------------------------------------------
    # Control flow
    # ------------------------------------------------------------------

    visit_If = _recurse
    visit_IfExp = _recurse

    def visit_For(self, node: ast.For) -> ast.AST:
        if self._has_attr_in_target(node.target):
            raise StValidationError(
                "Attribute targets in for loops are not supported",
                lineno=node.lineno,
                col=node.col_offset,
            )
        return self._prepend_checkpoint(node)

    def visit_While(self, node: ast.While) -> ast.AST:
        return self._prepend_checkpoint(node)

    def visit_AsyncFor(self, node: ast.AsyncFor) -> ast.AST:
        if self._has_attr_in_target(node.target):
            raise StValidationError(
                "Attribute targets in for loops are not supported",
                lineno=node.lineno,
                col=node.col_offset,
            )
        return self._prepend_checkpoint(node)

    def visit_With(self, node: ast.With) -> ast.AST:
        for item in node.items:
            if item.optional_vars is not None and self._has_attr_in_target(
                item.optional_vars
            ):
                raise StValidationError(
                    "Attribute targets in with statements are not supported",
                    lineno=node.lineno,
                    col=node.col_offset,
                )
        return self._recurse(node)

    def visit_AsyncWith(self, node: ast.AsyncWith) -> ast.AST:
        for item in node.items:
            if item.optional_vars is not None and self._has_attr_in_target(
                item.optional_vars
            ):
                raise StValidationError(
                    "Attribute targets in with statements are not supported",
                    lineno=node.lineno,
                    col=node.col_offset,
                )
        return self._recurse(node)

    visit_Try = _recurse

    # Python 3.11+: TryStar (try/except*)
    if sys.version_info >= (3, 11):
        visit_TryStar = _recurse

    # Python 3.10+: match/case

    # ------------------------------------------------------------------
    # Expressions
    # ------------------------------------------------------------------

    visit_BinOp = _recurse
    visit_UnaryOp = _recurse
    visit_BoolOp = _recurse
    visit_Compare = _recurse
    visit_Call = _recurse
    visit_Subscript = _recurse
    visit_Slice = _recurse
    visit_Starred = _recurse
    visit_NamedExpr = _recurse

    def visit_Attribute(self, node: ast.Attribute) -> ast.AST:
        # Visit the object sub-expression first
        node.value = self.visit(node.value)

        if isinstance(node.ctx, ast.Load):
            # obj.attr → __st_getattr__(obj, 'attr')
            return self._make_getattr(node.value, node.attr, node)

        # Assign, AugAssign, AnnAssign and Delete take their attribute targets
        # apart and never get here: anywhere else it would go ungated.
        raise StValidationError(
            "An attribute can't be a target here",
            lineno=node.lineno,
            col=node.col_offset,
        )

    def visit_Name(self, node: ast.Name) -> ast.AST:
        if isinstance(node.ctx, ast.Load) and node.id == "__import__":
            # Redirect to the policy-gated dynamic import.  Rewriting the
            # name (rather than the enclosing Call) keeps aliasing honest:
            # `f = __import__` binds the gate itself, so `f('os')` is gated
            # exactly like `__import__('os')`.
            return ast.copy_location(
                ast.Name(id=_DYNAMIC_IMPORT_GATE, ctx=ast.Load()), node
            )
        if isinstance(node.ctx, ast.Load) and node.id.startswith("__st_"):
            raise StValidationError(
                f"Cannot reference reserved name '{node.id}'",
                lineno=getattr(node, "lineno", None),
                col=getattr(node, "col_offset", None),
            )
        if isinstance(node.ctx, ast.Load) and node.id in _BLOCKED_LOAD_NAMES:
            raise StValidationError(
                f"Cannot access '{node.id}'",
                lineno=getattr(node, "lineno", None),
                col=getattr(node, "col_offset", None),
            )
        if isinstance(node.ctx, ast.Store):
            self._check_name_store(node.id, node)
        elif isinstance(node.ctx, ast.Del):
            self._check_name_del(node.id, node)
        return self._recurse(node)

    visit_Constant = _recurse

    # ------------------------------------------------------------------
    # Collections
    # ------------------------------------------------------------------

    visit_List = _recurse
    visit_Tuple = _recurse
    visit_Set = _recurse
    visit_Dict = _recurse
    visit_JoinedStr = _recurse
    visit_FormattedValue = _recurse

    # ------------------------------------------------------------------
    # Comprehensions
    # ------------------------------------------------------------------

    visit_ListComp = _recurse
    visit_SetComp = _recurse
    visit_DictComp = _recurse
    visit_GeneratorExp = _recurse

    # ------------------------------------------------------------------
    # Async / generators
    # ------------------------------------------------------------------

    visit_Await = _recurse
    visit_Yield = _recurse
    visit_YieldFrom = _recurse

    # ------------------------------------------------------------------
    # Pattern matching (3.10+)
    # ------------------------------------------------------------------

    def visit_Match(self, node: ast.Match) -> ast.AST:
        gated = [_reads_attributes(case.pattern) for case in node.cases]
        if any(gated):
            _check_patterns(node)
        node.subject = self.visit(node.subject)
        for case, gate in zip(node.cases, gated):
            if gate:
                self._gate_case(case)
            else:
                case.pattern = self.visit(case.pattern)
                if case.guard is not None:
                    case.guard = self.visit(case.guard)
            case.body = self._visit_block(case.body)
        return node

    def _visit_block(self, body: list[ast.stmt]) -> list[ast.stmt]:
        block = cast(ast.Module, self._recurse(ast.Module(body=body, type_ignores=[])))
        return block.body

    def _gate_case(self, case: ast.match_case) -> None:
        """Turn ``case Point(x=a) if a:`` into a guard that has
        ``__st_match__`` read the attributes (see :mod:`sandtrap.matching`)::

            case __st_subject__ if (
                (__st_bound__ := __st_match__(__st_subject__, <pattern>, 1))
                is not None
                and [a := __st_bound__[0]]
                and a
            ):

        As in Python, the names are bound once the whole pattern has matched,
        before the guard. Every class and value in the pattern is evaluated
        first, where Python evaluates each when it gets to it."""
        loc = case.pattern
        names: dict[str, int] = {}
        pattern = self._pattern(case.pattern, names)

        def load(name: str) -> ast.Name:
            return ast.Name(id=name, ctx=ast.Load())

        call = ast.Call(
            func=load("__st_match__"),
            args=[load("__st_subject__"), pattern, ast.Constant(value=len(names))],
            keywords=[],
        )
        found = ast.NamedExpr(
            target=ast.Name(id="__st_bound__", ctx=ast.Store()), value=call
        )
        tests: list[ast.expr] = [
            ast.Compare(
                left=found, ops=[ast.IsNot()], comparators=[ast.Constant(value=None)]
            )
        ]
        if names:
            binds: list[ast.expr] = [
                ast.NamedExpr(
                    target=ast.Name(id=name, ctx=ast.Store()),
                    value=ast.Subscript(
                        value=load("__st_bound__"),
                        slice=ast.Constant(value=at),
                        ctx=ast.Load(),
                    ),
                )
                for name, at in names.items()
            ]
            # a list with something in it, so always true
            tests.append(ast.List(elts=binds, ctx=ast.Load()))
        if case.guard is not None:
            tests.append(self.visit(case.guard))
        gate = tests[0] if len(tests) == 1 else ast.BoolOp(op=ast.And(), values=tests)
        for part in ast.walk(gate):
            if "lineno" in part._attributes and not hasattr(part, "lineno"):
                ast.copy_location(part, loc)
        case.guard = gate
        case.pattern = ast.copy_location(ast.MatchAs(name="__st_subject__"), loc)

    def _pattern(self, node: ast.pattern, names: dict[str, int]) -> ast.expr:
        """``node`` as the tuple :mod:`sandtrap.matching` reads, adding each
        name it binds to ``names``."""

        def bind(name: str) -> ast.expr:
            self._check_reserved(name, node)
            return ast.Constant(value=names.setdefault(name, len(names)))

        def all_of(patterns: list[ast.pattern]) -> ast.expr:
            return _tuple(*(self._pattern(p, names) for p in patterns))

        nothing = ast.Constant(value=None)
        if isinstance(node, ast.MatchValue):
            return _tuple("value", self.visit(node.value))
        if isinstance(node, ast.MatchSingleton):
            return _tuple("is", ast.Constant(value=node.value))
        if isinstance(node, ast.MatchOr):
            return _tuple("or", all_of(node.patterns))
        if isinstance(node, ast.MatchSequence):
            return _tuple("sequence", all_of(node.patterns))
        if isinstance(node, ast.MatchStar):
            return _tuple("star", bind(node.name) if node.name else nothing)
        if isinstance(node, ast.MatchAs):
            if node.name is None:
                return _tuple("any")
            if node.pattern is None:
                return _tuple("bind", bind(node.name))
            inner = self._pattern(node.pattern, names)
            return _tuple("as", inner, bind(node.name))
        if isinstance(node, ast.MatchMapping):
            keys = _tuple(*(self.visit(key) for key in node.keys))
            values = all_of(node.patterns)
            return _tuple(
                "mapping", keys, values, bind(node.rest) if node.rest else nothing
            )
        if isinstance(node, ast.MatchClass):
            return _tuple(
                "class",
                self.visit(node.cls),
                all_of(node.patterns),
                _tuple(*node.kwd_attrs),
                all_of(node.kwd_patterns),
            )
        return cast(ast.expr, self.generic_visit(node))

    visit_MatchValue = _recurse
    visit_MatchSingleton = _recurse
    visit_MatchSequence = _recurse
    visit_MatchClass = _recurse  # one that reads no attribute: see visit_Match

    def visit_MatchStar(self, node: ast.MatchStar) -> ast.AST:
        self._check_reserved(node.name, node)
        return self._recurse(node)

    def visit_MatchMapping(self, node: ast.MatchMapping) -> ast.AST:
        self._check_reserved(node.rest, node)
        return self._recurse(node)

    def visit_MatchAs(self, node: ast.MatchAs) -> ast.AST:
        self._check_reserved(node.name, node)
        return self._recurse(node)

    visit_MatchOr = _recurse

    # ------------------------------------------------------------------
    # Helpers (reached by recursion into child nodes)
    # ------------------------------------------------------------------

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> ast.AST:
        """Rewrite bare ``except:`` to ``except Exception:``.

        Bare ``except:`` catches all exceptions including ``BaseException``
        subclasses (``KeyboardInterrupt``, ``SystemExit``, ``StTimeout``,
        ``StCancelled``).  Allowing that would let sandboxed code swallow
        the sandbox's own control signals, defeating timeouts and
        cancellation.
        """
        self._check_reserved(node.name, node)
        if node.type is None:
            node.type = ast.Name(id="Exception", ctx=ast.Load())
            ast.copy_location(node.type, node)
        return self._recurse(node)

    def visit_comprehension(self, node: ast.comprehension) -> ast.AST:
        node = cast(ast.comprehension, self._recurse(node))
        # Inject checkpoint as an always-true filter: __st_checkpoint__() or True
        checkpoint = ast.Call(
            func=ast.Name(id="__st_checkpoint__", ctx=ast.Load()),
            args=[],
            keywords=[],
        )
        always_true = ast.BoolOp(
            op=ast.Or(),
            values=[checkpoint, ast.Constant(value=True)],
        )
        ast.copy_location(checkpoint, node.iter)
        ast.copy_location(always_true, node.iter)
        node.ifs.insert(0, always_true)
        return node

    visit_arguments = _recurse

    def visit_arg(self, node: ast.arg) -> ast.AST:
        self._check_reserved(node.arg, node)
        return self._recurse(node)

    visit_keyword = _recurse
    visit_alias = _recurse
    visit_withitem = _recurse

    # ------------------------------------------------------------------
    # Operators and contexts (leaf nodes)
    # ------------------------------------------------------------------

    visit_Add = _recurse
    visit_Sub = _recurse
    visit_Mult = _recurse
    visit_Div = _recurse
    visit_FloorDiv = _recurse
    visit_Mod = _recurse
    visit_Pow = _recurse
    visit_LShift = _recurse
    visit_RShift = _recurse
    visit_BitOr = _recurse
    visit_BitXor = _recurse
    visit_BitAnd = _recurse
    visit_MatMult = _recurse
    visit_And = _recurse
    visit_Or = _recurse
    visit_Eq = _recurse
    visit_NotEq = _recurse
    visit_Lt = _recurse
    visit_LtE = _recurse
    visit_Gt = _recurse
    visit_GtE = _recurse
    visit_Is = _recurse
    visit_IsNot = _recurse
    visit_In = _recurse
    visit_NotIn = _recurse
    visit_Invert = _recurse
    visit_Not = _recurse
    visit_UAdd = _recurse
    visit_USub = _recurse
    visit_Load = _recurse
    visit_Store = _recurse
    visit_Del = _recurse

    # ------------------------------------------------------------------
    # Python 3.12+ type parameter nodes
    # ------------------------------------------------------------------

    if sys.version_info >= (3, 12):

        def _visit_type_param(self, node: ast.AST) -> ast.AST:
            self._check_reserved(node.name, node)  # type: ignore[attr-defined]
            return self._recurse(node)

        visit_TypeVar = _visit_type_param
        visit_ParamSpec = _visit_type_param
        visit_TypeVarTuple = _visit_type_param
        visit_TypeAlias = _recurse

    # ------------------------------------------------------------------
    # Python 3.14+ template string nodes
    # ------------------------------------------------------------------

    if sys.version_info >= (3, 14):
        visit_TemplateStr = _recurse
        visit_Interpolation = _recurse
