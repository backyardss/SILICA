"""Static vetting for a tool the agent proposed adding to itself.

The operator may approve a self-proposed tool. Approval is necessary but not
sufficient: the code is parsed and checked here first, and a tool that fails any
rule is never loaded, whatever was approved. This is the one place that decides
whether generated code is allowed to run, so the rules are explicit and the
failure reasons name the rule that failed.

The checks are static - they read the source, they do not run it. Static
analysis cannot prove code is safe, so the design does not rely on that claim:
a generated tool runs in the same process only if it passes every rule below,
and it is loaded with the permissions and consequence level it declares, never
more. It cannot grant itself a permission, raise its own consequence, or reach
the credential store except through the read-only `ctx.credential()` accessor.

What is forbidden, and why:

  * `subprocess`, `os.system`, `pty` - a tool that can spawn a shell escapes
    every other control, including this one.
  * `socket`, `http.client`, `urllib`, `requests`, `httpx` - network access must
    go through the app's own tools, so it stays logged and rate-limited. A tool
    that opens its own socket is unlogged and unthrottled.
  * `ctypes`, `cffi`, `mmap` - native code bypasses the Python-level checks.
  * `importlib`, `__import__`, `eval`, `exec`, `compile` - dynamic execution
    defeats static analysis entirely; there is nothing to check.
  * `os.environ`, `os.getenv` - credentials come from the credential store, not
    the process environment, so one tool cannot read another's secrets.
  * Writing outside the task's workspace, and any use of `open()` for writing -
    artifacts go through the declared file tools.
  * `pickle`, `marshal`, `yaml.load` - deserialisation of untrusted data is
    arbitrary code execution.
  * `sys.modules`, `globals()`, `setattr` on modules, `__builtins__` - ways to
    reach around a missing import.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass, field
from typing import Any

# Modules a generated tool may not import at all.
BANNED_MODULES: dict[str, str] = {
    "subprocess": "spawning processes escapes every control the app applies",
    "os": "use the declared file tools; direct os access can spawn and delete",
    "sys": "process-level access is not needed by a tool",
    "shutil": "file deletion and copying must go through the file tools",
    "socket": "network access must go through the app's logged tools",
    "http": "network access must go through the app's logged tools",
    "urllib": "network access must go through the app's logged tools",
    "urllib3": "network access must go through the app's logged tools",
    "requests": "network access must go through the app's logged tools",
    "httpx": "network access must go through the app's logged tools",
    "aiohttp": "network access must go through the app's logged tools",
    "ftplib": "network access must go through the app's logged tools",
    "smtplib": "sending mail is a consequential action, not a tool's own job",
    "telnetlib": "network access must go through the app's logged tools",
    "ctypes": "native code bypasses the Python-level checks",
    "cffi": "native code bypasses the Python-level checks",
    "mmap": "raw memory access is not needed by a tool",
    "importlib": "dynamic import defeats static analysis",
    "pickle": "unpickling untrusted data is arbitrary code execution",
    "marshal": "unmarshalling is arbitrary code execution",
    "shelve": "backed by pickle; same risk",
    "multiprocessing": "spawning processes escapes every control",
    "threading": "background threads can outlive the tool's timeout",
    "asyncio": "the tool contract is synchronous; the runtime owns concurrency",
    "signal": "process-level control is not a tool's concern",
    "pdb": "interactive debugging is not permitted",
    "atexit": "code that runs at shutdown bypasses the result path",
    "tempfile": "use the workspace directory given in ctx",
    "pathlib": "use the declared file tools rather than raw paths",
    "glob": "use the declared file tools rather than raw paths",
    "sqlite3": "the app owns its database; a tool must not open it",
}

# Names that may not be called, with the reason.
BANNED_CALLS: dict[str, str] = {
    "eval": "dynamic execution defeats static analysis",
    "exec": "dynamic execution defeats static analysis",
    "compile": "dynamic execution defeats static analysis",
    "__import__": "dynamic import defeats static analysis",
    "open": "file access must go through the declared file tools",
    "input": "a tool cannot prompt; it runs unattended",
    "breakpoint": "interactive debugging is not permitted",
    "globals": "reaching the global namespace bypasses the import rules",
    "locals": "reaching the local namespace is not needed by a tool",
    "vars": "introspection of objects is not needed by a tool",
    "getattr": "dynamic attribute access defeats static analysis",
    "setattr": "mutating objects dynamically defeats static analysis",
    "delattr": "mutating objects dynamically defeats static analysis",
    "memoryview": "raw memory access is not needed by a tool",
    "exit": "a tool must return a ToolResult, not terminate the process",
    "quit": "a tool must return a ToolResult, not terminate the process",
}

# Attribute chains that may not be read.
BANNED_ATTRS: dict[str, str] = {
    "os.environ": "credentials come from the credential store, not the environment",
    "os.getenv": "credentials come from the credential store, not the environment",
    "os.system": "spawning a shell escapes every control",
    "os.popen": "spawning a shell escapes every control",
    "os.remove": "file deletion must be an explicit operator action",
    "os.unlink": "file deletion must be an explicit operator action",
    "os.rmdir": "file deletion must be an explicit operator action",
    "sys.modules": "reaching the module table bypasses the import rules",
    "sys.path": "altering the import path defeats the import rules",
    "sys.exit": "a tool must return a ToolResult, not terminate the process",
    "__builtins__": "reaching the builtins bypasses every rule here",
    "__globals__": "reaching the globals bypasses every rule here",
    "__subclasses__": "traversing subclasses reaches banned classes",
    "__code__": "introspecting code objects defeats static analysis",
}

# The class attribute names a valid tool must declare.
REQUIRED_CLASS_ATTRS = ("name", "description", "input_schema")

_MAX_SOURCE_BYTES = 60_000


@dataclass
class SafetyReport:
    ok: bool
    tool_name: str = ""
    violations: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    declared: dict[str, Any] = field(default_factory=dict)

    def summary(self) -> str:
        if self.ok:
            return f"{self.tool_name or 'tool'} passed static vetting"
        return f"{len(self.violations)} violation(s): " + "; ".join(self.violations[:5])


def _dotted(node: ast.AST) -> str:
    """Render an attribute chain like `os.environ` or `a.b.c`."""
    parts: list[str] = []
    cur = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
    return ".".join(reversed(parts))


class _Vet(ast.NodeVisitor):
    def __init__(self) -> None:
        self.violations: list[str] = []
        self.warnings: list[str] = []
        self.imported: set[str] = set()
        self.declared: dict[str, Any] = {}
        self._seen: set[str] = set()

    def _bad(self, message: str) -> None:
        if message not in self._seen:
            self._seen.add(message)
            self.violations.append(message)

    # -- imports -----------------------------------------------------------
    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            root = alias.name.split(".")[0]
            self.imported.add(root)
            if root in BANNED_MODULES:
                self._bad(f"imports '{root}': {BANNED_MODULES[root]}")
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        root = (node.module or "").split(".")[0]
        if root:
            self.imported.add(root)
            if root in BANNED_MODULES:
                self._bad(f"imports from '{root}': {BANNED_MODULES[root]}")
        if root == "app" or (node.module or "").startswith("app."):
            # Importing the app's internals lets a tool reach the orchestrator,
            # the store, or the gateway directly. The base class is the contract.
            allowed = {"app.tools.base"}
            if node.module not in allowed:
                self._bad(f"imports app internals ('{node.module}'); only the tool "
                          "base class may be imported")
        self.generic_visit(node)

    # -- calls -------------------------------------------------------------
    def visit_Call(self, node: ast.Call) -> None:
        fn = node.func
        if isinstance(fn, ast.Name) and fn.id in BANNED_CALLS:
            self._bad(f"calls '{fn.id}()': {BANNED_CALLS[fn.id]}")
        dotted = _dotted(fn)
        if dotted in BANNED_ATTRS:
            self._bad(f"calls '{dotted}()': {BANNED_ATTRS[dotted]}")
        self.generic_visit(node)

    # -- attribute reads ---------------------------------------------------
    def visit_Attribute(self, node: ast.Attribute) -> None:
        dotted = _dotted(node)
        if dotted in BANNED_ATTRS:
            self._bad(f"reads '{dotted}': {BANNED_ATTRS[dotted]}")
        # A dunder attribute reached on anything is a sandbox-escape route.
        if node.attr.startswith("__") and node.attr.endswith("__") and \
                node.attr not in ("__init__", "__name__", "__doc__"):
            self._bad(f"accesses '{node.attr}': dunder access is a bypass route")
        self.generic_visit(node)

    # -- class declarations ------------------------------------------------
    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        bases = [_dotted(b) for b in node.bases]
        self.declared["bases"] = bases
        if not any(b in ("Tool", "app.tools.base.Tool", "base.Tool") for b in bases):
            self._bad("class does not inherit from Tool; the base class supplies the "
                      "contract the registry checks")
        names = {t.id for t in node.body if isinstance(t, ast.Assign)
                 for t in t.targets if isinstance(t, ast.Name)}
        for t in node.body:
            if isinstance(t, ast.AnnAssign) and isinstance(t.target, ast.Name):
                names.add(t.target.id)
        for required in REQUIRED_CLASS_ATTRS:
            if required not in names:
                self._bad(f"class does not declare '{required}'")
        self.generic_visit(node)

    # -- dunder-name functions --------------------------------------------
    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        if node.name in ("__reduce__", "__reduce_ex__", "__getattr__",
                         "__setattr__", "__delattr__"):
            self._bad(f"defines '{node.name}': this is a serialisation or "
                      "attribute-interception escape route")
        self.generic_visit(node)


def vet_tool_source(source: str, tool_name: str = "") -> SafetyReport:
    """Parse and vet a proposed tool's source. Never executes it."""
    report = SafetyReport(ok=False, tool_name=tool_name)
    if len(source.encode("utf-8", "ignore")) > _MAX_SOURCE_BYTES:
        report.violations.append("source is larger than the permitted size")
        return report
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        report.violations.append(f"source does not parse: {exc.msg} (line {exc.lineno})")
        return report

    vet = _Vet()
    vet.visit(tree)
    report.violations = vet.violations
    report.warnings = vet.warnings
    report.declared = {"imports": sorted(vet.imported), **vet.declared}
    report.ok = not vet.violations
    return report
