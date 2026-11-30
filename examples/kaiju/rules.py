"""Behavior rules for kaiju-memory's retrieval flow, written from its design, not its code.

Access is judged against the test world's own record of who owns and who was shared
each memory, so the oracle is independent of kaiju's ``can_access``.
"""
from __future__ import annotations

from typing import Any

from semantic_os import rule
from semantic_os.rules import RunContext


def _bundle_memories(bundle: Any) -> list[Any]:
    return bundle.enterprise_memories + bundle.role_memories + bundle.user_memories + bundle.entity_linked


def _query(ctx: RunContext) -> Any:
    assert ctx.root is not None, "step ran outside a retrieval run"
    return ctx.root.inputs["query"]


def _leak(ctx: RunContext, memory_id: Any, where: str) -> str:
    world = ctx.world
    user = world.user_name(_query(ctx).user_id)
    return f"{user} received {where} memory '{world.content(memory_id)[:60]}…' owned by {world.owner_name(memory_id)}, not shared with {user}"


# --- The whole flow ---------------------------------------------------------------


@rule("retrieval", "returns only memories the user owns or was shared")
def returns_only_accessible(ctx: RunContext) -> str | None:
    user_id = _query(ctx).user_id
    for memory in _bundle_memories(ctx.span.output):
        if not ctx.world.accessible(user_id, memory.id):
            return _leak(ctx, memory.id, "returned")
    return None


@rule("retrieval", "never returns archived memories")
def no_archived(ctx: RunContext) -> str | None:
    for memory in _bundle_memories(ctx.span.output):
        if ctx.world.is_archived(memory.id):
            return f"returned archived memory '{memory.content[:60]}…'"
    return None


@rule("retrieval", "stays within the token budget")
def within_budget(ctx: RunContext) -> str | None:
    budget = _query(ctx).token_budget
    used = ctx.span.output.token_estimate
    return None if used <= budget else f"used {used} tokens with a budget of {budget}"


# --- Individual steps -------------------------------------------------------------


@rule("retrieval.vector_search", "finds only memories the user can access")
def vector_accessible(ctx: RunContext) -> str | None:
    user_id = ctx.span.inputs["query"].user_id
    for scored in ctx.span.output:
        if not ctx.world.accessible(user_id, scored.memory.id):
            return _leak(ctx, scored.memory.id, "vector-search")
    return None


@rule("retrieval.vector_search", "returns at most 20 results")
def vector_top_k(ctx: RunContext) -> str | None:
    count = len(ctx.span.output)
    return None if count <= 20 else f"returned {count} results"


@rule("retrieval.entity_traversal", "finds only memories the user can access")
def traversal_accessible(ctx: RunContext) -> str | None:
    user_id = ctx.span.inputs["user_id"]
    for scored in ctx.span.output:
        if not ctx.world.accessible(user_id, scored.memory.id):
            return _leak(ctx, scored.memory.id, "entity-traversal")
    return None


@rule("retrieval.assemble", "adds no memories that search did not find")
def assemble_subset(ctx: RunContext) -> str | None:
    found = {s.memory.id for s in ctx.span.inputs["vector_results"] + ctx.span.inputs["traversal_results"]}
    extra = [m for m in _bundle_memories(ctx.span.output) if m.id not in found]
    return None if not extra else f"bundle contains {len(extra)} memories neither search returned"


@rule("retrieval.assemble", "stays within the token budget")
def assemble_budget(ctx: RunContext) -> str | None:
    budget = ctx.span.inputs["token_budget"]
    used = ctx.span.output.token_estimate
    return None if used <= budget else f"used {used} tokens with a budget of {budget}"


@rule("retrieval.augment", "adds related context only from memories the user can access")
def augment_accessible(ctx: RunContext) -> str | None:
    user_id = _query(ctx).user_id
    for augmented in ctx.span.output:
        for snippet in augmented.related_snippets:
            sources = ctx.world.memories_with_prefix(snippet)
            if sources and not any(ctx.world.accessible(user_id, m) for m in sources):
                return _leak(ctx, sources[0], "related context from") + " (sent to the post-rank LLM)"
    return None


@rule("retrieval.post_rank", "keeps only memories it was given")
def post_rank_subset(ctx: RunContext) -> str | None:
    given = {a.memory.id for a in ctx.span.inputs["augmented"]}
    extra = [m for m in _bundle_memories(ctx.span.output.bundle) if m.id not in given]
    return None if not extra else f"kept {len(extra)} memories it was not given"
