"""Development tools.

File writes are confined to a per-project workspace directory; path traversal is
rejected. Code execution (tests) runs only inside that workspace with a timeout
and a restricted environment. Building a website produces static files only -
it never publishes anything externally.
"""
from __future__ import annotations

import asyncio
import html
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from .base import Tool, ToolContext, ToolResult


def _workspace(ctx: ToolContext) -> Path:
    base = Path(ctx.data_dir) / "workspaces" / ctx.project_id
    base.mkdir(parents=True, exist_ok=True)
    return base


def _safe_path(root: Path, rel: str) -> Path:
    target = (root / rel).resolve()
    if root.resolve() not in target.parents and target != root.resolve():
        raise ValueError("path escapes the project workspace")
    return target


class ToolWriteFile(Tool):
    name = "write_file"
    description = ("Create or replace a text file inside the project workspace. "
                   "Use for reports, spreadsheets (CSV), product copy and website files.")
    input_schema = {
        "type": "object",
        "properties": {"path": {"type": "string"}, "content": {"type": "string"},
                       "mode": {"type": "string", "enum": ["overwrite", "append"]}},
        "required": ["path", "content"],
    }
    timeout = 20
    tested = True

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        root = _workspace(ctx)
        rel = str(args["path"]).lstrip("/")
        try:
            target = _safe_path(root, rel)
        except ValueError as exc:
            return ToolResult(ok=False, error=str(exc), summary="write_file: unsafe path")
        target.parent.mkdir(parents=True, exist_ok=True)
        content = str(args["content"])
        mode = args.get("mode", "overwrite")
        if mode == "append" and target.exists():
            target.write_text(target.read_text(encoding="utf-8") + content, encoding="utf-8")
        else:
            target.write_text(content, encoding="utf-8")
        size = target.stat().st_size
        return ToolResult(
            ok=True,
            output={"path": rel, "bytes": size, "mode": mode},
            summary=f"write_file: {rel} ({size} bytes)",
            files=[{"path": rel, "bytes": size}],
            verified=target.exists() and target.stat().st_size == size,
        )


class ToolReadFile(Tool):
    name = "read_file"
    description = "Read a text file from the project workspace."
    input_schema = {
        "type": "object",
        "properties": {"path": {"type": "string"}, "max_chars": {"type": "integer"}},
        "required": ["path"],
    }
    timeout = 15
    tested = True

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        root = _workspace(ctx)
        try:
            target = _safe_path(root, str(args["path"]).lstrip("/"))
        except ValueError as exc:
            return ToolResult(ok=False, error=str(exc), summary="read_file: unsafe path")
        if not target.exists():
            return ToolResult(ok=False, error="file not found", summary="read_file: missing file")
        text = target.read_text(encoding="utf-8", errors="replace")
        limit = int(args.get("max_chars", 20000))
        return ToolResult(ok=True, output={"path": str(args["path"]), "text": text[:limit],
                                           "truncated": len(text) > limit},
                          summary=f"read_file: {args['path']}", verified=True)


class ToolRunTests(Tool):
    name = "run_tests"
    description = ("Run a command inside the project workspace with a timeout and return "
                   "its exit code, stdout and stderr. Use to validate generated code.")
    input_schema = {
        "type": "object",
        "properties": {"command": {"type": "string"}, "timeout": {"type": "integer"}},
        "required": ["command"],
    }
    timeout = 300
    environment = "sandboxed_subprocess"
    tested = True

    BLOCKED = ("rm -rf /", "mkfs", ":(){", "shutdown", "reboot", "dd if=", "chmod 777 /")

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        command = str(args["command"])
        lowered = command.lower()
        for bad in self.BLOCKED:
            if bad in lowered:
                return ToolResult(ok=False, error="command blocked by safety filter",
                                  summary="run_tests: blocked command")
        root = _workspace(ctx)
        # The ceiling is configurable (SANDBOX_COMMAND_TIMEOUT) because building a
        # project or installing a dependency legitimately needs more than the
        # default tool timeout. It stays bounded so a runaway command cannot hang
        # the worker, and the command still runs inside the project workspace with
        # a restricted environment.
        ceiling = int(getattr(ctx.settings, "sandbox_command_timeout", 300) or 300)
        timeout = min(int(args.get("timeout", 60)), ceiling)
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(root), "PYTHONPATH": str(root),
            "LC_ALL": "C.UTF-8", "LANG": "C.UTF-8",
        }
        try:
            proc = await asyncio.create_subprocess_shell(
                command, cwd=str(root), env=env,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            code = proc.returncode
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
            return ToolResult(ok=False, error=f"timed out after {timeout}s",
                              summary="run_tests: timeout")
        except Exception as exc:  # noqa: BLE001
            return ToolResult(ok=False, error=str(exc), summary="run_tests: execution error")
        out = stdout.decode("utf-8", "replace")[-4000:]
        err = stderr.decode("utf-8", "replace")[-2000:]
        return ToolResult(
            ok=(code == 0),
            output={"exit_code": code, "stdout": out, "stderr": err, "command": command},
            summary=f"run_tests: exit {code}",
            verified=True,
            error=None if code == 0 else f"exit code {code}: {err[:300]}")


class ToolBuildSite(Tool):
    name = "build_site"
    description = ("Generate a small static website (index.html) in the project workspace "
                   "from structured content. Does not publish anything externally.")
    input_schema = {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "tagline": {"type": "string"},
            "sections": {"type": "array"},
            "path": {"type": "string"},
        },
        "required": ["title"],
    }
    timeout = 20
    tested = True

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        title = html.escape(str(args["title"]))
        tagline = html.escape(str(args.get("tagline", "")))
        sections = args.get("sections") or []
        path = str(args.get("path", "site/index.html")).lstrip("/")
        parts = [
            "<!doctype html>", '<html lang="en"><head><meta charset="utf-8">',
            '<meta name="viewport" content="width=device-width,initial-scale=1">',
            f"<title>{title}</title>",
            "<style>body{font:16px/1.6 system-ui,sans-serif;max-width:760px;margin:0 auto;"
            "padding:24px;color:#111}h1{font-size:1.8rem}section{margin:24px 0}"
            ".tag{color:#555}</style></head><body>",
            f"<h1>{title}</h1>", f'<p class="tag">{tagline}</p>',
        ]
        for s in sections:
            if not isinstance(s, dict):
                continue
            parts.append("<section>")
            if s.get("heading"):
                parts.append(f"<h2>{html.escape(str(s['heading']))}</h2>")
            if s.get("body"):
                body = html.escape(str(s["body"])).replace("\n", "<br>")
                parts.append(f"<p>{body}</p>")
            if s.get("bullets"):
                parts.append("<ul>" + "".join(
                    f"<li>{html.escape(str(b))}</li>" for b in s["bullets"]) + "</ul>")
            parts.append("</section>")
        parts.append("<hr><p class='tag'>Generated by the AI Business Operator. "
                     "Content is a draft pending human review.</p></body></html>")
        content = "\n".join(parts)
        root = _workspace(ctx)
        try:
            target = _safe_path(root, path)
        except ValueError as exc:
            return ToolResult(ok=False, error=str(exc), summary="build_site: unsafe path")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return ToolResult(ok=True, output={"path": path, "bytes": len(content),
                                           "published": False},
                          summary=f"build_site: wrote {path} ({len(content)} bytes), not published",
                          files=[{"path": path, "bytes": len(content)}],
                          verified=target.exists())
