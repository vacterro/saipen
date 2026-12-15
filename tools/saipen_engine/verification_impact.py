"""Conservative, generation-bound impact selection; uncertainty requires FULL.

Narrow selection is certified only in a closed static import/call domain.
Arbitrary Python, file/reflection dependencies and protocol boundaries are not
guessed from extensions or import edges. A plan executes nothing and grants no
acceptance. Actual selected runs remain focused evidence, never full evidence.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import subprocess
import sys
from contextlib import suppress
from pathlib import Path, PurePosixPath

_BUILTINS = frozenset({
    "abs", "all", "any", "bool", "dict", "enumerate", "float", "frozenset", "int",
    "isinstance", "issubclass", "len", "list", "max", "min", "range", "repr", "reversed",
    "round", "set", "sorted", "str", "sum", "tuple", "zip", "object", "super",
    "ValueError", "TypeError", "AssertionError", "RuntimeError", "Exception",
})
_METHODS = frozenset({
    "append", "extend", "get", "items", "keys", "values", "copy", "count", "index",
    "split", "join", "strip", "startswith", "endswith", "lower", "upper", "replace",
    "assertEqual", "assertNotEqual", "assertTrue", "assertFalse", "assertIs", "assertIsNot",
    "assertIsNone", "assertIsNotNone", "assertIn", "assertNotIn", "assertRaises",
    "assertRaisesRegex", "assertGreater", "assertLess", "assertGreaterEqual", "assertLessEqual",
    "assertAlmostEqual", "assertCountEqual", "assertIsInstance", "subTest", "fail",
    "setUp", "tearDown",
})
_PURE_STDLIB = {
    "__future__": frozenset({"annotations"}),
    "unittest": frozenset({"TestCase", "skip", "skipIf", "skipUnless", "expectedFailure", "SkipTest"}),
    "math": frozenset({"ceil", "floor", "sqrt", "isfinite", "isclose", "sin", "cos", "pi", "e"}),
    "operator": frozenset({"add", "sub", "mul", "truediv"}),
    "json": frozenset({"loads", "dumps"}),
}
# Compatibility alias for existing callers/tests inspecting the pure stdlib map.
_STDLIB = _PURE_STDLIB
_BOUNDARY = re.compile(
    r"(?:validate|validator|fixture|conftest|admission|authority|guard|protocol|verification|"
    r"release|closure|baseline|registry|runtime|router|core_unit|test_runner|acceptance|operations|safeid)"
)
_FIXTURES = {"setUpModule", "tearDownModule", "setUpClass", "tearDownClass", "load_tests"}


def digest(value) -> str:
    content = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(content).hexdigest()


def _paths(changed):
    if not isinstance(changed, list):
        raise ValueError("changed paths must be a list")
    normalized = set()
    for raw in changed:
        if not isinstance(raw, str) or not raw:
            raise ValueError("changed path must be nonempty text")
        value = raw.replace("\\", "/")
        path = PurePosixPath(value)
        if path.is_absolute() or ":" in value or ".." in path.parts or str(path) == ".":
            raise ValueError("changed paths must remain inside the project")
        normalized.add(str(path))
    return sorted(normalized)


def git_changes(root: Path) -> list[str]:
    """Tracked plus added/untracked paths, without modifying the index or tree."""
    changes = []
    for command in (("diff", "--name-only", "-z", "HEAD", "--"),
                    ("ls-files", "--others", "--exclude-standard", "-z")):
        try:
            result = subprocess.run(["git", "-C", str(root), *command], stdin=subprocess.DEVNULL,
                                    capture_output=True, text=True, encoding="utf-8",
                                    errors="replace", timeout=30, check=False)
        except OSError:
            raise ValueError("Git unavailable; use an explicit --changed scope") from None
        if result.returncode:
            raise ValueError(
                "Git cannot establish changed paths; supply an explicit --changed scope"
            )
        changes.extend(value for value in result.stdout.split("\0") if value
                       and value.split("/")[0] not in {".git", ".saipen"})
    return _paths(changes)


def _module(path: str) -> str:
    parts = list(PurePosixPath(path).relative_to("tools").with_suffix("").parts)
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _chain(node):
    if isinstance(node, ast.Name):
        return [node.id]
    if isinstance(node, ast.Attribute) and (base := _chain(node.value)):
        return [*base, node.attr]
    return None


def _discovery_only(contents, inventory):
    """Prove the runner exports no unittest cases or discovery hooks.

    Both CLI files match test_*.py. Discovery imports them, but never calls
    main. Restrict this exception to the actual verifier and its thin entry
    point. Even identical bytes need an inert import surface. An ordinary
    consumer of either module invalidates the exception below.
    """
    engine = "saipen_engine.test_runner"
    stdlib = {name.casefold() for name in sys.stdlib_module_names}
    if engine not in inventory or any(name.split(".")[0].casefold() in stdlib
                                      for name in contents):
        return set()
    if contents[engine] != Path(__file__).with_name("test_runner.py").read_bytes():
        return set()

    def body(name):
        tree = ast.parse(contents[name])
        nodes = tree.body
        if ast.get_docstring(tree) is not None:
            nodes = nodes[1:]
        if (nodes and isinstance(nodes[-1], ast.If) and not nodes[-1].orelse
                and ast.unparse(nodes[-1].test) == "__name__ == '__main__'"):
            nodes = nodes[:-1]
        return nodes

    def inert(node):
        # None of the bindings used while creating definitions may be
        # replaced by a function whose body we would otherwise skip.
        if isinstance(node, (ast.FunctionDef, ast.ClassDef, ast.AnnAssign)):
            name = node.name if not isinstance(node, ast.AnnAssign) else getattr(
                node.target, "id", "")
            if name in {"frozenset", "re", "dataclass", "ValueError"}:
                return False
        if isinstance(node, ast.FunctionDef):
            return (not node.decorator_list and not node.name.startswith("__")
                    and node.name not in _FIXTURES and not getattr(node, "type_params", ())
                    and all(v is None or isinstance(v, ast.Constant)
                            for v in [*node.args.defaults, *node.args.kw_defaults]))
        if isinstance(node, ast.ClassDef):
            return (not node.keywords and not getattr(node, "type_params", ())
                    and not node.name.startswith("__") and node.name not in _FIXTURES
                    and [ast.unparse(b) for b in node.bases] in ([], ["ValueError"])
                    and [ast.unparse(d) for d in node.decorator_list] in (
                        [], ["dataclass(frozen=True)"])
                    and all(inert(item) for item in node.body))
        if isinstance(node, ast.Expr):
            return isinstance(node.value, ast.Constant)
        if isinstance(node, ast.AnnAssign):
            return (isinstance(node.target, ast.Name) and not node.target.id.startswith("__")
                    and (node.value is None or isinstance(node.value, ast.Constant)
                         or ast.unparse(node.value) in {"frozenset()", "()"}))
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
            if not isinstance(target, ast.Name) or not target.id.isupper():
                return False
            if isinstance(value, ast.Call):
                if (_chain(value.func) not in (["frozenset"], ["re", "compile"])
                        or value.keywords or len(value.args) != 1):
                    return False
                value = value.args[0]
            return isinstance(value, ast.Constant) or (
                isinstance(value, (ast.Set, ast.Tuple))
                and all(isinstance(item, ast.Constant) for item in value.elts))
        return False

    nodes = body(engine)
    if not nodes or ast.unparse(nodes[0]) != "from __future__ import annotations":
        return set()
    for node in nodes[1:]:
        if isinstance(node, ast.Import) and all(
                not alias.asname and alias.name in {
                    "hashlib", "json", "os", "stat", "re", "signal", "shutil",
                    "subprocess", "sys", "tempfile", "time"} for alias in node.names):
            continue
        if isinstance(node, ast.ImportFrom) and ast.unparse(node) in {
                "from contextlib import nullcontext, suppress",
                "from dataclasses import dataclass", "from pathlib import Path"}:
            continue
        if not inert(node):
            return set()
    result = {engine}
    if "test_runner" in inventory and [ast.unparse(n) for n in body("test_runner")] == [
            "from saipen_engine.test_runner import main"]:
        result.add("test_runner")
    return result


class _StaticDomain(ast.NodeVisitor):
    """Closed pure static domain separating import resolution from effect proof.

    Six distinct concepts are tracked explicitly:
    1. Import resolution: project module vs standard-library root vs unresolved.
    2. Callable identity: exact (module, symbol) bindings, never bare names.
    3. Semantic effect classification: only explicitly audited `_PURE_STDLIB`
       APIs are effect-free; resolving to stdlib (e.g. subprocess, pathlib, sys,
       shutil, tempfile, ast, contextlib) never grants effect-free trust.
    4. Actual dependency edges: `self.dependencies` records proven project edges.
    5. Proven independence: a module has no unproved effects and no edge to the
       changed subjects.
    6. Unresolved dependency domains: any unproved stdlib effect, filesystem
       access, subprocess launch, or dynamic/reflective construct records an
       issue in `self.unknown` and conservatively escalates the plan to FULL.
    """

    def __init__(self, name, modules):
        self.name, self.modules = name, modules
        self.dependencies, self.unknown = set(), set()
        self.aliases = {}
        self.definitions = set()
        self.fixtures = set()
        self.parents = {}

    def issue(self, node, text):
        self.unknown.add(f"line {node.lineno}: {text}")

    def dependency(self, name, node):
        if name not in self.modules:
            self.issue(node, f"unresolved import {name}")
            return False
        self.dependencies.add(name)
        parts = name.split(".")
        self.dependencies.update(".".join(parts[:i]) for i in range(1, len(parts))
                                 if ".".join(parts[:i]) in self.modules)
        return True

    def visit_Import(self, node):
        for alias in node.names:
            root = alias.name.split(".")[0]
            local = alias.asname or root
            if root in sys.stdlib_module_names and root in self.modules:
                self.issue(node, f"standard-library/project import collision {root}")
                self.dependency(root, node)
            elif alias.name in _PURE_STDLIB:
                self.aliases[alias.asname or alias.name] = ("stdlib", alias.name)
            elif root in sys.stdlib_module_names:
                # Import resolves to stdlib (not a project module), but its
                # semantic effect domain is NOT proven effect-free.
                self.issue(node, f"unproved standard-library effect domain {alias.name}")
                self.aliases[local] = ("stdlib_unproved", alias.name)
            elif self.dependency(alias.name, node):
                self.aliases[local] = ("project", alias.name)

    def visit_ImportFrom(self, node):
        base = node.module or ""
        if node.level:
            package = self.name.split(".")
            if not self.modules[self.name].endswith("/__init__.py"):
                package = package[:-1]
            base = ".".join([*package[:len(package) - node.level + 1], *base.split(".")]).strip(".")
        root = base.split(".")[0] if base else ""
        pure_stdlib = not node.level and base in _PURE_STDLIB
        stdlib_unproved = not node.level and not pure_stdlib and root in sys.stdlib_module_names
        if not node.level and root in sys.stdlib_module_names and root in self.modules:
            self.issue(node, f"standard-library/project import collision {base}")
            pure_stdlib = False
            stdlib_unproved = False
        if not pure_stdlib and not stdlib_unproved:
            self.dependency(base, node)
        for alias in node.names:
            local = alias.asname or alias.name
            if alias.name == "*":
                self.issue(node, "wildcard import has unknown exports")
            elif pure_stdlib:
                if alias.name in _PURE_STDLIB[base]:
                    self.aliases[local] = ("symbol", base, alias.name)
                else:
                    self.issue(node, f"unproved standard-library API {base}.{alias.name}")
                    self.aliases[local] = ("stdlib_unproved", f"{base}.{alias.name}")
            elif stdlib_unproved:
                self.issue(node, f"unproved standard-library effect API {base}.{alias.name}")
                self.aliases[local] = ("stdlib_unproved", f"{base}.{alias.name}")
            else:
                child = f"{base}.{alias.name}"
                if child in self.modules:
                    self.dependency(child, node)
                self.aliases[local] = ("project", child)

    def visit_If(self, node):
        # Canonical discovery imports modules; the conventional script entry
        # is not executed. Reassigning __name__ is rejected below.
        test = node.test
        if (isinstance(self.parents.get(node), ast.Module)
                and isinstance(test, ast.Compare) and isinstance(test.left, ast.Name)
                and test.left.id == "__name__" and len(test.ops) == 1
                and isinstance(test.ops[0], ast.Eq) and len(test.comparators) == 1
                and isinstance(test.comparators[0], ast.Constant)
                and test.comparators[0].value == "__main__"):
            for item in node.orelse:
                self.visit(item)
            return
        self.generic_visit(node)

    def visit_FunctionDef(self, node):
        self.definitions.add(node.name)
        if node.name in _FIXTURES:
            self.fixtures.add(node.name)
        if node.name in {"load_tests", "__getattr__", "__getattribute__", "__setattr__"}:
            self.issue(node, f"dynamic hook {node.name}")
        self.generic_visit(node)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        self.definitions.add(node.name)
        self.generic_visit(node)

    def visit_Name(self, node):
        if node.id in {"__builtins__", "__file__", "__loader__", "__spec__"}:
            self.issue(node, f"reflective context {node.id}")
        if isinstance(node.ctx, ast.Store) and node.id.startswith("__"):
            self.issue(node, "magic module/class namespace reassignment")
        if (isinstance(node.ctx, ast.Store)
                and node.id in _BUILTINS | self.aliases.keys() | self.definitions):
            self.issue(node, "callable/import binding reassignment")
        alias = self.aliases.get(node.id)
        if isinstance(node.ctx, ast.Load) and alias and alias[0] in {"stdlib", "stdlib_unproved"}:
            parent = self.parents.get(node)
            if not isinstance(parent, ast.Attribute) or parent.value is not node:
                self.issue(node, "standard-library namespace escapes the closed domain")

    def visit_arg(self, node):
        if node.arg in _BUILTINS | self.aliases.keys() | self.definitions:
            self.issue(node, "callable binding shadowed by an argument")

    def visit_Attribute(self, node):
        chain = _chain(node)
        if node.attr == "test_runner":
            self.issue(node, "runner used outside unittest discovery")
        if node.attr.startswith("_"):
            self.issue(node, "private/reflection attribute")
        if isinstance(node.ctx, ast.Store) and (not chain or chain[0] not in {"self", "cls"}):
            self.issue(node, "unproved shared-object mutation")
        if chain and chain[0] in self.aliases:
            alias = self.aliases[chain[0]]
            kind, module = alias[0], alias[1]
            if kind == "stdlib":
                if len(chain) != 2 or chain[1] not in _PURE_STDLIB.get(module, ()):
                    self.issue(node, "unproved standard-library attribute")
            elif kind == "stdlib_unproved":
                self.issue(node, f"unproved standard-library effect attribute {'.'.join(chain)}")
            elif kind == "symbol":
                self.issue(node, "unproved attribute of imported standard-library symbol")
        elif not chain or chain[0] not in {"self", "cls"}:
            self.issue(node, "unproved object attribute")
        self.generic_visit(node)

    def visit_Call(self, node):
        function = node.func
        chain = _chain(function)
        if isinstance(function, ast.Name):
            if function.id in self.aliases:
                alias = self.aliases[function.id]
                kind = alias[0]
                if kind == "symbol":
                    if alias[1] not in _PURE_STDLIB or alias[2] not in _PURE_STDLIB[alias[1]]:
                        self.issue(node, f"unproved standard-library callable {function.id}")
                elif kind in {"stdlib", "stdlib_unproved"}:
                    self.issue(node, f"unproved standard-library effect call {function.id}")
            elif function.id not in _BUILTINS | self.definitions:
                self.issue(node, f"unproved callable {function.id}")
        elif isinstance(function, ast.Attribute):
            if chain and chain[0] in self.aliases:
                alias = self.aliases[chain[0]]
                kind, module = alias[0], alias[1]
                if kind == "stdlib":
                    if len(chain) != 2 or chain[1] not in _PURE_STDLIB.get(module, ()):
                        self.issue(node, f"unproved standard-library call {'.'.join(chain)}")
                elif kind == "stdlib_unproved":
                    self.issue(node, f"unproved standard-library effect call {'.'.join(chain)}")
                elif kind == "symbol":
                    self.issue(node, f"unproved call on imported symbol {'.'.join(chain)}")
            elif not chain or function.attr not in _METHODS:
                self.issue(node, f"unproved method {function.attr}")
        else:
            self.issue(node, "dynamic callable expression")
        self.generic_visit(node)


def _static_import_edges(name: str, content: bytes, modules: dict[str, str]) -> set[str]:
    """Read-only AST import-edge extraction for non-certifying diagnostic hints."""
    try:
        tree = ast.parse(content.decode("utf-8-sig"), filename=modules[name])
    except (OSError, ValueError, SyntaxError):
        return set()
    edges: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in modules:
                    edges.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                package = name.split(".")
                if not modules[name].endswith("/__init__.py"):
                    package = package[:-1]
                base = ".".join([*package[:len(package) - node.level + 1], *base.split(".")]).strip(".")
            matched_child = False
            for alias in node.names:
                if alias.name != "*":
                    child = f"{base}.{alias.name}" if base else alias.name
                    if child in modules:
                        edges.add(child)
                        matched_child = True
            if base and base in modules and not matched_child:
                edges.add(base)
    return edges


def _diagnostic_focused_candidates(
    modules: dict[str, str],
    contents: dict[str, bytes],
    inventory: list[str],
    affected: set[str],
) -> list[str]:
    """Non-certifying direct static-import hint when FULL escalation is required.

    Uses a byte-stem prefilter followed by exact AST import parsing over test
    modules only, so engineers get fast diagnostic focused candidates without
    hub-module fan-out, without claiming complete coverage, and without
    weakening FULL escalation semantics.
    """
    if not affected or not inventory:
        return []
    stems = {mod.rsplit(".", 1)[-1].encode("utf-8") for mod in affected}
    candidates: list[str] = []
    for name in inventory:
        if name in affected:
            candidates.append(name)
            continue
        raw = contents.get(name, b"")
        if not any(stem in raw for stem in stems):
            continue
        if _static_import_edges(name, raw, modules) & affected:
            candidates.append(name)
    return candidates


def plan(root: Path | str, changed: list[str]) -> dict:
    """Certify only the supplied change scope; bind every plan to current bytes."""
    from .core_unit import tree_fingerprint

    root = Path(root).resolve()
    changed = _paths(changed)
    fingerprint = tree_fingerprint(root)
    ignored = [value for value in changed if value.split("/")[0] in {".git", ".saipen"}]
    subjects = [value for value in changed if value not in ignored]
    modules, contents, hashes, unknown = {}, {}, {}, []
    tools = root / "tools"
    for path in sorted(tools.rglob("*.py")):
        relative = path.relative_to(root).as_posix()
        if len(modules) >= 5000:
            unknown.append("source inventory exceeds the bounded static domain")
            break
        if path.is_symlink() or any(parent.is_symlink() for parent in path.parents
                                    if parent != root):
            unknown.append(f"{relative}: symlink source cannot establish closed coverage")
            continue
        name = _module(relative)
        if name in modules:
            unknown.append(f"{relative}: ambiguous import with {modules[name]}")
            continue
        modules[name] = relative
        try:
            content = path.read_bytes()
            hashes[relative] = hashlib.sha256(content).hexdigest()
            contents[name] = content
        except OSError as exc:
            unknown.append(f"{relative}: {type(exc).__name__}")
    inventory = []
    for name, path in modules.items():
        file = PurePosixPath(path)
        if not file.name.startswith("test_"):
            continue
        parents = file.relative_to("tools").parts[:-1]
        if all((tools.joinpath(*parents[:i]) / "__init__.py").is_file()
               for i in range(1, len(parents) + 1)):
            inventory.append(name)
    inventory.sort()
    by_path = {path: name for name, path in modules.items()}
    for path in subjects:
        if (not path.startswith("tools/") or not path.endswith(".py")
                or _BOUNDARY.search(PurePosixPath(path).stem) or path not in by_path):
            unknown.append(f"{path}: verification/fixture/protocol or unknown source boundary")
    graph, fixtures, scanned = {}, {}, set()
    pending = list(reversed(inventory)) if subjects and not unknown else []
    discovery_only = set()
    if pending:
        with suppress(OSError, SyntaxError, ValueError):
            discovery_only = _discovery_only(contents, inventory)
    while pending and not unknown:
        name = pending.pop()
        if name in scanned:
            continue
        scanned.add(name)
        # Discovery imports all containing packages, even if a nested test
        # never explicitly imports its parent.
        parts = name.split(".")
        parents = {".".join(parts[:i]) for i in range(1, len(parts))
                   if ".".join(parts[:i]) in modules}
        if name in discovery_only:
            graph[name] = parents
            pending.extend(reversed(sorted(parents - scanned)))
            continue
        try:
            tree = ast.parse(contents[name].decode("utf-8-sig"), filename=modules[name])
        except (KeyError, OSError, ValueError, SyntaxError) as exc:
            unknown.append(f"{modules.get(name, name)}: {type(exc).__name__}")
            break
        analysis = _StaticDomain(name, modules)
        analysis.parents = {child: parent for parent in ast.walk(tree)
                            for child in ast.iter_child_nodes(parent)}
        analysis.definitions.update(node.name for node in ast.walk(tree)
                                    if isinstance(node, (ast.FunctionDef, ast.ClassDef)))
        for node in analysis.parents:
            if ((isinstance(node, ast.alias) and (node.asname or node.name) == "__name__")
                    or getattr(node, "name", None) == "__name__"):
                analysis.issue(node, "ambiguous script entry binding")
        analysis.visit(tree)
        graph[name], fixtures[name] = analysis.dependencies | parents, analysis.fixtures
        if analysis.dependencies & discovery_only:
            unknown.append(f"{modules[name]}: runner used outside unittest discovery")
            break
        if analysis.unknown:
            # Audit IV P0 (SRC-494:R25): an unprovable module may consume
            # ANY subject dynamically, so uncertainty anywhere voids the
            # closed domain everywhere. Break to FULL; never exclude-and-
            # continue into a false IMPACT (reproduced omitted regression).
            details = sorted(analysis.unknown)
            unknown.append(f"{modules[name]}: {len(details)} unproved dependencies/effects; "
                           + "; ".join(details[:3]))
            break
        pending.extend(reversed(sorted(graph[name] - scanned)))
    scan_complete = bool(inventory) and bool(subjects) and not unknown
    early_full = bool(unknown)

    def closure(names):
        seen, pending = set(), list(names)
        while pending:
            name = pending.pop()
            if name not in seen:
                seen.add(name)
                pending.extend(graph.get(name, ()))
        return seen

    test_closures = {name: closure([name]) for name in inventory}
    affected = {by_path[path] for path in subjects if path in by_path}
    selected, reasons = [], {}
    for name in inventory:
        hits = sorted(test_closures[name] & affected)
        if hits:
            selected.append(name)
            reasons[name] = [f"depends on {modules[hit]}" for hit in hits]
    for path in subjects:
        name = by_path.get(path)
        if (not path.startswith("tools/") or not path.endswith(".py")
                or _BOUNDARY.search(PurePosixPath(path).stem) or name is None
                or fixtures.get(name)):
            unknown.append(f"{path}: verification/fixture/protocol or unknown source boundary")
        elif not early_full and not any(name in test_closures[test] for test in inventory):
            unknown.append(f"{path}: no proven static test consumer")
    if not inventory and subjects:
        unknown.append("no canonical test-module inventory")
    tier = "STATIC" if not subjects else "FULL" if unknown or not selected else "IMPACT"
    escalation = sorted(set(unknown)) if tier == "FULL" else []
    if tier == "IMPACT" and set(inventory) - discovery_only <= set(selected):
        tier = "FULL"
        escalation.append("the required selection covers the complete canonical family")
    if tier == "FULL":
        selected = inventory[:]
        for name in selected:
            reasons.setdefault(name, []).append("full canonical selection required")
    selectors = sorted(closure(selected))
    focused_tests = [name for name in selected
                     if name in affected or graph.get(name, set()) & affected]
    diagnostic_candidates = (
        _diagnostic_focused_candidates(modules, contents, inventory, affected)
        if tier == "FULL" and affected
        else []
    )
    if tree_fingerprint(root) != fingerprint:
        raise ValueError("source generation changed during impact analysis")
    return {
        "schema": 1, "kind": "conservative-impact-plan", "executed": False,
        "scope": "supplied changed paths; unlisted changes are not certified",
        "fingerprint": fingerprint, "changed": changed, "ignored": ignored,
        "tier": tier, "test_inventory": inventory, "selected_tests": selected,
        "scope_family": "unit", "focused_tests": focused_tests,
        "integration_tests": [name for name in selected if name not in focused_tests],
        "diagnostic_focused_candidates": diagnostic_candidates,
        "diagnostic_focused_certifies": False,
        "diagnostic_focused_notice": (
            "diagnostic feedback only; never certifies complete impacted-test coverage "
            "or replaces FULL verification"
        ),
        "selector_modules": selectors, "selection_reasons": reasons,
        "unknown_coverage": sorted(set(unknown)),
        "escalation_reasons": escalation,
        "source_inventory_sha256": digest(hashes),
        "dependency_information": "closed static domain only; no dynamic completeness assumed",
        "dependency_scan_complete": scan_complete,
        "scanned_dependency_modules": sorted(scanned),
        "discovery_only_modules": sorted(discovery_only & scanned),
        "dependency_files": {name: modules[name] for name in sorted(scanned) if name in modules},
        "early_full_escalation": early_full,
        "historical_failure_policy": "historical failures never justify omitting coverage",
        "escalation_requirements": ["FULL unit family"] if tier == "FULL" else [],
        "contracts": ["canonical unit discovery and fixtures", "import failures always selected",
                      "focused evidence remains distinct from full publication evidence"],
    }


def problem(root, selection):
    if not isinstance(selection, dict) or selection.get("kind") != "conservative-impact-plan":
        return "missing impact selection contract"
    if selection.get("tier") != "IMPACT":
        return "impact selection requires a broader or different verification tier"
    try:
        current = plan(root, selection.get("changed"))
    except (OSError, ValueError) as exc:
        return str(exc)
    return None if current == selection else "impact plan is stale, incomplete or modified"


def manifest_problem(selection, run):
    """Prove the exact filtered canonical discovery, including imported cases."""
    manifest = run.get("manifest")
    if not isinstance(manifest, dict):
        return "impact discovery manifest is missing"
    inventory = manifest.get("inventory")
    if (not isinstance(inventory, list) or not inventory
            or any(not isinstance(item, (list, tuple)) or len(item) != 2
                   or any(not isinstance(value, str) for value in item) for item in inventory)):
        return "impact discovery inventory is invalid"
    if manifest.get("inventory_sha256") != digest(inventory):
        return "impact discovery inventory digest disagrees"
    requested = selection["selector_modules"]
    if manifest.get("requested_modules") != requested:
        return "impact selector differs from its bound plan"
    if (manifest.get("expected_module_paths") != selection["dependency_files"]
            or manifest.get("dependency_origin_errors")
            or manifest.get("module_origins") != selection["dependency_files"]):
        return "impact runtime dependency origins do not match the analyzed source"
    errors = manifest.get("import_error_indices")
    if (not isinstance(errors, list) or any(type(i) is not int or not 0 <= i < len(inventory)
                                          for i in errors) or len(set(errors)) != len(errors)):
        return "impact import-error inventory is invalid"
    expected = [index for index, item in enumerate(inventory)
                if item[1] in requested or index in errors]
    if (manifest.get("selected_indices") != expected or not expected
            or manifest.get("selected") != len(expected)
            or manifest.get("discovered") != len(inventory)
            or run.get("ran") != len(expected)):
        return "impact execution omits or duplicates required canonical occurrences"
    if errors and run.get("status") == "PASS":
        return "impact execution cannot pass with an import error"
    return None


def command(root, args):
    """Read-only plans, or existing focused execution for a certified subset."""
    from . import core_unit, focused_unit

    try:
        changes = args.changed or git_changes(root)
        if args.changed:
            # Even an explicitly scoped iteration must not silently omit newly
            # added/modified tests visible to the repository's own change list.
            with suppress(ValueError):
                changes = sorted(set(changes) | {path for path in git_changes(root)
                                                if PurePosixPath(path).name.startswith("test_")})
        selection = plan(root, changes)
        if args.plan:
            return core_unit._emit({"ok": True, "executed": False, "selection": selection})
        if selection["tier"] != "IMPACT":
            return core_unit._emit({
                "ok": False, "executed": False, "selection": selection,
                "detail": "impact coverage is not a certified subset; no verification was executed",
                "required_command": [sys.executable, "-B", "tools/core_unit.py", "evidence",
                                     args.ticket, "--project-root", str(root)]
                if selection["tier"] == "FULL" else None,
            })
        args.pattern = ["test_*.py"]
        args.impact_selection = selection
        return focused_unit.evidence(root, args)
    except (OSError, ValueError) as exc:
        return core_unit._emit({"ok": False, "executed": False, "detail": str(exc)})
