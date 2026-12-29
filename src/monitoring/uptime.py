"""Uptime checker — polls a health endpoint and records bounded status history.

Usage:
    checker = UptimeChecker(url="http://localhost:8000/api/health")
    is_up = await checker.check()
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import httpx


@dataclass
class UptimeChecker:
    """Polls a health endpoint and maintains bounded history of check results."""

    url: str
    history: list[dict[str, Any]] = field(default_factory=list)
    timeout: float = 5.0
    max_history: int = 1000

    async def check(self) -> bool:
        """Perform a single health check without following redirects.

        Returns:
            True if endpoint returns 200, False otherwise.
        """
        timestamp = time.time()
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout,
                follow_redirects=False,
            ) as client:
                response = await client.get(self.url, timeout=self.timeout)
                is_healthy = response.status_code == 200
        except Exception:
            is_healthy = False

        self.history.append(
            {
                "timestamp": timestamp,
                "healthy": is_healthy,
            }
        )
        if len(self.history) > self.max_history:
            del self.history[: len(self.history) - self.max_history]
        return is_healthy
