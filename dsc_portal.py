import os
import asyncio
import logging
import logging.handlers
import gzip
import shutil
import signal

import discord
from dotenv import load_dotenv
from aiohttp import web

import api_client

load_dotenv()

def namer(name):
    return name + ".gz"

def rotator(source, dest):
    with open(source, "rb") as f_in:
        with gzip.open(dest, "wb") as f_out:
            shutil.copyfileobj(f_in, f_out)
    os.remove(source)

def setup_logging():
    log_file = os.getenv('LOG_FILE')
    if not log_file:
        print("LOG_FILE not defined in .env, logging to console only.")
        logging.basicConfig(level=logging.INFO)
        return

    # Ensure directory exists
    log_dir = os.path.dirname(log_file)
    if log_dir and not os.path.exists(log_dir):
        try:
            os.makedirs(log_dir)
        except OSError as e:
            print(f"Could not create log directory: {e}")
            return

    logger = logging.getLogger()
    logger.setLevel(logging.INFO)

    # Console handler
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s'))
    logger.addHandler(console_handler)

    # File handler with rotation
    file_handler = logging.handlers.TimedRotatingFileHandler(
        log_file, when='midnight', interval=1, backupCount=30
    )
    file_handler.namer = namer
    file_handler.rotator = rotator
    file_handler.setFormatter(logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s'))
    logger.addHandler(file_handler)
    
    logging.info("Logging setup complete.")

setup_logging()

# Import multi-tenant modules
import events
import collab_events
import test
import presences
from guild_routing import routing_manager
from guild_config import GuildConfig, build_config_from_api_response
from bot_middleware import auth_middleware
import registry_client

# ── Environment variables ──────────────────────────────────────────────
TOKEN = os.getenv('DISCORD_TOKEN')
BOT_HOST = os.getenv('BOT_HOST', '127.0.0.1')
try:
    BOT_PORT = int(os.getenv('BOT_PORT', '8081'))
except (TypeError, ValueError):
    BOT_PORT = 8081

# Registry API configuration (multi-tenant)
REGISTRY_URL = os.getenv('REGISTRY_URL', '').rstrip('/')
REGISTRY_API_KEY = os.getenv('REGISTRY_API_KEY', '')
APP_ENV = os.getenv('APP_ENV', 'production')

# Portal→Bot auth (for /portal/* endpoints)
PORTAL_BOT_SECRET = os.getenv('PORTAL_BOT_SECRET', '')

# Dev fallback: legacy single-org env vars (used only when routing is disabled —
# i.e. APP_ENV=development, or REGISTRY_URL not set)
_LEGACY_PORTAL_HOST = os.getenv('PORTAL_HOST', '127.0.0.1')
try:
    _LEGACY_PORTAL_PORT = int(os.getenv('PORTAL_PORT', '81'))
except (TypeError, ValueError):
    _LEGACY_PORTAL_PORT = 81
_LEGACY_REGISTER_SECRET = os.getenv('REGISTER_SECRET', '')
_LEGACY_ORG_TAG = os.getenv('ORG_TAG', 'DSC')

# Dev single-guild identity: the portal registration slug of the dev org
# (e.g. bdp = orgs.id=11). Used ONLY for the collab self-filter
# (resolve_org_by_slug in collab_events.py) so the dev org is excluded
# from the participant list of its own shared events. NB: this is DISTINCT
# from ORG_SLUG (Star Citizen identity, e.g. 'porci' in html/.env) —
# DEV_ORG_SLUG matches the org row registered in the portal.
# Same var name as html/.env for consistency.
_DEV_ORG_SLUG = os.getenv('DEV_ORG_SLUG', '').strip()


def routing_enabled() -> bool:
    """Whether multi-tenant routing (fetch + periodic refresh of the portal
    routing table) is active.

    Gate: APP_ENV == 'production' (case-insensitive). In APP_ENV=development
    the bot runs in legacy single-guild mode: it never fetches the routing
    table nor starts the routing refresh task, even if REGISTRY_URL is set.
    This lets the dev bot keep REGISTRY_URL/REGISTRY_API_KEY for the collab
    (event sharing) pull without entering multi-tenant mode (which would
    try to configure every org guild and produce errors on guilds the dev
    bot doesn't manage).
    """
    return APP_ENV.strip().lower() == 'production'

# Routing refresh interval (seconds)
ROUTING_REFRESH_INTERVAL = int(os.getenv('ROUTING_REFRESH_INTERVAL', '300'))  # 5 min default

# Abilita gli intents necessari per leggere i membri
intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.message_content = True
intents.voice_states = True

client = discord.Client(intents=intents)

# Inizializza il monitoraggio presenze
presence_monitor = presences.setup(client)

events.bot_instance = client


# ── Multi-tenant helper: get guild config from guild_id ────────────────

def get_guild_config(guild_id: int) -> GuildConfig | None:
    """Look up GuildConfig for a Discord guild_id. Returns None if guild is not managed."""
    return routing_manager.get(guild_id)


# ── Routing table management ───────────────────────────────────────────

async def refresh_routing():
    """Refresh the routing table from the portal registry.

    Disabled in APP_ENV=development (legacy single-guild mode). Only called
    in production via the routing refresh task or on reconnect; guarded
    here as a defense-in-depth in case it's invoked manually in dev.
    """
    if not routing_enabled():
        logging.info("ℹ️ routing disabled (APP_ENV=development) — legacy single-org mode")
        return
    if REGISTRY_URL and REGISTRY_API_KEY:
        await routing_manager.refresh(REGISTRY_URL, REGISTRY_API_KEY)
    else:
        logging.warning("⚠️ REGISTRY_URL/REGISTRY_API_KEY not set — no routing table to refresh")


async def routing_refresh_task():
    """Background task: periodically refresh the routing table."""
    await client.wait_until_ready()
    while not client.is_closed():
        await asyncio.sleep(ROUTING_REFRESH_INTERVAL)
        try:
            await refresh_routing()
            # After a successful refresh, retry role sync for guilds that
            # haven't been synced yet (e.g. their container was down at startup).
            unsynced = routing_manager.get_unsynced_guilds()
            if unsynced:
                logging.info(f"🔄 {len(unsynced)} unsynced guild(s) detected — retrying role sync...")
                for gc in unsynced:
                    guild = client.get_guild(gc.guild_id)
                    if guild is not None:
                        client.loop.create_task(sync_all_roles(gc, guild))
                    else:
                        logging.warning(f"⚠️ Cannot sync guild {gc.guild_id} — guild not found in Discord client")
        except Exception as e:
            logging.error(f"Error in routing refresh task: {e}")


async def init_routing_table():
    """Initialize the routing table at startup.

    Production: fetch from registry API (APP_ENV=production).
    Dev fallback: if routing is disabled (APP_ENV=development) or REGISTRY_URL
    is not set, build a single-entry table from legacy env vars by fetching
    /api/bot/config from the legacy portal.
    """
    if routing_enabled() and REGISTRY_URL and REGISTRY_API_KEY:
        logging.info(f"↻ Fetching routing table from registry: {REGISTRY_URL}")
        count = await routing_manager.refresh(REGISTRY_URL, REGISTRY_API_KEY)
        if count == 0:
            logging.warning("⚠️ Routing table is empty — no active orgs registered in portal")
        return count
    else:
        # Dev fallback: build a single-entry routing table from legacy env vars
        if routing_enabled():
            logging.warning("⚠️ REGISTRY_URL not set — using legacy single-org mode (dev fallback)")
        else:
            logging.warning("⚠️ APP_ENV=development — using legacy single-org mode (dev fallback)")
            logging.warning("   REGISTRY_URL (if set) is used for collab event sharing only, not routing")
        logging.warning(f"   Legacy portal: {_LEGACY_PORTAL_HOST}:{_LEGACY_PORTAL_PORT}")

        # Fetch config from the legacy portal to build a GuildConfig
        data = await api_client.api_get(
            _LEGACY_PORTAL_HOST, _LEGACY_PORTAL_PORT, '/api/bot/config',
            secret=_LEGACY_REGISTER_SECRET, org_tag=_LEGACY_ORG_TAG, timeout_total=10,
        )

        config = {}
        if data:
            config = build_config_from_api_response(data)
        else:
            logging.error("❌ Failed to fetch config from legacy portal in dev fallback")

        # In dev fallback, always use the legacy host/port for API calls.
        # The public site_url is only for DM messages (password links etc.) —
        # store it separately in config['site_url'] for gc.site_url (used in DMs),
        # but the API calls use portal_host_internal/portal_port_internal which derive
        # from site_url. So we set site_url to the LOCAL endpoint here.
        public_site_url = str(data.get('site_url', '')) if data else ''
        site_url = f"http://{_LEGACY_PORTAL_HOST}:{_LEGACY_PORTAL_PORT}"
        # Keep public_site_url for DM messages (gc.site_url is used in !registrami DMs)
        if public_site_url:
            config['_public_site_url'] = public_site_url

        # Use the first guild the bot is in (or 0 if none yet)
        guild_id = 0
        if client.guilds:
            guild_id = client.guilds[0].id

        # DEV_ORG_SLUG is the portal registration slug (e.g. bdp = orgs.id=11),
        # used by collab_events._resolve_self_org_id() to filter self out of
        # shared-event participant lists. Falls back to 'dev' when unset.
        dev_slug = _DEV_ORG_SLUG or 'dev'
        gc = GuildConfig(
            guild_id=guild_id,
            slug=dev_slug,
            site_url=site_url,
            bot_secret=_LEGACY_REGISTER_SECRET,
            internal_host=None,  # Dev: no IP validation
            config=config,
        )
        routing_manager._guilds[gc.guild_id] = gc
        if gc.bot_secret:
            routing_manager._secret_index[gc.bot_secret] = gc

        logging.info(f"✅ Dev fallback: single guild configured (guild_id={guild_id}, slug={dev_slug})")
        return 1


# ── Member/Role sync functions (per-guild) ─────────────────────────────

async def lock_user_on_site(guild_config: GuildConfig, discord_id: int, reason: str = "removed"):
    """Invia richiesta al sito per bloccare un utente e terminare la sua sessione"""
    payload = {
        'discord_id': discord_id,
        'reason': reason
    }

    data = await api_client.api_post(
        guild_config.portal_host_internal, guild_config.portal_port_internal, '/api/bot/user',
        payload=payload, secret=guild_config.bot_secret, org_tag=guild_config.org_tag,
        timeout_total=10, timeout_connect=5, timeout_read=5,
    )

    if data is None:
        logging.error(f"❌ [{guild_config.slug}] Errore comunicazione con sito per blocco utente {discord_id}: network/timeout")
        return False
    if data.get('locked'):
        logging.info(f"✅ [{guild_config.slug}] Utente {discord_id} bloccato sul sito: {reason}")
        return True
    if data.get('http_status') and data.get('http_status') != 200:
        logging.warning(f"⚠️ [{guild_config.slug}] Errore blocco utente {discord_id}: HTTP {data.get('http_status')}")
    return True


async def sync_user_on_site(guild_config: GuildConfig, member: discord.Member):
    """Sincronizza i ruoli Discord di un utente sul sito"""
    roles = []
    for role in member.roles:
        if role.name == '@everyone':
            continue
        roles.append({'id': role.id, 'name': role.name})

    # Owner Bypass
    if member.id == member.guild.owner_id:
        roles.append({'id': 'DISCORD_OWNER', 'name': 'Discord Owner'})

    payload = {
        'discord_id': member.id,
        'name': member.name,
        'display_name': member.display_name,
        'nick': member.nick,
        'roles': roles
    }

    data = await api_client.api_post(
        guild_config.portal_host_internal, guild_config.portal_port_internal, '/api/bot/user',
        payload=payload, secret=guild_config.bot_secret, org_tag=guild_config.org_tag,
        timeout_total=10, timeout_connect=5, timeout_read=5,
    )

    if data is None:
        logging.error(f"❌ [{guild_config.slug}] Errore comunicazione con sito per sincronizzazione ruoli {member.id}: network/timeout")
        return False
    if data.get('updated'):
        logging.info(f"✅ [{guild_config.slug}] Ruoli sincronizzati per {member.name} ({member.id}): {len(roles)} ruoli")
    elif data.get('http_status') and data.get('http_status') != 200:
        logging.warning(f"⚠️ [{guild_config.slug}] Errore sincronizzazione ruoli {member.id}: HTTP {data.get('http_status')}")
    return True


async def sync_all_roles(guild_config: GuildConfig, guild: discord.Guild):
    """Sincronizza tutti i ruoli del server con il database"""
    # Raccogli tutti i ruoli tranne @everyone e i ruoli gestiti da integrazioni
    roles_data = []
    for role in guild.roles:
        if role.name == '@everyone':
            continue
        if role.managed:
            continue
        roles_data.append({
            'id': str(role.id),
            'name': role.name
        })

    payload = {'roles': roles_data}

    data = await api_client.api_post(
        guild_config.portal_host_internal, guild_config.portal_port_internal, '/api/bot/sync-roles',
        payload=payload, secret=guild_config.bot_secret, org_tag=guild_config.org_tag,
        timeout_total=10, timeout_connect=5, timeout_read=5,
    )

    if data is None:
        logging.error(f"❌ [{guild_config.slug}] Errore comunicazione con sito per sincronizzazione ruoli: network/timeout")
        routing_manager.mark_sync_failed(guild_config.guild_id)
        return False
    if data.get('http_status') and data.get('http_status') != 200:
        logging.warning(f"⚠️ [{guild_config.slug}] Errore sincronizzazione ruoli {guild.name}: HTTP {data.get('http_status')}")
        routing_manager.mark_sync_failed(guild_config.guild_id)
        return False
    logging.info(f"✅ [{guild_config.slug}] Ruoli sincronizzati per {guild.name}: {data.get('message', '')}")
    routing_manager.mark_synced(guild_config.guild_id)
    return True


# ── HTTP Server ────────────────────────────────────────────────────────

async def get_members(guild_config: GuildConfig):
    """Recupera e normalizza la lista dei membri dal guild specificato in guild_config."""
    if not client.is_ready():
        return []

    guild = client.get_guild(guild_config.guild_id)
    if guild is None:
        return []

    members = []
    try:
        async for member in guild.fetch_members(limit=None):
            if member.bot:
                continue
            members.append({
                'id': member.id,
                'name': member.name,
                'display_name': member.display_name,
                'nick': member.nick,
                'discriminator': member.discriminator,
                'bot': member.bot,
                'is_owner': member.id == member.guild.owner_id,
                'is_admin': member.guild_permissions.administrator,
                'roles': [{'id': role.id, 'name': role.name} for role in member.roles if role.name != '@everyone'],
            })
    except Exception:
        for member in guild.members:
            if member.bot:
                continue
            members.append({
                'id': member.id,
                'name': member.name,
                'display_name': member.display_name,
                'nick': member.nick,
                'discriminator': member.discriminator,
                'bot': member.bot,
                'is_owner': member.id == member.guild.owner_id,
                'is_admin': member.guild_permissions.administrator,
                'roles': [{'id': role.id, 'name': role.name} for role in member.roles if role.name != '@everyone'],
            })

    return members


async def start_webserver():
    app = web.Application(middlewares=[auth_middleware])

    # Store portal secret for portal-exclusive endpoints
    app['portal_bot_secret'] = PORTAL_BOT_SECRET

    # ── Healthcheck (no auth, exempt in middleware) ──
    async def status_handler(request):
        guild_count = len(routing_manager)
        return web.json_response({
            'status': 'ok',
            'guilds': guild_count,
            'ready': client.is_ready(),
        })

    # ── Portal-exclusive endpoints (X-PORTAL-SECRET auth) ──
    async def portal_status_handler(request):
        # IMPORTANT: iterate over client.guilds (the guilds the bot is
        # actually a member of on Discord), NOT routing_manager.all_guilds()
        # (which is the full portal registry — it contains every registered
        # org even if the bot was never invited or was kicked). Using the
        # routing table here caused the portal to always report "Bot online"
        # for every org regardless of actual Discord membership. We enrich
        # each real guild with its routing metadata (slug, site_url) when
        # available.
        guilds_list = []
        if client.is_ready():
            for guild in client.guilds:
                gc = routing_manager.get(guild.id)
                if gc is not None:
                    guilds_list.append({
                        'guild_id': str(gc.guild_id),
                        'slug': gc.slug,
                        'site_url': gc.site_url,
                    })
                else:
                    # Bot is in this guild but it's not (yet) in the routing
                    # table — still report it as present so the portal can
                    # show "online" (the routing entry will catch up on the
                    # next refresh).
                    guilds_list.append({
                        'guild_id': str(guild.id),
                        'slug': '',
                        'site_url': '',
                    })
        return web.json_response({
            'status': 'ok',
            'guilds': guilds_list,
            'ready': client.is_ready(),
        })

    async def portal_reload_routing_handler(request):
        try:
            await refresh_routing()
            return web.json_response({'success': True, 'guilds': len(routing_manager)})
        except Exception as e:
            return web.json_response({'success': False, 'error': str(e)}, status=500)

    # ── Members endpoints (org auth via middleware) ──
    async def members_handler(request):
        guild_config: GuildConfig = request['guild_config']
        members = await get_members(guild_config)
        return web.json_response(members)

    async def member_handler(request):
        guild_config: GuildConfig = request['guild_config']
        user_id = request.match_info.get('user_id')
        try:
            uid = int(user_id)
        except ValueError:
            return web.json_response({'error': 'Invalid ID format'}, status=400)

        if not client.is_ready():
            return web.json_response({'error': 'Bot not ready'}, status=503)

        guild = client.get_guild(guild_config.guild_id)
        if not guild:
            return web.json_response({'error': 'Guild not found'}, status=404)

        member = guild.get_member(uid)
        if not member:
            try:
                member = await guild.fetch_member(uid)
            except discord.NotFound:
                return web.json_response({'error': 'Member not found'}, status=404)
            except discord.HTTPException:
                return web.json_response({'error': 'Discord API error'}, status=500)

        filtered_roles = []
        for role in member.roles:
            if role.name == '@everyone': continue
            if role.managed: continue
            filtered_roles.append({'id': str(role.id), 'name': role.name})

        data = {
            'id': str(member.id),
            'name': member.name,
            'display_name': member.display_name,
            'nick': member.nick,
            'discriminator': member.discriminator,
            'bot': member.bot,
            'roles': filtered_roles,
            'joined_at': member.joined_at.isoformat() if member.joined_at else None,
            'avatar_url': str(member.display_avatar.url) if member.display_avatar else None,
            'is_owner': member.id == guild.owner_id,
            'is_admin': member.guild_permissions.administrator
        }
        return web.json_response(data)

    # ── Portal-authed members endpoints (X-PORTAL-SECRET, no IP check) ──
    # The portal app (172.18.0.1 on dsc-net) uses these to verify a Discord
    # user's owner/admin status before granting org_admin privileges. They take
    # the guild_id as a path param and resolve the GuildConfig from it directly
    # (instead of reverse-looking up the secret via the middleware).
    async def portal_members_handler(request):
        guild_id = request.match_info.get('guild_id')
        try:
            gid = int(guild_id)
        except (TypeError, ValueError):
            return web.json_response({'error': 'Invalid guild ID format'}, status=400)

        guild_config = routing_manager.get(gid)
        if guild_config is None:
            return web.json_response({'error': 'Guild not found'}, status=404)

        members = await get_members(guild_config)
        return web.json_response(members)

    async def portal_member_handler(request):
        guild_id = request.match_info.get('guild_id')
        user_id = request.match_info.get('user_id')
        try:
            gid = int(guild_id)
            uid = int(user_id)
        except (TypeError, ValueError):
            return web.json_response({'error': 'Invalid ID format'}, status=400)

        guild_config = routing_manager.get(gid)
        if guild_config is None:
            return web.json_response({'error': 'Guild not found'}, status=404)

        if not client.is_ready():
            return web.json_response({'error': 'Bot not ready'}, status=503)

        guild = client.get_guild(guild_config.guild_id)
        if not guild:
            return web.json_response({'error': 'Guild not found'}, status=404)

        member = guild.get_member(uid)
        if not member:
            try:
                member = await guild.fetch_member(uid)
            except discord.NotFound:
                return web.json_response({'error': 'Member not found'}, status=404)
            except discord.HTTPException:
                return web.json_response({'error': 'Discord API error'}, status=500)

        filtered_roles = []
        for role in member.roles:
            if role.name == '@everyone': continue
            if role.managed: continue
            filtered_roles.append({'id': str(role.id), 'name': role.name})

        data = {
            'id': str(member.id),
            'name': member.name,
            'display_name': member.display_name,
            'nick': member.nick,
            'discriminator': member.discriminator,
            'bot': member.bot,
            'roles': filtered_roles,
            'joined_at': member.joined_at.isoformat() if member.joined_at else None,
            'avatar_url': str(member.display_avatar.url) if member.display_avatar else None,
            'is_owner': member.id == guild.owner_id,
            'is_admin': member.guild_permissions.administrator
        }
        return web.json_response(data)

    # Register routes
    app.add_routes([web.get('/status', status_handler)])
    app.add_routes([web.get('/portal/status', portal_status_handler)])
    app.add_routes([web.post('/portal/reload-routing', portal_reload_routing_handler)])
    app.add_routes([web.get('/portal/members/{guild_id}', portal_members_handler)])
    app.add_routes([web.get('/portal/members/{guild_id}/{user_id}', portal_member_handler)])
    app.add_routes([web.get('/members', members_handler)])
    app.add_routes([web.get('/members/{user_id}', member_handler)])

    # Event routes (auth via middleware, guild_config attached)
    app.router.add_post('/create-event', events.create_scheduled_event)
    app.router.add_post('/edit-event', events.edit_scheduled_event)
    app.router.add_post('/refresh-event', events.refresh_event)
    app.router.add_post('/delete-event', events.delete_event)
    app.router.add_get('/channels', events.get_channels)

    runner = web.AppRunner(app)
    await runner.setup()

    site = None
    try:
        site = web.TCPSite(runner, BOT_HOST, BOT_PORT)
        await site.start()
        logging.info(f'✅ Web server running on http://{BOT_HOST}:{BOT_PORT}')
    except OSError as e:
        logging.error(f'❌ Error starting webserver on {BOT_HOST}:{BOT_PORT}: {e}')

    if site is None:
        logging.error('❌ Cannot start the webserver.')


# ── Discord Event Handlers ─────────────────────────────────────────────

# Variabile globale per tracciare se il setup iniziale è stato fatto
_initial_setup_done = False

@client.event
async def on_ready():
    global _initial_setup_done
    logging.info(f'collegato come {client.user}')

    if not _initial_setup_done:
        # 1. Fetch routing table from portal registry
        try:
            logging.info("↻ Initializing routing table...")
            await init_routing_table()
        except Exception as e:
            logging.error(f"Failed to initialize routing table: {e}")

        # 2. For each guild the bot is in, verify routing entry exists
        for guild in client.guilds:
            gc = routing_manager.get(guild.id)
            if gc is None:
                # Guild not in routing table — try to fetch it individually
                logging.warning(f"⚠️ Guild {guild.id} ({guild.name}) not in routing table — attempting single fetch...")
                if REGISTRY_URL and REGISTRY_API_KEY:
                    found = await routing_manager.fetch_single(REGISTRY_URL, REGISTRY_API_KEY, guild.id)
                    if not found:
                        logging.warning(f"⚠️ Guild {guild.id} ({guild.name}) not registered in portal — skipping")
                        continue
                else:
                    logging.warning(f"⚠️ No registry configured — skipping guild {guild.id}")
                    continue

            # Sync roles for this guild
            gc = routing_manager.get(guild.id)
            if gc:
                client.loop.create_task(sync_all_roles(gc, guild))

        # 3. Setup events (persistent views + cleanup task)
        try:
            events.setup(client)
            logging.info("✅ Eventi configurati")
        except Exception as e:
            logging.error(f"Errore setup eventi: {e}")

        # 3b. Start collab event field sync task (prod only: needs registry)
        try:
            collab_events.setup_collab_field_task(client)
        except Exception as e:
            logging.error(f"Errore setup collab field task: {e}")

        # 4. Start presence monitoring
        try:
            presence_monitor.start()
            logging.info("✅ Monitoraggio presenze avviato")
        except Exception as e:
            logging.error(f"❌ Errore avvio monitoraggio presenze: {e}")

        # 5. Start webserver
        try:
            client.loop.create_task(start_webserver())
        except Exception as e:
            logging.error(f'⚠️ Errore avvio webserver: {e}. Il bot continuerà senza webserver.')

        # 6. Start routing refresh background task
        # Disabled in APP_ENV=development (legacy single-guild mode): the
        # routing table is built once from legacy env vars and never refreshed,
        # so the dev bot won't attempt to configure other orgs' guilds.
        if routing_enabled() and REGISTRY_URL and REGISTRY_API_KEY:
            client.loop.create_task(routing_refresh_task())
            logging.info(f"✅ Routing refresh task started (every {ROUTING_REFRESH_INTERVAL}s)")
        elif not routing_enabled():
            logging.info("ℹ️ Routing refresh task disabled (APP_ENV=development)")

        _initial_setup_done = True
        logging.info("🚀 Setup iniziale completato")
    else:
        logging.info("🔄 Reconnected. Refreshing routing table...")
        try:
            await refresh_routing()
        except Exception as e:
            logging.error(f"Error refreshing routing on reconnect: {e}")


@client.event
async def on_guild_join(guild: discord.Guild):
    """Event: bot added to a new guild — fetch routing from registry."""
    logging.info(f"🆕 Joined guild {guild.id} ({guild.name})")
    if REGISTRY_URL and REGISTRY_API_KEY:
        found = await routing_manager.fetch_single(REGISTRY_URL, REGISTRY_API_KEY, guild.id)
        if found:
            gc = routing_manager.get(guild.id)
            if gc:
                logging.info(f"✅ Guild {guild.id} registered in portal as '{gc.slug}'")
                await sync_all_roles(gc, guild)
        else:
            logging.warning(f"⚠️ Guild {guild.id} ({guild.name}) not registered in portal yet")
    else:
        logging.warning("⚠️ No registry configured — cannot fetch routing for new guild")


@client.event
async def on_guild_remove(guild: discord.Guild):
    """Event: bot removed from a guild — remove from routing table."""
    logging.info(f"👋 Removed from guild {guild.id} ({guild.name})")
    routing_manager.remove(guild.id)


@client.event
async def on_member_remove(member: discord.Member):
    """Evento: un membro lascia il server o viene kickato"""
    gc = get_guild_config(member.guild.id)
    if gc is None:
        return  # Guild not managed
    logging.info(f"👋 [{gc.slug}] {member.name} ({member.id}) ha lasciato il server {member.guild.name}")
    await lock_user_on_site(gc, member.id, "left_server")


@client.event
async def on_member_ban(guild: discord.Guild, user: discord.User):
    """Evento: un utente viene bannato dal server"""
    gc = get_guild_config(guild.id)
    if gc is None:
        return  # Guild not managed
    logging.info(f"🔨 [{gc.slug}] {user.name} ({user.id}) è stato bannato da {guild.name}")
    await lock_user_on_site(gc, user.id, "banned")


@client.event
async def on_member_update(before: discord.Member, after: discord.Member):
    """Evento: un membro viene aggiornato (cambio ruoli, nickname, ecc.)"""
    gc = get_guild_config(after.guild.id)
    if gc is None:
        return  # Guild not managed

    roles_changed = before.roles != after.roles
    nick_changed = before.nick != after.nick

    if roles_changed or nick_changed:
        logging.info(f"🔄 [{gc.slug}] Sincronizzazione ruoli per {after.name} ({after.id})")
        await sync_user_on_site(gc, after)


@client.event
async def on_guild_role_create(role: discord.Role):
    """Evento: un ruolo viene creato"""
    gc = get_guild_config(role.guild.id)
    if gc is None:
        return
    logging.info(f"🆕 [{gc.slug}] Ruolo creato: {role.name} ({role.id})")
    await sync_all_roles(gc, role.guild)


@client.event
async def on_guild_role_delete(role: discord.Role):
    """Evento: un ruolo viene eliminato"""
    gc = get_guild_config(role.guild.id)
    if gc is None:
        return
    logging.info(f"🗑️ [{gc.slug}] Ruolo eliminato: {role.name} ({role.id})")
    await sync_all_roles(gc, role.guild)


@client.event
async def on_guild_role_update(before: discord.Role, after: discord.Role):
    """Evento: un ruolo viene aggiornato"""
    gc = get_guild_config(after.guild.id)
    if gc is None:
        return
    if before.name != after.name:
        logging.info(f"✏️ [{gc.slug}] Ruolo rinominato: {before.name} -> {after.name} ({after.id})")
        await sync_all_roles(gc, after.guild)


@client.event
async def on_message(message: discord.Message):
    # Ignora messaggi del bot
    if message.author.bot:
        return

    content = (message.content or '').strip()

    # Get per-guild config
    gc = None
    if message.guild:
        gc = get_guild_config(message.guild.id)
    if gc is None and message.guild is not None:
        return  # Guild not managed — ignore commands

    # Test & diagnostic commands (per-guild)
    await test.handle_test_commands(message, client, gc)

    # Comando semplice: !registrami
    if content.lower().startswith('!registrami') or content.lower().startswith('/registrami'):
        member = message.author
        if message.guild is None:
            try:
                await message.reply("❌ Questo comando va eseguito all'interno del server, non in DM.")
            except Exception:
                pass
            return

        guild_member = message.guild.get_member(member.id)
        if guild_member is None:
            try:
                guild_member = await message.guild.fetch_member(member.id)
            except Exception:
                guild_member = None

        # ID del ruolo di verifica — from per-guild config (no API call needed)
        VERIF_ROLE_ID = gc.verification_role_id

        roles = []
        has_verified = False
        if guild_member:
            for role in guild_member.roles:
                if role.name != '@everyone':
                    roles.append({'id': role.id, 'name': role.name})
                if VERIF_ROLE_ID and str(role.id) == VERIF_ROLE_ID:
                    has_verified = True

        is_owner = message.guild.owner_id == member.id
        is_admin = bool(guild_member and guild_member.guild_permissions.administrator)

        if is_owner:
            has_verified = True
            roles.append({'id': 'DISCORD_OWNER', 'name': 'Discord Owner'})

        if not has_verified and not is_owner and not is_admin:
            try:
                await message.reply(f"❌ Devi avere il ruolo di verifica per poter richiedere l'iscrizione.")
            except Exception:
                pass
            return

        payload = {
            'discord_id': member.id,
            'name': member.name,
            'display_name': getattr(member, 'display_name', member.name),
            'nick': guild_member.nick if guild_member else None,
            'roles': roles,
        }

        data = await api_client.api_post(
            gc.portal_host_internal, gc.portal_port_internal, '/api/bot/register',
            payload=payload, secret=gc.bot_secret, org_tag=gc.org_tag,
            timeout_total=30, timeout_connect=10, timeout_read=10,
        )

        if data is None:
            logging.error(f"[{gc.slug}] Timeout/errore rete durante la registrazione per {member.name}")
            try:
                await message.reply("❌ Errore di rete: il sito non è raggiungibile. Riprova tra qualche minuto.")
            except Exception:
                pass
            return

        if data.get('status') == 'ok' and 'http_status' not in data:
            password = data.get('password')

            try:
                await message.reply(f"✅ Richiesta di registrazione inviata per {member.mention}. Ti invierò la password in DM.")
            except Exception as reply_err:
                logging.error(f"Errore invio risposta canale: {reply_err}")

            if password:
                try:
                    dm = await member.create_dm()
                    await dm.send(f"La tua password temporanea per il sito è: {password}\nConservala e cambiala dopo il primo accesso a {gc.public_site_url}.")
                except Exception as dm_err:
                    logging.error(f"Errore invio DM: {dm_err}")
                    try:
                        await message.reply(f"⚠️ Non sono riuscito a inviarti la password in DM: {dm_err}")
                    except Exception:
                        pass
        else:
            try:
                await message.reply(f"❌ Errore registrazione: {data.get('message', 'Errore sconosciuto')}")
            except Exception as reply_err:
                logging.error(f"Errore invio risposta errore: {reply_err}")
        return

    # Comando: !resetpassword (o /resetpassword)
    if content.lower().startswith('!resetpassword') or content.lower().startswith('/resetpassword'):
        member = message.author
        if message.guild is None:
            try:
                await message.reply("❌ Questo comando va eseguito all'interno del server, non in DM.")
            except Exception:
                pass
            return

        guild_member = message.guild.get_member(member.id)
        if guild_member is None:
            try:
                guild_member = await message.guild.fetch_member(member.id)
            except Exception:
                guild_member = None

        VERIF_ROLE_ID = gc.verification_role_id

        has_verified = False
        if guild_member:
            for role in guild_member.roles:
                if VERIF_ROLE_ID and str(role.id) == VERIF_ROLE_ID:
                    has_verified = True
                    break

        is_owner = message.guild.owner_id == member.id
        is_admin = bool(guild_member and guild_member.guild_permissions.administrator)
        if not has_verified and not is_owner and not is_admin:
            try:
                await message.reply(f"❌ Devi avere il ruolo di verifica per poter resettare la password.")
            except Exception:
                pass
            return

        payload = {
            'discord_id': member.id,
        }

        data = await api_client.api_post(
            gc.portal_host_internal, gc.portal_port_internal, '/api/bot/reset-password',
            payload=payload, secret=gc.bot_secret, org_tag=gc.org_tag,
            timeout_total=30, timeout_connect=10, timeout_read=10,
        )

        if data is None:
            logging.error(f"[{gc.slug}] Timeout/errore rete durante il reset password per {member.name}")
            try:
                await message.reply("❌ Errore di rete: il sito non è raggiungibile. Riprova tra qualche minuto.")
            except Exception:
                pass
            return

        if data.get('status') == 'ok' and 'http_status' not in data:
            password = data.get('password', '')

            try:
                await message.reply(f"✅ Password resettata con successo per {member.mention}. Ti invierò la nuova password in DM.")
            except Exception as reply_err:
                logging.error(f"Errore invio risposta canale: {reply_err}")

            if password:
                try:
                    dm = await member.create_dm()
                    await dm.send(f"La tua nuova password temporanea per il sito è: {password}\nConservala e cambiala dopo il primo accesso a {gc.public_site_url}.")
                except Exception as dm_err:
                    logging.error(f"Errore invio DM: {dm_err}")
                    try:
                        await message.reply(f"⚠️ Non sono riuscito a inviarti la password in DM: {dm_err}")
                    except Exception:
                        pass
        else:
            try:
                await message.reply(f"❌ Errore reset password: {data.get('message', 'Errore sconosciuto')}")
            except Exception as reply_err:
                logging.error(f"Errore invio risposta errore: {reply_err}")
        return


if __name__ == "__main__":
    if not TOKEN:
        print("❌ DISCORD_TOKEN not set in .env")
        exit(1)

    # Defense-in-depth: handle SIGTERM the same way as SIGINT (KeyboardInterrupt).
    # If the container sends SIGTERM (Docker default) instead of SIGINT (STOPSIGNAL),
    # this ensures the graceful shutdown path still runs.
    def _sigterm_handler(signum, frame):
        logging.info("Shutdown signal received (SIGTERM)...")
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _sigterm_handler)

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(client.start(TOKEN))
    except KeyboardInterrupt:
        logging.info("Shutdown signal received (SIGINT/Ctrl+C)...")
    finally:
        logging.info("Graceful shutdown initiated...")
        
        # 1. Close Discord connection first (stops new events)
        try:
            loop.run_until_complete(client.close())
        except Exception as e:
            logging.error(f"Error closing client: {e}")

        # 2. Signal background loops to stop (they finish current iteration)
        logging.info("Stopping background loops...")
        try:
            events.cleanup_expired_events_task.stop()
            collab_events.stop_collab_field_task()
            if presence_monitor:
                presence_monitor.presence_task.stop()
        except Exception as e:
            logging.error(f"Error stopping loops: {e}")
            
        # 3. Wait for pending tasks to complete (e.g. active API calls)
        pending = asyncio.all_tasks(loop)
        if pending:
            logging.info(f"Waiting up to 5s for {len(pending)} tasks to complete...")
            try:
                loop.run_until_complete(asyncio.wait(pending, timeout=5))
            except Exception as e:
                logging.error(f"Error waiting for tasks: {e}")

        # 4. Final cleanup
        logging.info("Cleaning up remaining tasks...")
        pending = asyncio.all_tasks(loop)
        for task in pending:
            task.cancel()
        
        try:
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        except Exception:
            pass
            
        loop.close()
        logging.info("Bot shut down successfully.")