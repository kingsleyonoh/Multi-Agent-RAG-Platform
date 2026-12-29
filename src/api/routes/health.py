"""Health endpoint with concurrent per-service connectivity checks.

Probes PostgreSQL (+ pgvector), Neo4j, Redis, and the LLM provider
concurrently with bounded timeouts and sanitized error reporting.
Each check fails independently — a single failure degrades status but
never crashes the endpoint.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
from fastapi import APIRouter, Request
from sqlalchemy import text

from src.config import get_settings
from src.lib.sanitize import sanitize_error_message

health_router = APIRouter(prefix="/api", tags=["health"])

_PROBE_TIMEOUT_SECONDS = 5.0
_LLM_HTTP_TIMEOUT = httpx.Timeout(connect=3.0, read=5.0, write=3.0, pool=3.0)


# ── Individual probes ──────────────────────────────────────────────


async def _check_postgres(engine: Any, *, env: str = "production") -> dict[str, str]:
    """SELECT 1 + verify pgvector extension is loaded."""
    try:
        async def _probe() -> dict[str, str]:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
                row = await conn.execute(
                    text(
                        "SELECT extname FROM pg_extension WHERE extname = 'vector'"
                    )
                )
                ext = row.scalar()
                if ext is None:
                    return {
                        "status": "degraded",
                        "error": "pgvector extension not installed",
                    }
                return {"status": "ok"}

        return await asyncio.wait_for(_probe(), timeout=_PROBE_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "degraded",
            "error": sanitize_error_message(
                exc, env=env, fallback="PostgreSQL connectivity check failed."
            ),
        }


async def _check_neo4j(driver: Any, *, env: str = "production") -> dict[str, str]:
    """Verify Neo4j driver connectivity."""
    try:
        await asyncio.wait_for(
            driver.verify_connectivity(), timeout=_PROBE_TIMEOUT_SECONDS
        )
        return {"status": "ok"}
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "degraded",
            "error": sanitize_error_message(
                exc, env=env, fallback="Neo4j connectivity check failed."
            ),
        }


async def _check_redis(client: Any, *, env: str = "production") -> dict[str, str]:
    """PING the Redis server."""
    try:
        await asyncio.wait_for(client.ping(), timeout=_PROBE_TIMEOUT_SECONDS)
        return {"status": "ok"}
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "degraded",
            "error": sanitize_error_message(
                exc, env=env, fallback="Redis connectivity check failed."
            ),
        }


async def _check_llm(*, env: str = "production") -> dict[str, str]:
    """Lightweight reachability check against OpenRouter."""
    settings = get_settings()
    try:
        async with httpx.AsyncClient(
            timeout=_LLM_HTTP_TIMEOUT,
            follow_redirects=False,
        ) as client:
            resp = await client.get(
                f"{settings.OPENROUTER_BASE_URL}/models",
                headers={"Authorization": f"Bearer {settings.OPENROUTER_API_KEY}"},
            )
            if resp.status_code == 200:
                return {"status": "ok"}
            return {
                "status": "degraded",
                "error": f"LLM API returned {resp.status_code}",
            }
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "degraded",
            "error": sanitize_error_message(
                exc, env=env, fallback="LLM provider reachability check failed."
            ),
        }


# ── Route ──────────────────────────────────────────────────────────


@health_router.get("/health")
async def health_check(request: Request) -> dict[str, Any]:
    """Comprehensive health check with concurrent per-service status."""
    settings = get_settings()
    env = settings.ENV

    postgres, neo4j, redis, llm = await asyncio.gather(
        _check_postgres(request.app.state.db_engine, env=env),
        _check_neo4j(request.app.state.neo4j_driver, env=env),
        _check_redis(request.app.state.redis_client, env=env),
        _check_llm(env=env),
    )

    services = {
        "postgres": postgres,
        "neo4j": neo4j,
        "redis": redis,
        "llm": llm,
    }

    overall = (
        "ok"
        if all(s["status"] == "ok" for s in services.values())
        else "degraded"
    )

    return {
        "status": overall,
        "environment": settings.ENV,
        "version": "0.1.0",
        "services": services,
    }
