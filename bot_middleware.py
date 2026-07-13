"""
aiohttp inbound authentication middleware for the multi-tenant bot.

Security model (3 layers):
  1. X-BOT-SECRET header → reverse-lookup guild via routing_manager.get_by_secret()
  2. REMOTE_ADDR must match the guild's internal_host (IP validation)
  3. guild_id in request body must match the guild from the secret (cross-verification)

Exempt routes (no auth):
  - GET /status  (Docker healthcheck)

Portal-exclusive routes (X-PORTAL-SECRET auth):
  - GET  /portal/status
  - POST /portal/reload-routing
"""
from __future__ import annotations

import logging

from aiohttp import web

from guild_routing import routing_manager


# Routes exempt from org auth (healthcheck)
EXEMPT_ROUTES = frozenset({'/status'})

# Routes that use portal auth (X-PORTAL-SECRET) instead of org auth
PORTAL_ROUTES = frozenset({'/portal/status', '/portal/reload-routing'})


@web.middleware
async def auth_middleware(request: web.Request, handler) -> web.StreamResponse:
    """Authenticate inbound HTTP requests and attach guild_config.

    - Exempt routes (/status): pass through without auth.
    - Portal routes (/portal/*): validate X-PORTAL-SECRET header.
    - All other routes: validate X-BOT-SECRET header → reverse-lookup guild.
      Also validates REMOTE_ADDR against the guild's internal_host (Level 1 security).
    """
    path = request.path

    # 1. Exempt routes (healthcheck)
    if path in EXEMPT_ROUTES:
        return await handler(request)

    # 2. Portal-exclusive routes
    if path in PORTAL_ROUTES or path.startswith('/portal/'):
        portal_secret = request.headers.get('X-PORTAL-SECRET', '')
        expected_portal_secret = request.app.get('portal_bot_secret', '')

        if not expected_portal_secret:
            # Portal secret not configured — deny
            return web.json_response(
                {'error': 'Portal auth not configured'},
                status=503,
            )

        if portal_secret != expected_portal_secret:
            logging.warning(f"⚠️ Portal auth failed for {path} from {request.remote}")
            return web.json_response(
                {'error': 'Invalid portal secret'},
                status=401,
            )

        # Portal auth passed — no guild_config attached (portal is cross-guild)
        request['portal_authed'] = True
        return await handler(request)

    # 3. Org routes — X-BOT-SECRET reverse-lookup
    bot_secret = request.headers.get('X-BOT-SECRET', '')
    if not bot_secret:
        return web.json_response(
            {'error': 'Missing X-BOT-SECRET header'},
            status=401,
        )

    guild_config = routing_manager.get_by_secret(bot_secret)
    if guild_config is None:
        logging.warning(f"⚠️ Unknown X-BOT-SECRET from {request.remote} for {path}")
        return web.json_response(
            {'error': 'Invalid secret'},
            status=401,
        )

    # Level 1 security: validate REMOTE_ADDR against the guild's internal_host
    # In container setup: internal_host is the container IP on dsc-net
    # In dev setup: internal_host is None → skip IP validation (loopback only)
    if guild_config.internal_host:
        remote_addr = request.remote or ''
        # Strip IPv6 zone/brackets for comparison
        remote_clean = remote_addr.split('%')[0].strip('[]')
        expected_clean = guild_config.internal_host.split('%')[0].strip('[]')

        if remote_clean != expected_clean:
            logging.error(
                f"🚫 IP validation failed for guild {guild_config.guild_id} ({guild_config.slug}): "
                f"REMOTE_ADDR={remote_clean} expected={expected_clean} path={path}"
            )
            return web.json_response(
                {'error': 'IP not authorized for this org'},
                status=403,
            )

    # Level 3 security: cross-verify guild_id in body (if present)
    # For POST requests with JSON body, check guild_id field
    if request.method == 'POST' and request.can_read_body:
        try:
            # Peek at body without consuming it — read and re-set
            body = await request.read()
            request._read_bytes = body  # Allow downstream re-read
            if body:
                import json
                try:
                    body_data = json.loads(body)
                    body_guild_id = body_data.get('guild_id')
                    if body_guild_id is not None:
                        try:
                            body_gid_int = int(body_guild_id)
                        except (TypeError, ValueError):
                            body_gid_int = None
                        if body_gid_int is not None and body_gid_int != guild_config.guild_id:
                            logging.error(
                                f"🚫 guild_id mismatch for guild {guild_config.guild_id}: "
                                f"body says {body_gid_int} path={path}"
                            )
                            return web.json_response(
                                {'error': 'guild_id does not match secret'},
                                status=403,
                            )
                except (json.JSONDecodeError, UnicodeDecodeError):
                    pass  # Not JSON body, skip cross-verification
        except Exception:
            pass  # Non-fatal — don't block on body read errors

    # Attach guild_config for downstream handlers
    request['guild_config'] = guild_config
    return await handler(request)