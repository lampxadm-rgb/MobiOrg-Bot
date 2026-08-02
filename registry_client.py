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


async def fetch_event_share_detail(registry_url: str, registry_key: str, share_id: int, *, timeout_total: float = 10) -> dict[str, Any] | None:
    """GET /api/registry/collab/events/{share_id} — fetch cross-org event share detail.

    Returns {share: {from_org: {id, slug, name}, status, ...}, participants: [{org: {id, slug, name}, participant_count, vehicle_list}]}
    or None on network/timeout error or 404.
    """
    url = registry_url.rstrip('/') + f'/collab/events/{share_id}'
    headers = _build_headers(registry_key)
    timeout = aiohttp.ClientTimeout(total=timeout_total)

    try:
        connector = _make_connector()
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
            async with session.get(url, headers=headers) as resp:
                if resp.status == 200:
                    return await resp.json()
                elif resp.status == 404:
                    logging.warning(f"⚠️ registry fetch_event_share_detail: share {share_id} not found")
                    return None
                else:
                    text = await resp.text()
                    logging.error(f"❌ registry fetch_event_share_detail HTTP {resp.status}: {text[:200]}")
                    return None
    except aiohttp.ClientError as e:
        logging.error(f"❌ registry fetch_event_share_detail network error: {type(e).__name__}: {e}")
        return None
    except TimeoutError:
        logging.error(f"❌ registry fetch_event_share_detail timeout")
        return None
    except Exception as e:
        logging.error(f"❌ registry fetch_event_share_detail error: {e}")
        return None


async def resolve_org_by_slug(registry_url: str, registry_key: str, slug: str, *, timeout_total: float = 10) -> dict[str, Any] | None:
    """GET /api/registry/collab/resolve/{slug} — resolve an org slug to its portal id.

    Returns {id, slug, name} or None on network/timeout error or 404.
    """
    from urllib.parse import quote
    url = registry_url.rstrip('/') + f'/collab/resolve/{quote(slug, safe="")}'
    headers = _build_headers(registry_key)
    timeout = aiohttp.ClientTimeout(total=timeout_total)

    try:
        connector = _make_connector()
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
            async with session.get(url, headers=headers) as resp:
                if resp.status == 200:
                    return await resp.json()
                elif resp.status == 404:
                    logging.warning(f"⚠️ registry resolve_org_by_slug: slug '{slug}' not found")
                    return None
                else:
                    text = await resp.text()
                    logging.error(f"❌ registry resolve_org_by_slug HTTP {resp.status}: {text[:200]}")
                    return None
    except aiohttp.ClientError as e:
        logging.error(f"❌ registry resolve_org_by_slug network error: {type(e).__name__}: {e}")
        return None
    except TimeoutError:
        logging.error(f"❌ registry resolve_org_by_slug timeout")
        return None
    except Exception as e:
        logging.error(f"❌ registry resolve_org_by_slug error: {e}")
        return None


async def fetch_starcomms_launchers(registry_url: str, registry_key: str, share_id: int, org_id: int, *, timeout_total: float = 10) -> dict[str, Any] | None:
    """GET /api/registry/collab/events/{share_id}/starcomms-launchers?org_id={org_id}.

    Fetch the Star Comms launcher URLs (one per partner squad net) for the
    given org on the given event share.  Returns {launchers: [{squad_name,
    launcher_url, net_name}]} or None on network/timeout error or 404.
    """
    url = (
        registry_url.rstrip('/')
        + f'/collab/events/{share_id}/starcomms-launchers?org_id={int(org_id)}'
    )
    headers = _build_headers(registry_key)
    timeout = aiohttp.ClientTimeout(total=timeout_total)

    try:
        connector = _make_connector()
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
            async with session.get(url, headers=headers) as resp:
                if resp.status == 200:
                    return await resp.json()
                elif resp.status == 404:
                    logging.warning(f"⚠️ registry fetch_starcomms_launchers: share {share_id} org {org_id} not found")
                    return None
                else:
                    text = await resp.text()
                    logging.error(f"❌ registry fetch_starcomms_launchers HTTP {resp.status}: {text[:200]}")
                    return None
    except aiohttp.ClientError as e:
        logging.error(f"❌ registry fetch_starcomms_launchers network error: {type(e).__name__}: {e}")
        return None
    except TimeoutError:
        logging.error(f"❌ registry fetch_starcomms_launchers timeout")
        return None
    except Exception as e:
        logging.error(f"❌ registry fetch_starcomms_launchers error: {e}")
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