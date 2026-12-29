"""Neo4j graph query tool for agents.

Executes read-only Cypher queries against the knowledge graph inside an
explicit Neo4j read-only session and read transaction, after lexical
comment/multi-statement rejection and keyword validation.

Usage::

    from src.agents.tools.query_graph import query_graph
    results = await query_graph(cypher="MATCH (n:Entity) RETURN n.name LIMIT 5")
"""

from __future__ import annotations

import re
from typing import Any

import neo4j
import structlog

logger = structlog.get_logger(__name__)

# Patterns that indicate write, administrative, or side-effecting operations
_WRITE_PATTERNS = re.compile(
    r"\b("
    r"CREATE|DELETE|DETACH|SET|MERGE|REMOVE|DROP|"
    r"CALL(?:\s+dbms|\s+apoc\.load)?|APOC|FOREACH|"
    r"LOAD|SHOW|GRANT|DENY|REVOKE|ALTER|START|STOP|TERMINATE"
    r")\b",
    re.IGNORECASE,
)

_MAX_CYPHER_LENGTH = 2000

# ── Module-level state (set by init_query_graph at startup) ──────

_neo4j_driver = None


def init_query_graph(neo4j_driver) -> None:
    """Wire query_graph to a live Neo4j driver.

    Called once at app startup from ``main.py`` lifespan.
    """
    global _neo4j_driver
    _neo4j_driver = neo4j_driver
    logger.info("query_graph_initialized")


def _normalize_and_validate_cypher(cypher: str) -> str:
    """Reject comments/multi-statements and return normalized Cypher for keyword checks.

    Scans outside single-quoted, double-quoted, and backtick-quoted literals so
    URLs inside string literals (e.g. ``'https://example.com'``) are not
    misclassified as ``//`` line comments, while any actual Cypher block
    comment (``/*...*/``), line comment (``//...``), or semicolon statement
    separator outside literals is rejected immediately.
    """
    out: list[str] = []
    i = 0
    n = len(cypher)

    while i < n:
        ch = cypher[i]

        # Single- or double-quoted string literal
        if ch in ("'", '"'):
            quote = ch
            i += 1
            closed = False
            while i < n:
                if cypher[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if cypher[i] == quote:
                    # Cypher also supports doubled quote escapes inside strings
                    if i + 1 < n and cypher[i + 1] == quote:
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise ValueError(
                    "Only read-only Cypher queries are allowed. Unterminated string literal."
                )
            # Replace literal contents with an empty placeholder so keywords
            # inside data values do not interfere with clause inspection.
            out.append(" '' ")
            continue

        # Backtick-quoted identifier
        if ch == "`":
            i += 1
            closed = False
            ident_chars: list[str] = []
            while i < n:
                if cypher[i] == "`":
                    if i + 1 < n and cypher[i + 1] == "`":
                        ident_chars.append("`")
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                ident_chars.append(cypher[i])
                i += 1
            if not closed:
                raise ValueError(
                    "Only read-only Cypher queries are allowed. Unterminated identifier."
                )
            out.append(" " + "".join(ident_chars) + " ")
            continue

        # Reject Cypher block comments (/* ... */) and line comments (// ...)
        if ch == "/" and i + 1 < n and cypher[i + 1] in ("*", "/"):
            raise ValueError(
                "Only read-only Cypher queries are allowed. Comments are not permitted."
            )
        if ch == "*" and i + 1 < n and cypher[i + 1] == "/":
            raise ValueError(
                "Only read-only Cypher queries are allowed. Comments are not permitted."
            )

        # Reject multi-statement queries
        if ch == ";":
            raise ValueError(
                "Only read-only Cypher queries are allowed. Multiple statements are not permitted."
            )

        out.append(ch)
        i += 1

    normalized = re.sub(r"\s+", " ", "".join(out)).strip()
    if not normalized:
        raise ValueError(
            "Only read-only Cypher queries are allowed. Query must not be empty."
        )
    return normalized


async def _execute_cypher(cypher: str) -> list[dict[str, Any]]:
    """Execute a Cypher query against the live Neo4j instance in read-only mode.

    Gracefully returns empty list when Neo4j is not wired.
    """
    if _neo4j_driver is None:
        logger.debug("query_graph_not_wired")
        return []

    async def _read_tx(tx) -> list[dict[str, Any]]:
        result = await tx.run(cypher)
        return await result.data()

    async with _neo4j_driver.session(
        default_access_mode=neo4j.READ_ACCESS,
    ) as session:
        return await session.execute_read(_read_tx)


async def query_graph(*, cypher: str) -> list[dict[str, Any]]:
    """Execute a read-only Cypher query against the knowledge graph.

    Args:
        cypher: Cypher query string. Must be read-only.

    Returns:
        List of record dicts from the query result.

    Raises:
        ValueError: If the query contains comments, multiple statements,
            or write/administrative operations.
    """
    if not cypher or len(cypher) > _MAX_CYPHER_LENGTH:
        raise ValueError(
            f"Cypher query length must be between 1 and {_MAX_CYPHER_LENGTH} characters."
        )

    normalized = _normalize_and_validate_cypher(cypher)

    if _WRITE_PATTERNS.search(normalized):
        raise ValueError(
            f"Only read-only Cypher queries are allowed. "
            f"Detected disallowed operation in: {cypher[:100]}"
        )

    logger.info("query_graph_called", cypher_len=len(cypher))
    return await _execute_cypher(cypher)


# Tool metadata for registry
TOOL_NAME = "query_graph"
TOOL_DESCRIPTION = "Execute a read-only Cypher query against the knowledge graph."
TOOL_PARAMETERS = {
    "type": "object",
    "properties": {
        "cypher": {
            "type": "string",
            "description": "Read-only Cypher query string",
        },
    },
    "required": ["cypher"],
}
