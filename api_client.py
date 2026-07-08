"""
Centralized aiohttp API client helper.

Eliminates the repeated boilerplate of creating aiohttp ClientSession +
ThreadedResolver + timeout + headers + X-BOT-SECRET across all bot modules.
"""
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
) -> dict[str, Any] | None:
    """POST JSON to the PHP site API. Returns parsed JSON dict or None on failure.

    On non-200 responses, returns {'status': 'error', 'message': text, 'http_status': code}
    so callers can inspect the status. Returns None only on network/timeout exceptions.
    """
    url = f"http://{host}:{port}{path}"
    headers = _build_headers(secret, org_tag)
    timeout = aiohttp.ClientTimeout(total=timeout_total, connect=timeout_connect, sock_read=timeout_read)

    try:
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
    except aiohttp.ClientError as e:
        logging.error(f"❌ api_post {path} network error: {type(e).__name__}: {e}")
        return None
    except TimeoutError:
        logging.error(f"❌ api_post {path} timeout")
        return None
    except Exception as e:
        logging.error(f"❌ api_post {path} error: {e}")
        return None


async def api_get(
    host: str,
    port: int,
    path: str,
    *,
    secret: str | None = None,
    org_tag: str = 'DSC',
    timeout_total: float = 10,
) -> dict[str, Any] | None:
    """GET from the PHP site API. Returns parsed JSON dict or None on failure."""
    url = f"http://{host}:{port}{path}"
    headers = _build_headers(secret, org_tag)
    timeout = aiohttp.ClientTimeout(total=timeout_total)

    try:
        connector = _make_connector()
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
            async with session.get(url, headers=headers) as resp:
                if resp.status == 200:
                    return await resp.json()
                else:
                    logging.warning(f"⚠️ api_get {path} HTTP {resp.status}")
                    return None
    except aiohttp.ClientError as e:
        logging.error(f"❌ api_get {path} network error: {type(e).__name__}: {e}")
        return None
    except TimeoutError:
        logging.error(f"❌ api_get {path} timeout")
        return None
    except Exception as e:
        logging.error(f"❌ api_get {path} error: {e}")
        return None