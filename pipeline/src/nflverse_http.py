"""Download an nflverse release asset.

GitHub's release CDN sometimes answers `618 jwt:expired` when HTTP/2 reuses a
connection. A fresh HTTP/1.1 client, then a short retry, gets past that.
"""

from __future__ import annotations

import time

import httpx

ATTEMPTS = 5


def download_bytes(url: str, *, missing_ok: bool = False) -> bytes | None:
    last: BaseException | None = None
    for attempt in range(1, ATTEMPTS + 1):
        try:
            with httpx.Client(http2=False, follow_redirects=True, timeout=180) as client:
                response = client.get(
                    url,
                    headers={
                        "User-Agent": "scoutdna-pipeline",
                        "Accept": "application/octet-stream",
                    },
                )
            if response.status_code == 404 and missing_ok:
                return None
            response.raise_for_status()
            if not response.content:
                raise RuntimeError(f"empty body from {url}")
            return response.content
        except Exception as exc:
            if (
                isinstance(exc, httpx.HTTPStatusError)
                and exc.response.status_code == 404
                and missing_ok
            ):
                return None
            last = exc
            if attempt == ATTEMPTS:
                break
            time.sleep(min(2**attempt, 15))
    raise RuntimeError(f"download failed for {url}") from last
