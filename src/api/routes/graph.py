"""Graph API endpoints — entity listing and relationships.

Usage::

    from src.api.routes.graph import router
    app.include_router(router, prefix="/api/graph")
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request

import structlog

from src.api.middleware.auth import require_api_key
from src.lib.sanitize import sanitize_text

logger = structlog.get_logger(__name__)

router = APIRouter(tags=["graph"], dependencies=[Depends(require_api_key)])


# ── Neo4j helpers ────────────────────────────────────────────────────

async def _run_cypher(request: Request, query: str, params: dict | None = None) -> list[dict]:
    """Execute a Cypher query against the Neo4j driver on app.state."""
    driver = getattr(request.app.state, "neo4j_driver", None)
    if driver is None:
        return []
    try:
        async with driver.session() as session:
            result = await session.run(query, params or {})
            records = await result.data()
            return records
    except Exception as exc:
        logger.warning("neo4j_query_error", error=sanitize_text(str(exc)))
        return []


# ── Endpoints ────────────────────────────────────────────────────────

@router.get("/entities")
async def list_entities(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    entity_type: str | None = Query(default=None, max_length=64),
) -> dict:
    """List entities from the knowledge graph.

    Args:
        limit: Maximum entities to return (1-200).
        entity_type: Optional filter by entity type.

    Returns:
        Dictionary with entities list.
    """
    if entity_type:
        rows = await _run_cypher(
            request,
            "MATCH (e:Entity {type: $type}) RETURN e.value AS value, e.type AS type LIMIT $limit",
            {"type": entity_type, "limit": limit},
        )
    else:
        rows = await _run_cypher(
            request,
            "MATCH (e:Entity) RETURN e.value AS value, e.type AS type LIMIT $limit",
            {"limit": limit},
        )

    return {"entities": rows, "count": len(rows)}


@router.get("/related/{entity_id}")
async def get_related(
    request: Request,
    entity_id: str,
    limit: int = Query(default=100, ge=1, le=500),
) -> dict:
    """Get entity and its relationships.

    Args:
        entity_id: Entity value to look up.
        limit: Maximum relationships to return (1-500).

    Returns:
        Dictionary with entity info and related entities.
    """
    rows = await _run_cypher(
        request,
        "MATCH (e:Entity {value: $id})-[r]-(related) "
        "RETURN e.value AS entity, type(r) AS rel, "
        "related.value AS related_value, related.type AS related_type "
        "LIMIT $limit",
        {"id": entity_id[:256], "limit": limit},
    )

    return {
        "entity_id": entity_id,
        "relationships": rows,
        "count": len(rows),
    }
