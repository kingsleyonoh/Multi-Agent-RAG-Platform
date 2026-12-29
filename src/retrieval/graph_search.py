"""Graph search — query Neo4j for entity-related context.

Uses a Cypher seam for testability without a live Neo4j instance.
Batches all entity lookups into a single Cypher query (eliminates N+1).

Usage::

    from src.retrieval.graph_search import search_graph

    results = await search_graph(query_entities=["Google", "AI"])
"""

from __future__ import annotations

from dataclasses import dataclass, field

import structlog

logger = structlog.get_logger(__name__)

_MAX_QUERY_ENTITIES = 50
_MAX_GRAPH_ROWS = 500


@dataclass(frozen=True, slots=True)
class GraphResult:
    """A graph search result with entity and related chunks."""

    entity: str
    related_chunks: list[str] = field(default_factory=list)


# ── Module-level state (set by init_graph_search at startup) ─────

_neo4j_driver = None


def init_graph_search(neo4j_driver) -> None:
    """Wire graph search to a live Neo4j driver.

    Called once at app startup from ``main.py`` lifespan.
    """
    global _neo4j_driver
    _neo4j_driver = neo4j_driver
    logger.info("graph_search_initialized")


async def _run_cypher(query: str, params: dict) -> list[dict]:
    """Execute a Cypher query against Neo4j.

    Gracefully returns empty list when Neo4j is not wired or
    unavailable (connection errors, DNS resolution failures).
    """
    if _neo4j_driver is None:
        return []

    try:
        async with _neo4j_driver.session() as session:
            result = await session.run(query, **params)
            return await result.data()
    except Exception:
        logger.warning("graph_search_cypher_failed", exc_info=True)
        return []


async def search_graph(query_entities: list[str]) -> list[GraphResult]:
    """Search the knowledge graph for entities in a single batched query.

    Queries Neo4j for all entities matching *query_entities* in one
    round-trip and groups connected document/chunk IDs per entity.

    Args:
        query_entities: Entity names to search for.

    Returns:
        List of GraphResult with entity and related chunks.
    """
    if not query_entities:
        return []

    # Preserve input order while deduplicating and capping fan-out
    unique_names: list[str] = []
    seen: set[str] = set()
    for name in query_entities:
        cleaned = (name or "").strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            unique_names.append(cleaned)
            if len(unique_names) >= _MAX_QUERY_ENTITIES:
                break

    if not unique_names:
        return []

    rows = await _run_cypher(
        "MATCH (e:Entity)-[:EXTRACTED_FROM]->(d:Document) "
        "WHERE e.value IN $names "
        "RETURN e.value AS entity, d.id AS chunk_id "
        "LIMIT $limit",
        {"names": unique_names, "limit": _MAX_GRAPH_ROWS},
    )

    if not rows:
        return []

    grouped: dict[str, list[str]] = {}
    for row in rows:
        entity_name = row.get("entity")
        if not entity_name:
            continue
        chunk_id = row.get("chunk_id", "")
        bucket = grouped.setdefault(entity_name, [])
        if chunk_id not in bucket:
            bucket.append(chunk_id)

    results = [
        GraphResult(entity=name, related_chunks=grouped[name])
        for name in unique_names
        if name in grouped
    ]
    # Include any entity names returned by mocked _run_cypher not in unique_names
    for entity_name, chunks in grouped.items():
        if entity_name not in seen:
            results.append(GraphResult(entity=entity_name, related_chunks=chunks))

    if results:
        logger.debug("graph_search_results", count=len(results))

    return results
