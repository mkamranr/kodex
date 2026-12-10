"""`semantic_search`: find code by meaning with local embeddings (CTX-07). Offered only when enabled."""

from __future__ import annotations

from pydantic import Field

from kodex.context.ignore import is_secret_name
from kodex.shared.errors import ModelError
from kodex.tools.base import Tool, ToolArgs, ToolContext, ToolResult

SNIPPET_LINES = 12


class SemanticSearchTool(Tool):
    name = "semantic_search"
    description = ("Find code by meaning rather than exact text, e.g. 'where are passwords hashed' or 'retry logic for "
                   "HTTP calls'. Returns file line ranges ranked by similarity, with a short snippet. Use search for "
                   "exact names or strings, and read_file to see more of a result.")
    timeout = 600  # the first call may embed the repository

    class Args(ToolArgs):
        query: str = Field(..., min_length=3, description="What the code does, in words")
        limit: int = Field(8, ge=1, le=30)
        path: str = Field("", description="Limit to this directory or file")

    async def run(self, ctx: ToolContext, a: Args) -> ToolResult:
        if ctx.embeddings is None:
            return ToolResult.error("Semantic search is not enabled (context.embeddings). Use search.",
                                    kind="unavailable")
        if a.path:
            ctx.workspace.resolve(a.path)
        try:
            hits, stats = await ctx.embeddings.search(a.query, limit=a.limit, path=a.path)
        except ModelError as e:
            return ToolResult.error(f"Embedding endpoint failed: {e}. Use search instead.", kind="model")
        parts: list[str] = []
        shown = []
        for h in hits:
            rel = h["path"]
            if is_secret_name(rel.rsplit("/", 1)[-1]) or ctx.rules.is_ignored(rel):
                continue
            try:
                lines = (ctx.workspace.root / rel).read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue  # removed since it was indexed
            body = lines[h["start"] - 1:min(h["end"], h["start"] - 1 + SNIPPET_LINES)]
            snippet = "\n".join(f"{h['start'] + i:>5}  {ln}" for i, ln in enumerate(body))
            more = "\n    …" if h["end"] - h["start"] + 1 > SNIPPET_LINES else ""
            parts.append(f"{rel}:{h['start']}-{h['end']} (similarity {h['score']:.2f})\n{snippet}{more}")
            shown.append({"path": rel, "start": h["start"], "end": h["end"], "score": h["score"]})
        note = f"[index: {stats['updated']} file(s) re-embedded]\n" if stats.get("updated") else ""
        if not parts:
            return ToolResult(note + f"No semantically similar code found for {a.query!r}. Try search.",
                              data={"count": 0})
        return ToolResult(note + "\n\n".join(parts), data={"count": len(shown), "results": shown})
