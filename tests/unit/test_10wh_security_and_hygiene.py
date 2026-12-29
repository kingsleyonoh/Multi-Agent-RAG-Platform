"""Offline unit regression tests for Portfolio Swarm 5 (10WH) hardening.

Covers every performance, reliability, security, and secret-hygiene fix:
1. N+1 elimination (graph search, entity extractor, entity memory) & parameterized vector search.
2. Bounded ingestion/chunking/search/chat/PDF/URL payload limits & DoS guards.
3. HTTP timeouts, redirect guards, and SSRF protection (including redirect-to-private-IP).
4. Sync I/O offloading via ``asyncio.to_thread`` in document extraction, HTML parsing,
   pipeline chunking/entity extraction, and background evaluation.
5. Fail-closed auth (empty keys, production default key rejection, previously unprotected routes),
   fail-closed CORS, security headers, rate-limit path normalization & key hashing.
6. Error/secret sanitization across HTTP responses, health probes, and structured logs.
7. Secret hygiene in ``.gitignore``, ``.dockerignore``, and ``docker-compose.prod.yml``.
8. Jinja2 SSTI sandboxing, bounded math evaluation, and read-only Cypher hardening.
"""

from __future__ import annotations

import io
import json
import os
import socket
import time
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import neo4j
import pytest
import respx
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from jinja2.exceptions import SecurityError

PROJECT_ROOT = Path(__file__).resolve().parents[2]


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 1. N+1 Elimination & Parameterized Vector Search
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class TestNPlusOneAndVectorSearch:
    """Verify batched graph queries/upserts and parameterized vector SQL."""

    @pytest.mark.asyncio
    async def test_graph_search_batches_multiple_entities_in_single_query(self):
        """search_graph executes ONE Cypher query for N entities instead of N+1."""
        from src.retrieval.graph_search import search_graph

        mock_cypher = AsyncMock(
            return_value=[
                {"entity": "Google", "chunk_id": "doc-1"},
                {"entity": "Microsoft", "chunk_id": "doc-2"},
                {"entity": "Google", "chunk_id": "doc-3"},
            ]
        )
        with patch("src.retrieval.graph_search._run_cypher", mock_cypher):
            results = await search_graph(
                query_entities=["Google", "Microsoft", "Google", "OpenAI"]
            )

        assert mock_cypher.await_count == 1
        query_arg, params_arg = mock_cypher.await_args.args
        assert "IN $names" in query_arg
        assert "LIMIT $limit" in query_arg
        assert params_arg["names"] == ["Google", "Microsoft", "OpenAI"]
        assert len(results) == 2
        assert results[0].entity == "Google"
        assert results[0].related_chunks == ["doc-1", "doc-3"]
        assert results[1].entity == "Microsoft"
        assert results[1].related_chunks == ["doc-2"]

    @pytest.mark.asyncio
    async def test_entity_extractor_upsert_uses_single_batched_unwind(self):
        """upsert_entities deduplicates and uses a single UNWIND query instead of N+1."""
        from src.ingestion import entity_extractor

        entities = [
            entity_extractor.ExtractedEntity(type="organization", value="Google"),
            entity_extractor.ExtractedEntity(type="organization", value="Microsoft"),
            entity_extractor.ExtractedEntity(type="organization", value="Google"),  # dup
        ]
        mock_cypher = AsyncMock()
        orig_driver = entity_extractor._neo4j_driver
        entity_extractor._neo4j_driver = MagicMock()
        try:
            with patch("src.ingestion.entity_extractor._run_cypher", mock_cypher):
                await entity_extractor.upsert_entities(entities, document_id="doc-123")
        finally:
            entity_extractor._neo4j_driver = orig_driver

        assert mock_cypher.await_count == 1
        cypher, params = mock_cypher.await_args.args
        assert "UNWIND $entities" in cypher
        assert len(params["entities"]) == 2
        assert params["doc_id"] == "doc-123"

    @pytest.mark.asyncio
    async def test_entity_memory_store_uses_single_batched_unwind(self):
        """EntityMemory._store_entities executes one UNWIND statement instead of N+1."""
        from src.memory.entity import Entity, EntityMemory

        mock_session = AsyncMock()
        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_session)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        mock_driver = MagicMock()
        mock_driver.session.return_value = mock_ctx

        em = EntityMemory(neo4j_driver=mock_driver)
        await em._store_entities([
            Entity(type="organization", value="Google"),
            Entity(type="organization", value="OpenAI"),
        ])

        assert mock_session.run.await_count == 1
        query_arg = mock_session.run.await_args.args[0]
        assert "UNWIND $entities" in query_arg

    @pytest.mark.asyncio
    async def test_vector_search_parameterizes_embedding_and_rejects_non_finite(self):
        """vector_search rejects NaN/Inf embeddings and uses bound parameters."""
        from src.retrieval.vector_search import search

        mock_session = AsyncMock()
        mock_result = MagicMock()
        mock_result.all.return_value = []
        mock_session.execute = AsyncMock(return_value=mock_result)

        with pytest.raises(ValueError, match="finite"):
            await search(query_embedding=[0.1, float("nan")], session=mock_session)

        with pytest.raises(ValueError, match="non-empty"):
            await search(query_embedding=[], session=mock_session)

        await search(
            query_embedding=[0.1, 0.2, 0.3],
            session=mock_session,
            top_k=9999,
            threshold=0.7,
        )
        stmt = mock_session.execute.await_args.args[0]
        compiled = stmt.compile()
        sql_text = str(compiled)
        # Bound parameters must be used rather than string-interpolated vector literals
        assert ":embedding_" in sql_text
        assert "[0.1, 0.2, 0.3]" not in sql_text
        assert "[0.1,0.2,0.3]" not in sql_text
        assert compiled.params.get("param_1") == 100 or 100 in compiled.params.values()


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 2. Bounded Ingestion / Chunking / Search / Chat / PDF / Embedder
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class TestBoundedPayloadsAndChunker:
    """Verify payload caps, chunker edge cases, and batching."""

    def test_chunker_rejects_overlap_gte_chunk_size(self):
        """overlap >= chunk_size must raise ValueError instead of crashing or looping."""
        from src.ingestion.chunker import chunk_text

        with pytest.raises(ValueError, match="overlap"):
            chunk_text("hello world", chunk_size=10, overlap=10)

        with pytest.raises(ValueError, match="overlap"):
            chunk_text("hello world", chunk_size=10, overlap=20)

    def test_chunker_recursively_splits_oversized_segment(self):
        """Long continuous text without paragraph breaks is bounded by chunk_size."""
        from src.ingestion.chunker import chunk_text

        giant = "A" * 500
        chunks = chunk_text(giant, chunk_size=100, overlap=10)
        assert len(chunks) >= 5
        assert all(len(c.content) <= 100 for c in chunks)

    def test_chunker_enforces_max_chunks(self):
        """Exceeding max_chunks raises TOO_MANY_CHUNKS."""
        from src.ingestion.chunker import chunk_text

        with pytest.raises(ValueError, match="TOO_MANY_CHUNKS"):
            chunk_text("word " * 500, chunk_size=20, overlap=0, max_chunks=5)

    @pytest.mark.asyncio
    async def test_pipeline_rejects_oversized_document(self):
        """ingest_document rejects content larger than MAX_DOCUMENT_CHARS."""
        from src.ingestion.pipeline import ingest_document

        settings = MagicMock(
            CHUNK_SIZE=512,
            CHUNK_OVERLAP=50,
            MAX_DOCUMENT_CHARS=100,
            MAX_CHUNKS_PER_DOCUMENT=100,
        )
        with pytest.raises(ValueError, match="DOCUMENT_TOO_LARGE"):
            await ingest_document(
                title="Big",
                source="upload",
                content="x" * 101,
                metadata={},
                session=AsyncMock(),
                settings=settings,
            )

    @pytest.mark.asyncio
    async def test_upload_document_returns_413_when_exceeding_max_bytes(self):
        """POST /api/documents streams upload and aborts with 413 when oversized."""
        from src.api.dependencies import get_db_session, get_settings_dep
        from src.api.middleware.auth import require_api_key
        from src.api.middleware.errors import register_error_handlers
        from src.api.routes.documents import router as documents_router

        app = FastAPI()
        register_error_handlers(app, env="production")
        app.include_router(documents_router)

        small_settings = MagicMock(
            MAX_UPLOAD_BYTES=1024,
            MAX_PDF_PAGES=10,
            ENV="production",
        )
        app.dependency_overrides[get_db_session] = lambda: AsyncMock()
        app.dependency_overrides[get_settings_dep] = lambda: small_settings
        app.dependency_overrides[require_api_key] = lambda: {
            "api_key": "k",
            "user_id": "u",
        }

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await client.post(
                "/api/documents",
                files={"file": ("big.txt", b"a" * 2048, "text/plain")},
            )

        assert resp.status_code == 413
        assert resp.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"

    @pytest.mark.asyncio
    async def test_search_and_chat_reject_oversized_queries(self):
        """SearchRequest and ChatRequest reject empty or oversized queries with 422."""
        from src.api.dependencies import (
            get_cost_tracker,
            get_db_session,
            get_semantic_cache,
        )
        from src.api.middleware.auth import require_api_key
        from src.api.routes.chat import router as chat_router
        from src.api.routes.search import router as search_router

        app = FastAPI()
        app.include_router(search_router)
        app.include_router(chat_router)
        app.dependency_overrides[get_db_session] = lambda: AsyncMock()
        app.dependency_overrides[require_api_key] = lambda: {
            "api_key": "k",
            "user_id": "u",
        }
        app.dependency_overrides[get_cost_tracker] = lambda: AsyncMock()
        app.dependency_overrides[get_semantic_cache] = lambda: None

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            r_empty = await client.post("/api/search", json={"query": ""})
            r_big_search = await client.post("/api/search", json={"query": "x" * 4001})
            r_big_chat = await client.post("/api/chat/sync", json={"query": "x" * 8001})
            r_many_meta = await client.post(
                "/api/search",
                json={"query": "hello", "metadata": {f"k{i}": i for i in range(51)}},
            )
            r_huge_meta = await client.post(
                "/api/search",
                json={"query": "hello", "metadata": {"blob": "a" * (17 * 1024)}},
            )

        assert r_empty.status_code == 422
        assert r_big_search.status_code == 422
        assert r_big_chat.status_code == 422
        assert r_many_meta.status_code == 422
        assert r_huge_meta.status_code == 422

    @pytest.mark.asyncio
    async def test_embed_texts_batches_large_inputs_and_does_not_retry_4xx(self):
        """embed_texts splits into batches and fails fast on 400 without retrying."""
        from src.ingestion.embedder import embed_texts

        with respx.mock as mock_router:
            route = mock_router.post("https://openrouter.test/api/v1/embeddings").mock(
                side_effect=[
                    httpx.Response(
                        200,
                        json={
                            "data": [
                                {"index": 0, "embedding": [0.1]},
                                {"index": 1, "embedding": [0.2]},
                            ]
                        },
                    ),
                    httpx.Response(
                        200,
                        json={"data": [{"index": 0, "embedding": [0.3]}]},
                    ),
                ]
            )
            vectors = await embed_texts(
                texts=["a", "b", "c"],
                base_url="https://openrouter.test/api/v1",
                api_key="sk-test",
                model="m",
                batch_size=2,
            )
            assert len(vectors) == 3
            assert route.call_count == 2

        with respx.mock as mock_router:
            route_400 = mock_router.post("https://openrouter.test/api/v1/embeddings").mock(
                return_value=httpx.Response(400, json={"error": "bad request"})
            )
            with pytest.raises(RuntimeError, match="400"):
                await embed_texts(
                    texts=["a"],
                    base_url="https://openrouter.test/api/v1",
                    api_key="sk-test",
                    model="m",
                )
            assert route_400.call_count == 1

    def test_pdf_extractor_rejects_oversized_bytes(self):
        """pdf.extract rejects payloads exceeding max_bytes before opening."""
        from src.ingestion.extractors.pdf import extract

        with pytest.raises(ValueError, match="DOCUMENT_TOO_LARGE"):
            extract(b"%PDF-1.4" + b"0" * 2048, max_bytes=1024)


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 3. SSRF Protection, Redirect Guards & HTTP Timeouts
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class TestUrlExtractorSSRFAndRedirects:
    """Verify SSRF validation, redirect hop caps, and response size caps."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "bad_url",
        [
            "file:///etc/passwd",
            "ftp://example.com/file.txt",
            "http://127.0.0.1:8000/api/health",
            "http://localhost/admin",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/secret",
            "http://192.168.1.1/router",
            "http://[::1]:8000/",
            "http://postgres:5432/",
            "http://user:pass@example.com/private",
            "http://metadata.google.internal/computeMetadata/v1/",
            "http://100.64.0.1/cgnat",
            "http://100.100.100.200/latest/meta-data/",
            "http://[64:ff9b::127.0.0.1]/nat64-loopback",
            "http://[64:ff9b:1::127.0.0.1]/nat64-local",
            "http://[::ffff:127.0.0.1]/mapped-loopback",
            "http://[::ffff:100.100.100.200]/mapped-cgnat",
            "http://[2002:7f00:0001::1]/sixtofour-loopback",
            "http://[2001:0000:4136:e378:8000:63bf:3fff:fdd2]/teredo",
        ],
    )
    async def test_blocks_unsafe_and_internal_urls(self, bad_url: str):
        from src.ingestion.extractors.url import extract

        with pytest.raises(ValueError):
            await extract(bad_url)

    @pytest.mark.asyncio
    async def test_dns_resolution_failure_fails_closed(self):
        """DNS gaierror or empty resolution list must fail closed (never pass)."""
        from src.ingestion.extractors.url import extract, validate_public_url

        with patch(
            "src.ingestion.extractors.url.asyncio.get_running_loop",
        ) as mock_loop_getter:
            mock_loop = MagicMock()
            mock_loop.getaddrinfo = AsyncMock(side_effect=socket.gaierror("NXDOMAIN"))
            mock_loop_getter.return_value = mock_loop
            with pytest.raises(ValueError, match="DNS resolution failed"):
                await validate_public_url("https://nonexistent.invalid/page")

        with patch(
            "src.ingestion.extractors.url._resolve_host_ips",
            new_callable=AsyncMock,
            return_value=[],
        ):
            with pytest.raises(ValueError, match="no IP addresses"):
                await extract("https://empty-dns.example.com/page")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "resolved_ips",
        [
            ["100.64.0.1"],
            ["100.100.100.200"],
            ["64:ff9b::127.0.0.1"],
            ["93.184.216.34", "127.0.0.1"],
        ],
    )
    async def test_blocks_hostname_resolving_to_non_global_or_mixed_ips(
        self, resolved_ips: list[str]
    ):
        from src.ingestion.extractors.url import validate_public_url

        with patch(
            "src.ingestion.extractors.url._resolve_host_ips",
            new_callable=AsyncMock,
            return_value=resolved_ips,
        ):
            with pytest.raises(ValueError, match="blocked non-public IP"):
                await validate_public_url("https://rebind.example.com/secret")

    @pytest.mark.asyncio
    async def test_pins_validated_ip_and_preserves_host_and_tls_sni(self):
        """extract connects to the pinned IP while preserving Host header and TLS SNI."""
        from src.ingestion.extractors.url import extract

        with patch(
            "src.ingestion.extractors.url._resolve_host_ips",
            new_callable=AsyncMock,
            return_value=["93.184.216.34"],
        ), respx.mock as mock_router:
            route = mock_router.get("https://93.184.216.34/docs?v=1").mock(
                return_value=httpx.Response(
                    200,
                    text="<html><body><p>Pinned content</p></body></html>",
                )
            )
            text = await extract("https://public.example.com/docs?v=1")

        assert text == "Pinned content"
        assert route.call_count == 1
        req = route.calls[0].request
        assert req.url.host == "93.184.216.34"
        assert req.headers["host"] == "public.example.com"
        assert req.extensions.get("sni_hostname") == b"public.example.com"

    @pytest.mark.asyncio
    async def test_blocks_redirect_to_private_ip(self):
        """Public URL redirecting to 169.254.169.254 must be blocked."""
        from src.ingestion.extractors.url import extract

        with patch(
            "src.ingestion.extractors.url._resolve_host_ips",
            new_callable=AsyncMock,
            return_value=["93.184.216.34"],
        ), respx.mock as mock_router:
            mock_router.get("https://93.184.216.34/start").mock(
                return_value=httpx.Response(
                    302,
                    headers={"Location": "http://169.254.169.254/latest/meta-data/"},
                )
            )
            with pytest.raises(ValueError, match="Blocked non-public IP"):
                await extract("https://public.example.com/start")

    @pytest.mark.asyncio
    async def test_blocks_excessive_redirects(self):
        """Redirect chains longer than max_redirects are rejected."""
        from src.ingestion.extractors.url import extract

        with patch(
            "src.ingestion.extractors.url._resolve_host_ips",
            new_callable=AsyncMock,
            return_value=["93.184.216.34"],
        ), respx.mock as mock_router:
            mock_router.get("https://93.184.216.34/loop").mock(
                return_value=httpx.Response(
                    302,
                    headers={"Location": "https://public.example.com/loop"},
                )
            )
            with pytest.raises(ValueError, match="Too many redirects"):
                await extract("https://public.example.com/loop", max_redirects=2)

    @pytest.mark.asyncio
    async def test_blocks_oversized_url_response(self):
        """Responses larger than max_bytes are aborted with DOCUMENT_TOO_LARGE."""
        from src.ingestion.extractors.url import extract

        with patch(
            "src.ingestion.extractors.url._resolve_host_ips",
            new_callable=AsyncMock,
            return_value=["93.184.216.34"],
        ), respx.mock as mock_router:
            mock_router.get("https://93.184.216.34/huge").mock(
                return_value=httpx.Response(200, text="<html>" + ("A" * 2048) + "</html>")
            )
            with pytest.raises(ValueError, match="DOCUMENT_TOO_LARGE"):
                await extract("https://public.example.com/huge", max_bytes=512)


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 4. Sync I/O Offloading off Event Loop
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class TestAsyncOffloading:
    """Verify blocking extraction and parsing run via asyncio.to_thread."""

    @pytest.mark.asyncio
    async def test_document_extract_uses_to_thread(self):
        from src.api.routes.documents import _extract_content

        with patch("src.api.routes.documents.asyncio.to_thread", new_callable=AsyncMock) as mock_thread:
            mock_thread.return_value = "extracted text"
            result = await _extract_content(b"hello world", "note.txt")

        assert result == "extracted text"
        assert mock_thread.await_count == 1

    @pytest.mark.asyncio
    async def test_url_extractor_parses_html_in_thread(self):
        from src.ingestion.extractors.url import extract

        with patch(
            "src.ingestion.extractors.url._resolve_host_ips",
            new_callable=AsyncMock,
            return_value=["93.184.216.34"],
        ), patch(
            "src.ingestion.extractors.url.asyncio.to_thread",
            new_callable=AsyncMock,
            return_value="Clean text",
        ) as mock_thread, respx.mock as mock_router:
            mock_router.get("https://93.184.216.34/article").mock(
                return_value=httpx.Response(200, text="<html><body><p>Clean text</p></body></html>")
            )
            result = await extract("https://public.example.com/article")

        assert result == "Clean text"
        assert mock_thread.await_count == 1


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 5. Fail-Closed Auth, CORS, Security Headers & Rate Limit
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class TestFailClosedAuthAndCORS:
    """Verify fail-closed authentication, CORS, and security headers."""

    @pytest.mark.asyncio
    async def test_auth_fails_closed_when_api_keys_empty(self, monkeypatch):
        from src.api.middleware.auth import require_api_key
        from src.config import get_settings
        from fastapi import Depends

        app = FastAPI()

        @app.get("/secret")
        async def secret(_auth: dict = Depends(require_api_key)):
            return {"ok": True}

        monkeypatch.setenv("API_KEYS", " ,  ")
        get_settings.cache_clear()
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                resp = await client.get("/secret", headers={"X-API-Key": "anything"})
            assert resp.status_code == 503
            assert resp.json()["detail"]["error"]["code"] == "AUTH_MISCONFIGURED"
        finally:
            monkeypatch.setenv("API_KEYS", "dev-key-1")
            get_settings.cache_clear()

    @pytest.mark.asyncio
    async def test_auth_rejects_default_dev_key_in_production(self, monkeypatch):
        from src.api.middleware.auth import require_api_key
        from src.config import get_settings
        from fastapi import Depends

        app = FastAPI()

        @app.get("/secret")
        async def secret(_auth: dict = Depends(require_api_key)):
            return {"ok": True}

        monkeypatch.setenv("ENV", "production")
        monkeypatch.setenv("API_KEYS", "dev-key-1")
        get_settings.cache_clear()
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                resp = await client.get("/secret", headers={"X-API-Key": "dev-key-1"})
            assert resp.status_code == 503
            assert resp.json()["detail"]["error"]["code"] == "AUTH_MISCONFIGURED"
        finally:
            monkeypatch.delenv("ENV", raising=False)
            monkeypatch.setenv("API_KEYS", "dev-key-1")
            get_settings.cache_clear()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "method,path",
        [
            ("GET", "/api/conversations?user_id=u1"),
            ("GET", "/api/graph/entities"),
            ("GET", "/api/prompts"),
            ("GET", "/api/metrics/cost"),
            ("GET", "/api/metrics/quality"),
            ("GET", "/api/cache/stats"),
        ],
    )
    async def test_previously_unprotected_routes_require_api_key(
        self, method: str, path: str
    ):
        """All non-health API routers must reject unauthenticated requests with 401."""
        from src.main import create_app

        app = create_app()
        mock_redis = AsyncMock()
        mock_redis.incr = AsyncMock(return_value=1)
        mock_redis.ttl = AsyncMock(return_value=60)
        mock_redis.expire = AsyncMock(return_value=True)

        with patch("src.api.middleware.rate_limit._get_redis_client", return_value=mock_redis):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                resp = await client.request(method, path)

        assert resp.status_code == 401
        assert resp.json()["error"]["code"] == "MISSING_API_KEY"

    def test_cors_fail_closed_defaults_and_rejects_wildcard_in_production(self):
        from src.config import Settings

        base = {
            "DATABASE_URL": "postgresql+asyncpg://u:p@localhost:5433/db",
            "NEO4J_URI": "bolt://localhost:7687",
            "REDIS_URL": "redis://localhost:6380",
            "OPENROUTER_API_KEY": "sk-or-v1-test",
        }
        default_s = Settings(**base)
        assert default_s.get_cors_origins() == []

        with pytest.raises(ValueError, match="production"):
            Settings(**base, ENV="production", CORS_ORIGINS="*").get_cors_origins()

        with pytest.raises(ValueError, match="CORS_ALLOW_CREDENTIALS"):
            Settings(
                **base,
                ENV="development",
                CORS_ORIGINS="*",
                CORS_ALLOW_CREDENTIALS=True,
            ).get_cors_origins()

        valid = Settings(
            **base,
            ENV="production",
            CORS_ORIGINS="https://app.example.com, https://admin.example.com/",
        )
        assert valid.get_cors_origins() == [
            "https://app.example.com",
            "https://admin.example.com",
        ]

    @pytest.mark.asyncio
    async def test_security_headers_attached_to_responses(self):
        from src.main import create_app

        app = create_app()
        mock_conn = AsyncMock()
        mock_conn.execute = AsyncMock(
            return_value=MagicMock(scalar=MagicMock(return_value="vector"))
        )
        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_conn)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        app.state.db_engine = MagicMock()
        app.state.db_engine.connect = MagicMock(return_value=mock_ctx)
        app.state.neo4j_driver = MagicMock()
        app.state.neo4j_driver.verify_connectivity = AsyncMock()
        app.state.redis_client = MagicMock()
        app.state.redis_client.ping = AsyncMock(return_value=True)

        mock_resp = MagicMock(status_code=200)
        with patch("src.api.routes.health.httpx.AsyncClient") as mock_httpx:
            inst = AsyncMock()
            inst.get = AsyncMock(return_value=mock_resp)
            inst.__aenter__ = AsyncMock(return_value=inst)
            inst.__aexit__ = AsyncMock(return_value=False)
            mock_httpx.return_value = inst

            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                resp = await client.get("/api/health")

        assert resp.headers.get("x-content-type-options") == "nosniff"
        assert resp.headers.get("x-frame-options") == "DENY"
        assert resp.headers.get("referrer-policy") == "no-referrer"
        assert resp.headers.get("cache-control") == "no-store"

    @pytest.mark.asyncio
    async def test_auth_handles_non_ascii_api_key_without_type_error(self):
        """Non-ASCII X-API-Key header returns 403 INVALID_API_KEY instead of 500 TypeError."""
        from fastapi import Depends
        from src.api.middleware.auth import is_valid_api_key, require_api_key

        app = FastAPI()

        @app.get("/secret")
        async def secret(_auth: dict = Depends(require_api_key)):
            return {"ok": True}

        # Direct helper check with non-ASCII str
        assert is_valid_api_key("caf\xe9") is False

        # HTTP check with raw latin-1 header bytes (Starlette decodes headers as latin-1 -> "café")
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await client.get(
                "/secret",
                headers=[(b"x-api-key", "caf\xe9".encode("latin-1"))],
            )

        assert resp.status_code == 403
        assert resp.json()["detail"]["error"]["code"] == "INVALID_API_KEY"

    @pytest.mark.asyncio
    async def test_rate_limit_normalizes_dynamic_path_ids_and_hashes_api_key(self, monkeypatch):
        """Distinct document UUIDs share the same normalized rate-limit bucket."""
        from src.api.middleware.rate_limit import RateLimitMiddleware
        from src.config import get_settings

        app = FastAPI()
        app.add_middleware(RateLimitMiddleware)

        @app.delete("/api/documents/{doc_id}")
        async def del_doc(doc_id: str):
            return {"deleted": doc_id}

        keys_used: list[str] = []
        mock_redis = AsyncMock()

        async def _incr(key: str):
            keys_used.append(key)
            return len(keys_used)

        mock_redis.incr = AsyncMock(side_effect=_incr)
        mock_redis.ttl = AsyncMock(return_value=60)
        mock_redis.expire = AsyncMock(return_value=True)

        monkeypatch.setenv("API_KEYS", "super-secret-api-key")
        get_settings.cache_clear()
        try:
            with patch("src.api.middleware.rate_limit._get_redis_client", return_value=mock_redis):
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test"
                ) as client:
                    await client.delete(
                        f"/api/documents/{uuid.uuid4()}",
                        headers={"X-API-Key": "super-secret-api-key"},
                    )
                    await client.delete(
                        f"/api/documents/{uuid.uuid4()}",
                        headers={"X-API-Key": "super-secret-api-key"},
                    )
        finally:
            monkeypatch.setenv("API_KEYS", "dev-key-1")
            get_settings.cache_clear()

        assert len(keys_used) == 2
        assert keys_used[0] == keys_used[1]
        assert keys_used[0].startswith("ratelimit:key:")
        assert "super-secret-api-key" not in keys_used[0]
        assert "DELETE:/api/documents/:id" in keys_used[0]

    @pytest.mark.asyncio
    async def test_rate_limit_buckets_unauthenticated_fake_api_keys_by_ip(self):
        """Random/invalid X-API-Key values must bucket by client IP, not create per-key buckets."""
        from src.api.middleware.rate_limit import RateLimitMiddleware

        app = FastAPI()
        app.add_middleware(RateLimitMiddleware)

        @app.get("/api/documents")
        async def list_docs():
            return {"items": []}

        keys_used: list[str] = []
        mock_redis = AsyncMock()

        async def _incr(key: str):
            keys_used.append(key)
            return len(keys_used)

        mock_redis.incr = AsyncMock(side_effect=_incr)
        mock_redis.ttl = AsyncMock(return_value=60)
        mock_redis.expire = AsyncMock(return_value=True)

        with patch("src.api.middleware.rate_limit._get_redis_client", return_value=mock_redis):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                await client.get("/api/documents", headers={"X-API-Key": "fake-attacker-key-1"})
                await client.get("/api/documents", headers={"X-API-Key": "fake-attacker-key-2"})

        assert len(keys_used) == 2
        assert keys_used[0] == keys_used[1]
        assert keys_used[0].startswith("ratelimit:ip:")


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 6. Secret & Error Sanitization
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class TestSecretAndErrorSanitization:
    """Verify credentials and secrets are scrubbed from errors, health, and logs."""

    def test_sanitize_text_scrubs_urls_tokens_and_keys(self):
        from src.lib.sanitize import _sanitize_value, sanitize_text

        raw = (
            "Failed connecting to postgresql+asyncpg://admin:SuperSecret99@db.internal:5432/prod "
            "and postgresql+psycopg2://user:pa@ss@db2.internal:5432/prod "
            "with Authorization: Bearer eyJhbGciOi.payload.sig and sk-or-v1-abcdef123456 "
            "and redis://:RedisPass123@cache:6379/0 "
            'and payload {"api_key": "json-secret-token", "password": "json-pass"}'
        )
        cleaned = sanitize_text(raw)
        assert "SuperSecret99" not in cleaned
        assert "pa@ss" not in cleaned
        assert "eyJhbGciOi" not in cleaned
        assert "sk-or-v1-abcdef123456" not in cleaned
        assert "RedisPass123" not in cleaned
        assert "json-secret-token" not in cleaned
        assert "json-pass" not in cleaned
        assert "postgresql+asyncpg://***:***@" in cleaned
        assert "postgresql+psycopg2://***:***@db2.internal:5432/prod" in cleaned
        assert "redis://***:***@" in cleaned
        assert '"api_key": "[REDACTED]"' in cleaned

        # Deeply nested structures past max recursion depth must not leak raw secrets
        deep: dict = {"secret_leaf": "postgresql+psycopg2://u:DeepPass@host/db"}
        for _ in range(10):
            deep = {"nested": deep}
        scrubbed = _sanitize_value(deep)
        assert "DeepPass" not in json.dumps(scrubbed)

    def test_logger_scrubs_sensitive_fields_and_secrets(self):
        from src.lib.logger import get_logger, setup_logging

        sio = io.StringIO()
        setup_logging(json_output=True, log_level="INFO", _output=sio)
        log = get_logger("test.sanitize")
        log.info(
            "upstream_error",
            api_key="sk-or-v1-secret-value",
            detail="Failed postgres://user:MyDbPass!@host:5432/db",
        )
        sio.seek(0)
        entry = json.loads(sio.readline())
        assert entry["api_key"] == "[REDACTED]"
        assert "MyDbPass!" not in entry["detail"]

    @pytest.mark.asyncio
    async def test_health_endpoint_sanitizes_db_credentials_in_errors(self, monkeypatch):
        from src.api.routes.health import health_router
        from src.config import get_settings

        app = FastAPI()
        app.include_router(health_router)

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(
            side_effect=RuntimeError(
                "Connection failed: postgresql+asyncpg://raguser:TopSecretPass!@db:5432/rag"
            )
        )
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        app.state.db_engine = MagicMock()
        app.state.db_engine.connect = MagicMock(return_value=mock_ctx)
        app.state.neo4j_driver = MagicMock()
        app.state.neo4j_driver.verify_connectivity = AsyncMock()
        app.state.redis_client = MagicMock()
        app.state.redis_client.ping = AsyncMock(return_value=True)

        monkeypatch.setenv("ENV", "production")
        get_settings.cache_clear()
        try:
            mock_resp = MagicMock(status_code=200)
            with patch("src.api.routes.health.httpx.AsyncClient") as mock_httpx:
                inst = AsyncMock()
                inst.get = AsyncMock(return_value=mock_resp)
                inst.__aenter__ = AsyncMock(return_value=inst)
                inst.__aexit__ = AsyncMock(return_value=False)
                mock_httpx.return_value = inst

                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test"
                ) as client:
                    resp = await client.get("/api/health")

            body = resp.json()
            assert body["status"] == "degraded"
            assert "TopSecretPass!" not in json.dumps(body)
        finally:
            monkeypatch.delenv("ENV", raising=False)
            get_settings.cache_clear()


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 7. Template Sandboxing, Math DoS, Cypher Hardening & Uptime Bounds
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class TestToolAndTemplateHardening:
    """Verify SSTI sandboxing, calculate DoS bounds, Cypher read-only, uptime cap."""

    def test_prompt_registry_blocks_jinja2_ssti(self):
        from src.prompts.registry import PromptRegistry

        reg = PromptRegistry()
        p = reg.create(
            name="evil",
            template="{{ ''.__class__.__mro__[1].__subclasses__() }}",
        )
        with pytest.raises(SecurityError):
            reg.render(p["id"], {})

    @pytest.mark.asyncio
    async def test_calculate_blocks_exponentiation_dos_and_deep_ast(self):
        from src.agents.tools.calculate import calculate

        with pytest.raises(ValueError, match="exponent"):
            await calculate(expression="9 ** 999")

        # Chained exponentiation DoS PoCs must fail immediately (< 50ms)
        for chained_expr in [
            "((10**100)**10)**10",
            "(((((10**100)**10)**10)**10)**10)**10",
            "(10**100)**-10",
            "0.0001 ** -100",
        ]:
            start = time.perf_counter()
            with pytest.raises(ValueError, match="exponent|bounds"):
                await calculate(expression=chained_expr)
            elapsed_ms = (time.perf_counter() - start) * 1000
            assert elapsed_ms < 50, f"{chained_expr} took {elapsed_ms:.1f}ms"

        # Chained multiplication DoS must also be rejected immediately
        with pytest.raises(ValueError, match="multiplication|bounds"):
            await calculate(expression="(10**100) * (10**100) * (10**100) * (10**100)")

        # Left shift must remain disallowed
        with pytest.raises(ValueError, match="Unsafe operator"):
            await calculate(expression="1 << 10000")

        with pytest.raises(ValueError, match="complexity"):
            await calculate(expression=" + ".join(["1"] * 40))

        with pytest.raises(ValueError, match="Arithmetic error"):
            await calculate(expression="1 / 0")

    @pytest.mark.asyncio
    async def test_query_graph_blocks_call_and_load_csv(self):
        from src.agents.tools import query_graph as qg

        for dangerous in [
            "CALL dbms.components()",
            "CALL apoc.load.json('http://169.254.169.254/') YIELD value RETURN value",
            "LOAD CSV FROM 'http://169.254.169.254/latest/meta-data/' AS row RETURN row",
            "LOAD/*bypass*/CSV FROM 'http://169.254.169.254/' AS row RETURN row",
            "MATCH (n) // line comment\n DELETE n",
            "SHOW DATABASES",
            "GRANT ALL ON DBMS TO attacker",
            "DENY READ ON GRAPH * TO reader",
            "REVOKE ALL ON DBMS FROM reader",
            "ALTER DATABASE neo4j SET ACCESS READ WRITE",
            "START DATABASE neo4j",
            "STOP DATABASE neo4j",
            "TERMINATE TRANSACTION 'neo4j-tx-1'",
            "DROP INDEX foo",
            "MATCH (n) FOREACH (x IN [1] | SET n.p = x)",
            "MATCH (n) RETURN n; DELETE n",
        ]:
            with pytest.raises(ValueError, match="read-only"):
                await qg.query_graph(cypher=dangerous)

        # String literal containing 'https://' must NOT be rejected as a '//' comment,
        # and execution must use Neo4j READ_ACCESS + session.execute_read().
        mock_result = AsyncMock()
        mock_result.data = AsyncMock(return_value=[{"title": "Doc"}])
        mock_tx = AsyncMock()
        mock_tx.run = AsyncMock(return_value=mock_result)

        async def _exec_read(fn):
            return await fn(mock_tx)

        mock_session = AsyncMock()
        mock_session.execute_read = AsyncMock(side_effect=_exec_read)
        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_session)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)

        mock_driver = MagicMock()
        mock_driver.session = MagicMock(return_value=mock_ctx)

        orig_driver = qg._neo4j_driver
        qg._neo4j_driver = mock_driver
        try:
            rows = await qg.query_graph(
                cypher="MATCH (d:Document {url: 'https://example.com/a'}) RETURN d.title LIMIT 5"
            )
        finally:
            qg._neo4j_driver = orig_driver

        assert rows == [{"title": "Doc"}]
        mock_driver.session.assert_called_once_with(
            default_access_mode=neo4j.READ_ACCESS
        )
        assert mock_session.execute_read.await_count == 1

    @pytest.mark.asyncio
    async def test_uptime_checker_bounds_history_and_disables_redirects(self):
        from src.monitoring.uptime import UptimeChecker

        checker = UptimeChecker(url="http://localhost:8000/api/health", max_history=3)
        mock_resp = MagicMock(status_code=200)
        with patch("httpx.AsyncClient") as MockClient:
            inst = AsyncMock()
            inst.get = AsyncMock(return_value=mock_resp)
            inst.__aenter__ = AsyncMock(return_value=inst)
            inst.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = inst

            for _ in range(5):
                await checker.check()

            _, kwargs = MockClient.call_args
            assert kwargs.get("follow_redirects") is False

        assert len(checker.history) == 3


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 8. Secret Hygiene (.gitignore, .dockerignore, docker-compose.prod.yml)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class TestSecretHygieneFiles:
    """Verify .gitignore, .dockerignore, and docker-compose.prod.yml hardening."""

    @pytest.mark.parametrize("filename", [".gitignore", ".dockerignore"])
    def test_ignore_files_cover_required_secret_patterns(self, filename: str):
        content = (PROJECT_ROOT / filename).read_text(encoding="utf-8")
        for required in [".env*", "**/credentials.json", "**/*.key", "**/*.pem"]:
            assert required in content, f"{filename} missing pattern {required}"

    def test_docker_compose_prod_has_no_hardcoded_postgres_password(self):
        content = (PROJECT_ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8")
        assert "R4gPl4tf0rm_Pr0d_2026!" not in content
        assert "${POSTGRES_PASSWORD" in content
        assert "pg_isready -U ${POSTGRES_USER:-raguser} -d ${POSTGRES_DB:-ragplatform}" in content
