"""Symbol navigation tools (TOOL-08, CTX-06): find_symbol, outline, find_references. All read-only."""

from __future__ import annotations

import asyncio
import re
from typing import Literal

from pydantic import Field

from kodex.context.ignore import is_secret_name
from kodex.context.lsp import LspError, language_of
from kodex.context.search import search as lexical_search
from kodex.context.symbols import Symbol, SymbolIndex, supported
from kodex.tools.base import Tool, ToolArgs, ToolContext, ToolResult

Kind = Literal["class", "interface", "struct", "enum", "type", "function", "method", "constant"]


async def get_index(ctx: ToolContext) -> SymbolIndex:
    if ctx.index is None:
        ctx.index = await asyncio.to_thread(SymbolIndex, ctx.root, ctx.scanner)
    await asyncio.to_thread(ctx.index.refresh)
    return ctx.index


def fmt(s: Symbol) -> str:
    sig = f"  {s.signature}" if s.signature and s.signature != s.name else ""
    span = f"-{s.end_line}" if s.end_line > s.line else ""
    return f"{s.path}:{s.line}{span} {s.kind} {s.qualname}{sig}"


class FindSymbol(Tool):
    name = "find_symbol"
    description = ("Find where classes, functions, methods and types are defined, by name (exact matches first, then "
                   "prefix/substring). Use 'Class.method' to search inside a class. Faster and more precise than search "
                   "for definitions.")

    class Args(ToolArgs):
        query: str = Field(..., min_length=1, description="Symbol name, part of it, or Container.name")
        kind: Kind | None = None
        path: str = Field("", description="Limit to this directory or file")
        max_results: int = Field(30, ge=1, le=200)

    async def run(self, ctx: ToolContext, a: Args) -> ToolResult:
        if a.path:
            ctx.workspace.resolve(a.path)
        idx = await get_index(ctx)
        found = await asyncio.to_thread(idx.find, a.query, kind=a.kind, path=a.path, limit=a.max_results)
        if not found:
            return ToolResult(f"No symbol matching {a.query!r}. Try a shorter name, or search for usages.",
                              data={"count": 0})
        return ToolResult("\n".join(fmt(s) for s in found), data={"count": len(found)})


class Outline(Tool):
    name = "outline"
    description = "List the classes, functions and methods defined in a file, with line ranges (no file contents)."

    class Args(ToolArgs):
        path: str

    async def run(self, ctx: ToolContext, a: Args) -> ToolResult:
        p = ctx.workspace.resolve(a.path)
        rel = ctx.workspace.rel(p)
        if not p.is_file():
            return ToolResult.error(f"{rel} is not a file")
        if not supported(rel):
            return ToolResult.error(f"No outline support for {rel}; use read_file or search")
        if is_secret_name(p.name) or ctx.rules.is_ignored(rel):
            return ToolResult.error(f"{rel} is excluded from the index")
        idx = await get_index(ctx)
        syms = await asyncio.to_thread(idx.outline, rel)
        if not syms:
            return ToolResult(f"{rel}: no definitions found", data={"count": 0})
        lines = []
        for s in syms:
            indent = "  " * (s.container.count(".") + 1 if s.container else 0)
            span = f"-{s.end_line}" if s.end_line > s.line else ""
            lines.append(f"{indent}{s.line}{span} {s.kind} {s.name}")
        return ToolResult(f"{rel}\n" + "\n".join(lines), data={"count": len(syms)})


class FindReferences(Tool):
    name = "find_references"
    description = ("Find the definition(s) and usages of a symbol across the workspace. Uses a configured language "
                   "server for exact results, otherwise a whole-word text search (which may include unrelated "
                   "symbols with the same name).")
    timeout = 120

    class Args(ToolArgs):
        symbol: str = Field(..., min_length=1, description="Symbol name, or Container.name")
        path: str = Field("", description="File that defines the symbol, to pick one of several definitions")
        max_results: int = Field(100, ge=1, le=500)

    async def run(self, ctx: ToolContext, a: Args) -> ToolResult:
        if a.path:
            ctx.workspace.resolve(a.path)
        idx = await get_index(ctx)
        name = a.symbol.rpartition(".")[2].strip()
        if not re.fullmatch(r"[\w$]+", name):
            return ToolResult.error("symbol must be an identifier, optionally prefixed with Container.")
        defs = [s for s in await asyncio.to_thread(idx.find, a.symbol, path=a.path, limit=50) if s.name == name]
        head = ["Definitions:", *(f"  {fmt(s)}" for s in defs[:10])] if defs else [f"No indexed definition of {name}."]
        notes: list[str] = []
        if defs and ctx.lsp is not None:
            target = defs[0]
            lang = language_of(target.path)
            client = await ctx.lsp.client_for(lang)
            if client is not None:
                try:
                    locs = await client.references(ctx.root / target.path, target.line, target.col)
                    return self._from_lsp(ctx, head, target, locs, a.max_results)
                except (LspError, OSError) as e:
                    notes.append(f"[language server failed ({e}); fell back to text search]")
            elif (server := ctx.lsp.server_for(lang)) is not None:
                notes.append(f"[language server for {lang} unavailable: "
                             f"{ctx.lsp.errors.get(server.id, 'not running')}; used text search]")
        res = await asyncio.to_thread(lexical_search, ctx.scanner, rf"\b{re.escape(name)}\b", regex=True,
                                      case_sensitive=True, max_results=a.max_results)
        def_lines = {(s.path, s.line) for s in defs}
        body = [f"  {h.path}:{h.line}:{' (definition)' if (h.path, h.line) in def_lines else ''} {h.text.strip()}"
                for h in res.hits]
        out = head + [f"Usages of '{name}' (text search, whole word):", *(body or ["  none"])]
        if res.truncated:
            out.append(f"[truncated at {a.max_results}]")
        return ToolResult("\n".join(notes + out), data={"count": len(res.hits), "engine": "text"})

    def _from_lsp(self, ctx: ToolContext, head: list[str], target: Symbol, locs, limit: int) -> ToolResult:
        lines: list[str] = []
        cache: dict[str, list[str]] = {}
        outside = 0
        for path, line, _col in locs:
            try:
                rel = path.resolve().relative_to(ctx.root).as_posix()
            except ValueError:
                outside += 1  # e.g. library sources; not readable through Kodex
                continue
            if ctx.rules.is_ignored(rel) or is_secret_name(rel.rsplit("/", 1)[-1]):
                continue
            if rel not in cache:
                try:
                    cache[rel] = (ctx.root / rel).read_text(encoding="utf-8", errors="replace").splitlines()
                except OSError:
                    cache[rel] = []
            text = cache[rel][line - 1].strip() if 0 < line <= len(cache[rel]) else ""
            mark = " (definition)" if (rel, line) == (target.path, target.line) else ""
            lines.append(f"  {rel}:{line}:{mark} {text}")
            if len(lines) >= limit:
                break
        out = head + [f"References to {target.qualname} (language server):", *(lines or ["  none"])]
        if outside:
            out.append(f"[{outside} reference(s) outside the workspace omitted]")
        return ToolResult("\n".join(out), data={"count": len(lines), "engine": "lsp"})


def navigation_tools() -> list[Tool]:
    return [FindSymbol(), Outline(), FindReferences()]


NAVIGATION_TOOLS = ["find_symbol", "outline", "find_references"]
