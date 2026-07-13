"""
Thin aiohttp client for the Portal Registry API.

Used by GuildRoutingManager to fetch the routing table and push per-guild config.
All calls use the X-REGISTRY-KEY header for authentication.
"""
from __future__ import annotations

import logging
from typing import Any

import aiohttp
from aiohttp.resolver import ThreadedResolver


def _build_headers(registry_key: str) -> dict[str, str]:
    return {
        'Accept': 'application/json',
        'X-REGISTRY-KEY': registry_key,
    }


def _make_connector() -> aiohttp.TCPConnector:
    return aiohttp.TCPConnector(resolver=ThreadedResolver())


async def fetch_routing(registry_url: str, registry_key: str, *, timeout_total: float = 15) -> dict[str, Any] | None:
    """GET /api/registry/routing — fetch the full routing table.

    Returns a dict keyed by guild_id (string) → {slug, site_url, bot_secret, internal_host, config}.
    Returns None on network/timeout error.
    """
    url = registry_url.rstrip('/') + '/routing'
    headers = _build_headers(registry_key)
    timeout = aiohttp.ClientTimeout(total=timeout_total)

    try:
        connector = _make_connector()
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
            async with session.get(url, headers=headers) as resp:
                if resp.status == 200:
                    return await resp.json()
                else:
                    text = await resp.text()
                    logging.error(f"❌ registry fetch_routing HTTP {resp.status}: {text[:200]}")
                    return None
    except aiohttp.ClientError as e:
        logging.error(f"❌ registry fetch_routing network error: {type(e).__name__}: {e}")
        return None
    except TimeoutError:
        logging.error(f"❌ registry fetch_routing timeout")
        return None
    except Exception as e:
        logging.error(f"❌ registry fetch_routing error: {e}")
        return None


async def fetch_org(registry_url: str, registry_key: str, guild_id: int, *, timeout_total: float = 10) -> dict[str, Any] | None:
    """GET /api/registry/org/{guild_id} — fetch a single org's routing entry.

    Returns {guild_id, slug, site_url, bot_secret, internal_host, config, status, provisioning_state}.
    Returns None on network/timeout error or 404.
    """
    url = registry_url.rstrip('/') + f'/org/{guild_id}'
    headers = _build_headers(registry_key)
    timeout = aiohttp.ClientTimeout(total=timeout_total)

    try:
        connector = _make_connector()
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
            async with session.get(url, headers=headers) as resp:
                if resp.status == 200:
                    return await resp.json()
                elif resp.status == 404:
                    logging.warning(f"⚠️ registry fetch_org: guild {guild_id} not found in registry")
                    return None
                else:
                    text = await resp.text()
                    logging.error(f"❌ registry fetch_org HTTP {resp.status}: {text[:200]}")
                    return None
    except aiohttp.ClientError as e:
        logging.error(f"❌ registry fetch_org network error: {type(e).__name__}: {e}")
        return None
    except TimeoutError:
        logging.error(f"❌ registry fetch_org timeout")
        return None
    except Exception as e:
        logging.error(f"❌ registry fetch_org error: {e}")
        return None


async def push_config(registry_url: str, registry_key: str, guild_id: int, config: dict, *, timeout_total: float = 10) -> dict[str, Any] | None:
    """POST /api/registry/org/{guild_id}/config — push per-guild config (deep-merge).

    Returns the merged config dict on success, None on failure.
    """
    url = registry_url.rstrip('/') + f'/org/{guild_id}/config'
    headers = {**_build_headers(registry_key), 'Content-Type': 'application/json'}
    timeout = aiohttp.ClientTimeout(total=timeout_total)

    try:
        connector = _make_connector()
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
            async with session.post(url, json=config, headers=headers) as resp:
                if resp.status == 200:
                    return await resp.json()
                else:
                    text = await resp.text()
                    logging.error(f"❌ registry push_config HTTP {resp.status}: {text[:200]}")
                    return None
    except aiohttp.ClientError as e:
        logging.error(f"❌ registry push_config network error: {type(e).__name__}: {e}")
        return None
    except TimeoutError:
        logging.error(f"❌ registry push_config timeout")
        return None
    except Exception as e:
        logging.error(f"❌ registry push_config error: {e}")
        return None