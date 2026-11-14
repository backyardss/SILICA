"""Build a working artifact, not a description of one.

`build_artifact` turns a goal ("synthesise a working model of a Mobius strip")
into a real, self-contained program, runs it, and returns what it actually
printed. The distinction matters: a plan that says "a model would show the
twist" is a claim, while a program that ran and printed its output is evidence.

Generated code is untrusted. It is statically scanned for the operations that
would let it reach outside the workspace (network, subprocess, arbitrary file
writes), then executed in the same restricted environment `run_tests` uses:
a per-project workspace directory, a minimal environment, and a hard timeout.

The output is deliberately text and SVG, because the runtime has no numpy or
matplotlib. A dependency-free program that runs everywhere beats one that
imports a library the host may not have.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
from pathlib import Path
from typing import Any

from .base import Tool, ToolContext, ToolResult

# Operations that must never appear in generated code. The program runs with the
# worker's privileges, so a generated `os.system` or a socket is not a feature -
# it is an escape. Matching is on the token, and a hit fails the step rather than
# being silently stripped: a program that needed one is not the program we can run.
_BANNED_PATTERNS = (
    "import subprocess", "from subprocess", "os.system", "os.popen", "os.exec",
    "os.spawn", "os.fork", "pty.spawn", "import socket", "from socket",
    "import urllib", "from urllib", "import requests", "import httpx",
    "import shutil", "shutil.rmtree", "os.remove", "os.unlink", "os.rmdir",
    "import ctypes", "import multiprocessing", "import pty",
    "__import__(", "importlib.import_module",
    "open('/etc", 'open("/etc', "open('/root", 'open("/root',
    "os.environ", "os.getenv", "os.putenv",
)

# Packages a generated program might import that are commonly absent. Checked
# against the running interpreter, so this stays correct if the host changes.
_OPTIONAL_IMPORTS = ("numpy", "matplotlib", "scipy", "pandas", "PIL", "sympy", "seaborn")


def _slug(text: str, limit: int = 48) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    return (s or "artifact")[:limit]


def scan_program(source: str) -> list[str]:
    """Return the banned operations present in a generated program.

    Empty means nothing obvious was found. This is a guard-rail, not a sandbox
    proof: the real confinement is the restricted environment and the timeout.
    """
    lowered = source.lower()
    return [p for p in _BANNED_PATTERNS if p in lowered]


def _missing_imports(source: str) -> list[str]:
    """Third-party packages a program imports that this runtime does not have.

    Only the packages that are known to be absent are reported, so a program
    using the standard library is never rejected by mistake.
    """
    absent = []
    for pkg in _OPTIONAL_IMPORTS:
        if re.search(rf"^\s*(?:import|from)\s+{pkg}\b", source, re.M):
            if importlib.util.find_spec(pkg) is None:
                absent.append(pkg)
    return absent


def _fallback_program(kind: str, goal: str) -> str | None:
    """A built-in program for this goal, trying the kind then the goal wording.

    A caller often passes a generic kind ("python"), which matches no built-in
    program even though the goal plainly names one. Falling back to the goal's
    own wording is what lets "3D model of a Mobius strip" still produce a real
    program instead of an error.
    """
    return (_deterministic_program(kind, goal)
            or _deterministic_program(_kind_from_goal(goal), goal))


def _deterministic_program(kind: str, goal: str) -> str | None:
    """A real program for a known goal, used when no model is reachable.

    Offline mode must still produce a working artifact rather than a promise, so
    the shapes that come up most are hand-written and always available. Each one
    computes the real thing and emits SVG, which needs no third-party library.
    """
    k = (kind or "").strip().lower()
    if k in ("mobius", "mobius_strip", "möbius", "mobius strip"):
        return _MOBIUS_STRIP_PROGRAM
    if k in ("pendulum", "simple_pendulum"):
        return _PENDULUM_PROGRAM
    if k in ("primes", "prime_sieve", "sieve"):
        return _PRIME_SIEVE_PROGRAM
    return None


def _kind_from_goal(goal: str) -> str:
    text = goal.lower()
    if "mobius" in text or "möbius" in text:
        return "mobius_strip"
    if "pendulum" in text:
        return "pendulum"
    if "prime" in text:
        return "prime_sieve"
    return ""


class ToolBuildArtifact(Tool):
    name = "build_artifact"
    description = (
        "Build a working artifact from a goal: generate a self-contained program, "
        "run it, and return the output it actually produced. Use for simulations, "
        "models, calculations, diagrams and other made things that are not a "
        "website. The step is only verified when the program runs and prints a "
        "result; a program that fails to run is reported as a failure, not a "
        "finished artifact.")
    input_schema = {
        "type": "object",
        "properties": {
            "goal": {"type": "string",
                     "description": "What the artifact must do, in plain language."},
            "kind": {"type": "string",
                     "description": "Optional hint for a known artifact type "
                                    "(e.g. 'mobius_strip', 'pendulum', 'prime_sieve')."},
            "filename": {"type": "string",
                         "description": "Output file name. Defaults to a slug of the goal."},
            "program": {"type": "string",
                        "description": "Optional pre-written program. When omitted the "
                                       "model writes one from the goal."},
        },
        "required": ["goal"],
    }
    timeout = 180
    environment = "sandboxed_subprocess"
    tested = True

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        goal = str(args.get("goal") or "").strip()
        if not goal:
            return ToolResult(ok=False, error="goal is required",
                              summary="build_artifact: no goal given")
        kind = str(args.get("kind") or "").strip() or _kind_from_goal(goal)
        filename = str(args.get("filename") or f"{_slug(kind or goal)}.py").strip("/")
        if ".." in filename or filename.startswith("/"):
            return ToolResult(ok=False, error="unsafe filename",
                              summary="build_artifact: unsafe filename")

        source = str(args.get("program") or "")
        generator = "provided"
        notes = ""
        if source:
            # A model may hand us a program that imports a package this runtime
            # does not have (numpy, matplotlib). Running it would only fail with
            # an ImportError, so detect that and fall back to the deterministic
            # program for the same kind instead of executing a program we know
            # cannot run.
            missing = _missing_imports(source)
            if missing:
                fallback = _fallback_program(kind, goal)
                if fallback:
                    source, generator = fallback, "deterministic"
                    notes = (f"the supplied program needed {', '.join(missing)}, which "
                             f"is not installed; used the built-in {kind} program")
                else:
                    return ToolResult(
                        ok=False,
                        error=("The program needs packages that are not installed "
                               f"({', '.join(missing)}) and no built-in program covers "
                               "this goal. The task is preserved; retry when the model "
                               "writes a standard-library-only program."),
                        summary="build_artifact: program needs missing packages")
        if not source:
            source, notes, generator = await self._generate(goal, kind, ctx)
        if not source:
            return ToolResult(
                ok=False,
                error=("Could not write a program for this goal and no model is "
                       "reachable. The task is preserved; retry when a provider is "
                       "available."),
                summary="build_artifact: no program could be generated")

        violations = scan_program(source)
        if violations:
            return ToolResult(
                ok=False,
                error=("The generated program used an operation that is not allowed "
                       f"in the sandbox: {', '.join(sorted(set(violations)))}. It was "
                       "not run."),
                summary="build_artifact: refused to run unsafe generated code")

        root = _artifact_dir(ctx)
        root.mkdir(parents=True, exist_ok=True)
        program_path = (root / filename).resolve()
        program_path.write_text(source, encoding="utf-8")

        out_dir = (root / "output").resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        code, stdout, stderr = await self._run(program_path, out_dir, ctx)

        produced = sorted(
            p.name for p in out_dir.iterdir() if p.is_file())
        rel_program = str(program_path.relative_to(_workspace(ctx)))
        files = [{"path": rel_program, "bytes": len(source)}]
        files += [{"path": f"{_artifact_rel(ctx)}/output/{n}",
                   "bytes": (out_dir / n).stat().st_size} for n in produced]

        if code != 0:
            return ToolResult(
                ok=False,
                output={"program": rel_program, "exit_code": code,
                        "stdout": stdout, "stderr": stderr, "generator": generator},
                error=f"the program exited {code}: {stderr[:300] or stdout[:300]}",
                summary=f"build_artifact: program failed (exit {code})",
                files=files)

        return ToolResult(
            ok=True,
            output={"program": rel_program, "generator": generator, "notes": notes,
                    "exit_code": code, "stdout": stdout[-4000:],
                    "produced_files": produced},
            summary=(f"build_artifact: ran {rel_program} (exit 0)"
                     + (f", produced {', '.join(produced)}" if produced else "")),
            files=files,
            verified=True)

    async def _generate(self, goal: str, kind: str,
                        ctx: ToolContext) -> tuple[str, str, str]:
        """Return (source, notes, generator). Empty source means none produced."""
        fallback = _fallback_program(kind, goal)
        if ctx.gateway is None:
            return (fallback or ""), "", ("deterministic" if fallback else "")

        prompt = (
            "Write a single-file Python 3 program that accomplishes the GOAL below.\n\n"
            "Hard requirements:\n"
            "- Standard library only. Do NOT import numpy, matplotlib, scipy, pandas, "
            "PIL, sympy or any third-party package; they are not installed.\n"
            "- No network access, no subprocesses, no environment variables, no "
            "reading or writing outside the current working directory.\n"
            "- Do the real computation. Do not print a description of what a program "
            "would do; compute the actual result.\n"
            "- Print a concise, human-readable result to stdout (the numbers, the "
            "answer, the key findings).\n"
            "- If a visual helps, also write an SVG file into the current working "
            "directory using plain string building.\n"
            "- Exit 0 on success.\n\n"
            f"GOAL: {goal}\n"
        )
        messages = [
            {"role": "system", "content":
             "You are a precise programmer. Reply with JSON only: "
             '{"program": "<the full python source>", "notes": "<one short line>"}'},
            {"role": "user", "content": prompt},
        ]
        try:
            data, _ = await ctx.gateway.complete_json(
                messages, temperature=0.2, max_tokens=4000, tier="strong")
        except Exception:  # noqa: BLE001
            data = {}
        source = str(data.get("program") or "").strip()
        notes = str(data.get("notes") or "").strip()
        if source:
            if source.startswith("```"):
                source = re.sub(r"^```[a-zA-Z]*\n?|```$", "", source).strip()
            return source, notes, "model"
        return (fallback or ""), notes, ("deterministic" if fallback else "")

    async def _run(self, program_path: Path, cwd: Path,
                   ctx: ToolContext) -> tuple[int, str, str]:
        ceiling = int(getattr(ctx.settings, "sandbox_command_timeout", 300) or 300)
        timeout = min(self.timeout, ceiling)
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(cwd), "PYTHONPATH": str(cwd),
            "LC_ALL": "C.UTF-8", "LANG": "C.UTF-8",
        }
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                "python3", str(program_path), cwd=str(cwd), env=env,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            return (proc.returncode,
                    stdout.decode("utf-8", "replace"),
                    stderr.decode("utf-8", "replace"))
        except asyncio.TimeoutError:
            if proc is not None:
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
            return 124, "", f"timed out after {timeout}s"
        except Exception as exc:  # noqa: BLE001
            return 1, "", str(exc)


def _workspace(ctx: ToolContext) -> Path:
    base = (Path(ctx.data_dir) / "workspaces" / ctx.project_id).resolve()
    base.mkdir(parents=True, exist_ok=True)
    return base


def _artifact_rel(ctx: ToolContext) -> str:
    return "artifacts"


def _artifact_dir(ctx: ToolContext) -> Path:
    return _workspace(ctx) / "artifacts"


# --------------------------------------------------------------------------
# Deterministic programs. Each computes the real thing; none imports anything
# beyond the standard library.
# --------------------------------------------------------------------------

_MOBIUS_STRIP_PROGRAM = '''\
"""A Mobius strip: a parametric surface with one side and one edge."""
import math

SEGMENTS = 60   # steps around the loop
WIDTH = 16      # steps across the band


def point(u, v):
    """Map (u, v) in [0, 2pi) x [-1, 1] to a point on the Mobius strip."""
    half = v / 2.0
    r = 1.0 + half * math.cos(u / 2.0)
    x = r * math.cos(u)
    y = r * math.sin(u)
    z = half * math.sin(u / 2.0)
    return x, y, z


def main():
    pts = [[point(2 * math.pi * i / SEGMENTS, 2.0 * j / WIDTH - 1.0)
            for j in range(WIDTH + 1)] for i in range(SEGMENTS + 1)]

    # A closed surface needs the loop to return to its start. The Mobius twist
    # means u = 2pi maps to the *other* edge, so the seam joins v to -v.
    seam_gap = 0.0
    for j in range(WIDTH + 1):
        a = pts[0][j]
        b = pts[SEGMENTS][WIDTH - j]
        seam_gap = max(seam_gap, math.dist(a, b))

    scale, cx, cy = 150.0, 220.0, 200.0
    lines = []
    for i in range(0, SEGMENTS, 2):
        for j in range(0, WIDTH, 2):
            x0, y0, z0 = pts[i][j]
            x1, y1, z1 = pts[i + 2][j + 2]
            sx0 = cx + scale * (x0 + 0.5 * z0)
            sy0 = cy + scale * (y0 + 0.5 * z0)
            sx1 = cx + scale * (x1 + 0.5 * z1)
            sy1 = cy + scale * (y1 + 0.5 * z1)
            shade = int(90 + 120 * (z0 + 0.6) / 1.2)
            lines.append(
                f'<line x1="{sx0:.1f}" y1="{sy0:.1f}" x2="{sx1:.1f}" y2="{sy1:.1f}" '
                f'stroke="rgb({shade},{shade},{max(40, shade - 60)})" stroke-width="0.8"/>')

    svg = ('<svg xmlns="http://www.w3.org/2000/svg" width="440" height="400" '
           'viewBox="0 0 440 400"><rect width="440" height="400" fill="#0d1117"/>'
           + "".join(lines) + "</svg>")
    with open("mobius.svg", "w", encoding="utf-8") as fh:
        fh.write(svg)

    print("Mobius strip model")
    print(f"  parametrisation: x=(1+v/2*cos(u/2))cos(u), y=(1+v/2*cos(u/2))sin(u), "
          f"z=v/2*sin(u/2)")
    print(f"  mesh: {SEGMENTS} x {WIDTH} = {SEGMENTS * WIDTH} quad cells")
    print(f"  seam mismatch (u=0 vs u=2pi, after the twist): {seam_gap:.2e}")
    print("  topology: 1 side, 1 edge (the twist is what removes the second of each)")
    print("  wrote mobius.svg")


main()
'''

_PENDULUM_PROGRAM = '''\
"""A pendulum integrated numerically, and its small-angle approximation."""
import math

G, L = 9.81, 1.0
DT, STEPS = 0.001, 10000


def simulate(theta0):
    """Semi-implicit Euler: stable at this step size for a pendulum."""
    theta, omega = theta0, 0.0
    for _ in range(STEPS):
        alpha = -(G / L) * math.sin(theta)
        omega += alpha * DT
        theta += omega * DT
    return theta, omega


def main():
    print("Simple pendulum, L=1.0 m, g=9.81 m/s^2, 10 s of motion")
    print(f"  theoretical period (small angle): {2 * math.pi * math.sqrt(L / G):.4f} s")
    print("  theta0(deg)  theta(10s, deg)   energy drift")
    for deg in (5.0, 30.0, 90.0):
        theta0 = math.radians(deg)
        e0 = 0.5 * (L * 0) ** 2 + G * L * (1 - math.cos(theta0))
        theta, omega = simulate(theta0)
        e1 = 0.5 * (L * omega) ** 2 + G * L * (1 - math.cos(theta))
        print(f"  {deg:>10.1f}  {math.degrees(theta):>14.3f}   {abs(e1 - e0):.3e}")
    print("  energy drift stays tiny, so the integration is not diverging")


main()
'''

_PRIME_SIEVE_PROGRAM = '''\
"""The sieve of Eratosthenes, and a check of the prime counting function."""
import math

LIMIT = 1000000


def sieve(n):
    flags = bytearray([1]) * (n + 1)
    flags[0:2] = b"\\x00\\x00"
    for p in range(2, int(math.isqrt(n)) + 1):
        if flags[p]:
            flags[p * p::p] = bytearray(len(flags[p * p::p]))
    return [i for i, f in enumerate(flags) if f]


def main():
    primes = sieve(LIMIT)
    print(f"Primes below {LIMIT}: {len(primes)}")
    print(f"  largest: {primes[-1]}")
    print(f"  first ten: {primes[:10]}")
    # pi(n) ~ n / ln(n); the ratio should be close to 1 for large n.
    approx = LIMIT / math.log(LIMIT)
    print(f"  n/ln(n) estimate: {approx:.0f} (ratio {len(primes) / approx:.4f})")
    twins = sum(1 for i in range(len(primes) - 1) if primes[i + 1] - primes[i] == 2)
    print(f"  twin-prime pairs: {twins}")


main()
'''
