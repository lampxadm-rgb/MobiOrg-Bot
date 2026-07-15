"""
Centralized aiohttp API client helper.

Eliminates the repeated boilerplate of creating aiohttp ClientSession +
ThreadedResolver + timeout + headers + X-BOT-SECRET across all bot modules.
"""
import asyncio
import logging
from typing import Any

import aiohttp
from aiohttp.resolver import ThreadedResolver


def _build_headers(secret: str | None, org_tag: str = 'DSC') -> dict[str, str]:
    headers = {
        'User-Agent': f'{org_tag}-Discord-Bot/1.0',
        'Accept': 'application/json',
    }
    if secret:
        headers['X-BOT-SECRET'] = secret
    return headers


def _make_connector() -> aiohttp.TCPConnector:
    return aiohttp.TCPConnector(resolver=ThreadedResolver())


async def _retry_network_call(
    label: str,
    coro_factory,
    *,
    max_retries: int = 2,
    retry_delay: float = 1.0,
) -> Any:
    """Execute a network call with exponential backoff retry on network errors.

    The coro_factory is called (awaited) for each attempt. If it raises
    a network/timeout exception, the call is retried up to max_retries times.
    If it returns normally (even with an HTTP error response), the result is
    returned immediately — HTTP responses are legitimate and not retried.

    Returns the result of the coro, or None if all retries are exhausted.
    """
    total_attempts = max_retries + 1
    for attempt in range(total_attempts):
        try:
            return await coro_factory()
        except (aiohttp.ClientError, TimeoutError, OSError) as e:
            if attempt < max_retries:
                wait = retry_delay * (2 ** attempt)
                logging.warning(
                    f"⚠️ {label} network error (attempt {attempt + 1}/{total_attempts}): "
                    f"{type(e).__name__}: {e} — retrying in {wait:.1f}s"
                )
                await asyncio.sleep(wait)
            else:
                logging.error(
                    f"❌ {label} network error after {total_attempts} attempts: "
                    f"{type(e).__name__}: {e}"
                )
                return None
        except Exception as e:
            if attempt < max_retries:
                wait = retry_delay * (2 ** attempt)
                logging.warning(
                    f"⚠️ {label} error (attempt {attempt + 1}/{total_attempts}): "
                    f"{type(e).__name__}: {e} — retrying in {wait:.1f}s"
                )
                await asyncio.sleep(wait)
            else:
                logging.error(
                    f"❌ {label} error after {total_attempts} attempts: "
                    f"{type(e).__name__}: {e}"
                )
                return None
    return None


async def api_post(
    host: str,
    port: int,
    path: str,
    *,
    payload: dict | None = None,
    secret: str | None = None,
    org_tag: str = 'DSC',
    timeout_total: float = 10,
    timeout_connect: float = 5,
    timeout_read: float = 5,
    max_retries: int = 2,
    retry_delay: float = 1.0,
) -> dict[str, Any] | None:
    """POST JSON to the PHP site API. Returns parsed JSON dict or None on failure.

    On non-200 responses, returns {'status': 'error', 'message': text, 'http_status': code}
    so callers can inspect the status. Returns None only on network/timeout exceptions
    after all retries are exhausted.

    Retries up to max_retries times (default 2 → 3 total attempts) on network errors
    with exponential backoff (retry_delay, 2×retry_delay, 4×retry_delay). HTTP responses
    (even error ones) are returned immediately without retry.
    """
    url = f"http://{host}:{port}{path}"
    headers = _build_headers(secret, org_tag)
    timeout = aiohttp.ClientTimeout(total=timeout_total, connect=timeout_connect, sock_read=timeout_read)

    async def _do_post():
        connector = _make_connector()
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
            async with session.post(url, json=payload, headers=headers) as resp:
                try:
                    data = await resp.json()
                except Exception:
                    text = await resp.text()
                    data = {'status': 'error', 'message': text}
                if resp.status != 200:
                    data.setdefault('http_status', resp.status)
                return data

    return await _retry_network_call(
        f"api_post {path}", _do_post, max_retries=max_retries, retry_delay=retry_delay,
    )


async def api_get(
    host: str,
    port: int,
    path: str,
    *,
    secret: str | None = None,
    org_tag: str = 'DSC',
    timeout_total: float = 10,
    max_retries: int = 2,
    retry_delay: float = 1.0,
) -> dict[str, Any] | None:
    """GET from the PHP site API. Returns parsed JSON dict or None on failure.

    Returns the parsed JSON on HTTP 200, None on non-200 HTTP responses (logged as warning),
    and None only on network/timeout exceptions after all retries are exhausted.

    Retries up to max_retries times (default 2 → 3 total attempts) on network errors
    with exponential backoff. HTTP responses are returned/handled immediately without retry.
    """
    url = f"http://{host}:{port}{path}"
    headers = _build_headers(secret, org_tag)
    timeout = aiohttp.ClientTimeout(total=timeout_total)

    async def _do_get():
        connector = _make_connector()
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
            async with session.get(url, headers=headers) as resp:
                if resp.status == 200:
                    return await resp.json()
                else:
                    logging.warning(f"⚠️ api_get {path} HTTP {resp.status}")
                    return None

    return await _retry_network_call(
        f"api_get {path}", _do_get, max_retries=max_retries, retry_delay=retry_delay,
    )