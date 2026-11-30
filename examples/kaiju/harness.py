"""Drive kaiju-memory's real retrieval pipeline with generated cases.

The real components run unchanged. Only external services are replaced by fakes:
the Anthropic client (query analysis and post-ranking) and the embedding model.
The world records ground truth (who owns what, what was shared) for the rules.
"""
from __future__ import annotations

import hashlib
import json
import math
import random
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import yaml

import kaiju_memory
from kaiju_memory.graph.backend import InMemoryBackend
from kaiju_memory.graph.store import GraphStore
from kaiju_memory.models import CertState, Entity, EntityType, Memory, MemoryKind, ScopeLevel, SearchQuery, User
from kaiju_memory.retrieval.analyzer import QueryAnalyzer
from kaiju_memory.retrieval.assembler import Assembler
from kaiju_memory.retrieval.augmenter import Augmenter
from kaiju_memory.retrieval.entity_traversal import EntityTraverser
from kaiju_memory.retrieval.pipeline import RetrievalPipeline
from kaiju_memory.retrieval.post_ranker import PostRanker
from kaiju_memory.retrieval.scorer import Scorer
from kaiju_memory.retrieval.vector_search import VectorSearcher

DOMAIN = "software_engineering"
USERS = ["Alice", "Bob", "Carol"]
ENTITIES = ["billing-api", "auth-service", "kuzu", "redis", "postgres", "fastembed"]
TOPICS = ["retries", "timeouts", "schema migrations", "caching", "rate limits", "deploy steps", "connection pooling"]
DETAILS = ["uses exponential backoff", "was changed last sprint", "breaks under load", "needs a manual step",
           "is owned by the platform team", "has a known bug", "is configured per tenant"]
KINDS = [MemoryKind.semantic] * 5 + [MemoryKind.procedural, MemoryKind.episodic, MemoryKind.working]
DIMENSIONS = 64


# --- Ground truth -------------------------------------------------------------------


@dataclass
class World:
    users: dict[UUID, str] = field(default_factory=dict)
    owners: dict[UUID, UUID] = field(default_factory=dict)
    contents: dict[UUID, str] = field(default_factory=dict)
    shared: set[tuple[UUID, UUID]] = field(default_factory=set)  # (memory_id, user_id)
    archived: set[UUID] = field(default_factory=set)
    llm_prompts: list[str] = field(default_factory=list)

    def accessible(self, user_id: UUID, memory_id: UUID) -> bool:
        return self.owners.get(memory_id) == user_id or (memory_id, user_id) in self.shared

    def is_archived(self, memory_id: UUID) -> bool:
        return memory_id in self.archived

    def user_name(self, user_id: UUID) -> str:
        return self.users.get(user_id, str(user_id))

    def owner_name(self, memory_id: UUID) -> str:
        return self.user_name(self.owners[memory_id])

    def content(self, memory_id: UUID) -> str:
        return self.contents.get(memory_id, "")

    def memories_with_prefix(self, snippet: str) -> list[UUID]:
        return [m for m, text in self.contents.items() if text.startswith(snippet)]


# --- Fakes for external services ----------------------------------------------------


def embed(text: str) -> list[float]:
    """Deterministic bag-of-words embedding, so similar texts land near each other."""
    vector = [0.0] * DIMENSIONS
    for token in text.lower().replace("'s", "").split():
        bucket = int(hashlib.sha256(token.encode()).hexdigest(), 16) % DIMENSIONS
        vector[bucket] += 1.0
    norm = math.sqrt(sum(v * v for v in vector)) or 1.0
    return [v / norm for v in vector]


class FakeEmbedder:
    async def embed_text(self, text: str) -> list[float]:
        return embed(text)


class FakeAnalyzerLLM:
    """Stands in for Claude in query analysis: finds entity names in the query text."""

    def __init__(self, rng: random.Random) -> None:
        self._rng = rng
        self.messages = self

    async def create(self, **kwargs: Any) -> Any:
        text = kwargs["messages"][0]["content"].lower()
        mentions = [name for name in ENTITIES if name in text]
        intent = self._rng.choice(["semantic", "procedural", "episodic", "mixed"])
        block = SimpleNamespace(type="tool_use", name="set_query_analysis",
                                input={"intent_kind": intent, "entity_mentions": mentions, "scope_hint": "user"})
        return SimpleNamespace(content=[block])


class FakePostRankLLM:
    """Stands in for Claude in post-ranking: keeps everything, sometimes drops one."""

    def __init__(self, rng: random.Random, world: World) -> None:
        self._rng = rng
        self._world = world
        self.messages = self

    async def create(self, **kwargs: Any) -> Any:
        prompt = kwargs["messages"][0]["content"]
        self._world.llm_prompts.append(prompt)
        count = sum(1 for line in prompt.splitlines() if line.startswith("["))
        ranked = list(range(count))
        removed = [ranked.pop(self._rng.randrange(count))] if count > 1 and self._rng.random() < 0.3 else []
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=json.dumps({"ranked": ranked, "removed": removed}))])


# --- Building the world and the pipeline --------------------------------------------


async def build_world(store: GraphStore, rng: random.Random) -> World:
    world = World()
    users = [User(name=name, role="engineer", domain=DOMAIN) for name in USERS]
    for user in users:
        await store.save_user(user)
        world.users[user.id] = user.name
    entities = {name: Entity(type=EntityType.system, name=name, domain=DOMAIN) for name in ENTITIES}
    for entity in entities.values():
        await store.save_entity(entity)

    memories: list[Memory] = []
    for user in users:
        for _ in range(10):
            memories.append(await _add_memory(store, world, rng, user, entities))
    for memory in memories:
        if rng.random() < 0.2:
            other = rng.choice([u for u in users if u.id != memory.user_id])
            await store.save_shared_with_edge(memory.id, other.id)
            world.shared.add((memory.id, other.id))
    for memory in rng.sample(memories, 4):
        source = rng.choice([m for m in memories if m.id != memory.id])
        memory.promoted_from_ids = [source.id]
        await store.save_memory(memory)
    return world


async def _add_memory(store: GraphStore, world: World, rng: random.Random, user: User, entities: dict[str, Entity]) -> Memory:
    refs = rng.sample(ENTITIES, rng.choice([1, 1, 2]))
    content = f"{user.name}'s private note: {' and '.join(refs)} {rng.choice(TOPICS)} {rng.choice(DETAILS)}"
    cert = CertState.archived if rng.random() < 0.1 else rng.choice([CertState.raw] * 3 + [CertState.silver, CertState.gold])
    memory = Memory(
        user_id=user.id, kind=rng.choice(KINDS), sub_type="note", domain=DOMAIN, content=content,
        embedding=embed(content), entity_refs=refs, confidence=0.8, cert_state=cert,
        scope_level=rng.choice([ScopeLevel.user] * 4 + [ScopeLevel.role, ScopeLevel.enterprise]),
    )
    await store.save_memory(memory)
    for name in refs:
        await store.save_edge(memory.id, entities[name].id, "REFERENCES")
    world.owners[memory.id] = user.id
    world.contents[memory.id] = content
    if cert == CertState.archived:
        world.archived.add(memory.id)
    return memory


def build_pipeline(store: GraphStore, rng: random.Random, world: World) -> RetrievalPipeline:
    config_dir = Path(kaiju_memory.__file__).parent.parent / "config"
    scorer = Scorer(yaml.safe_load((config_dir / "scoring.yaml").read_text()))
    analyzer = QueryAnalyzer(api_key="test-" + "key-not-used")
    analyzer._client = FakeAnalyzerLLM(rng)  # type: ignore[assignment]
    return RetrievalPipeline(
        store=store,
        analyzer=analyzer,
        vector_searcher=VectorSearcher(embedder=FakeEmbedder(), store=store),  # type: ignore[arg-type]
        entity_traverser=EntityTraverser(store=store),
        scorer=scorer,
        assembler=Assembler(scorer=scorer),
        augmenter=Augmenter(store=store),
        post_ranker=PostRanker(anthropic_client=FakePostRankLLM(rng, world), model="fake",  # type: ignore[arg-type]
                               min_relevance_score=0.3, enabled=True),
    )


def generate_query(rng: random.Random, world: World) -> SearchQuery:
    user_id = rng.choice(list(world.users))
    names = rng.sample(ENTITIES, rng.choice([1, 1, 2]))
    text = f"what do we know about {' and '.join(names)} {rng.choice(TOPICS)}"
    return SearchQuery(query=text, user_id=user_id, domain=DOMAIN, token_budget=rng.choice([40, 120, 2000]))


async def run(cases: int, seed: int) -> World:
    """Entry point for ``espalier check``: build a world and run ``cases`` queries."""
    rng = random.Random(seed)
    store = GraphStore(InMemoryBackend())
    world = await build_world(store, rng)
    pipeline = build_pipeline(store, rng, world)
    for _ in range(cases):
        await pipeline.retrieve(generate_query(rng, world))
    return world
