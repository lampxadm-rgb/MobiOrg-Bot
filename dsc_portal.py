import os
import asyncio
import json
import logging
import logging.handlers
import gzip
import shutil

import discord
from dotenv import load_dotenv
from aiohttp import web
import aiohttp
from aiohttp.resolver import ThreadedResolver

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

# Importa il modulo banca
import banca
from banca import notify_transazione, notify_item

# Importa modulo eventi
import events
import test
import presences
import bot_config

TOKEN = os.getenv('DISCORD_TOKEN')
SITE_URL = os.getenv('SITE_URL')
PORTAL_HOST = os.getenv('PORTAL_HOST', '127.0.0.1')
PORTAL_PORT = int(os.getenv('PORTAL_PORT'))

# Force HTTPS if not localhost to avoid 301 redirects converting POST to GET
#if SITE_URL.startswith('http://') and 'localhost' not in SITE_URL and '127.0.0.1' not in SITE_URL:
#    SITE_URL = SITE_URL.replace('http://', 'https://')
# Segreto condiviso tra bot e sito per autorizzare richieste di registrazione
REGISTER_SECRET = os.getenv('REGISTER_SECRET')
EQUIPMENT_CHANNEL_ID = os.getenv('EQUIPMENT_CHANNEL_ID')
MAINTENANCE_CHANNEL_ID = os.getenv('MAINTENANCE_CHANNEL_ID')
ORG_TAG = os.getenv('ORG_TAG', 'DSC')

# Abilita gli intents necessari per leggere i membri
intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.message_content = True
intents.voice_states = True

client = discord.Client(intents=intents)

# Inizializza il monitoraggio presenze
presence_monitor = presences.setup(client)

# Collega l'istanza del bot all'oggetto banca
banca.bot_instance = client
events.bot_instance = client

#### GESTIRE LE DISCONNESSIONI DEL BOT E IL RIAVVIO DEL WEBSERVER ####

async def get_members(guild_id: int | None = None):
    """Recupera e normalizza la lista dei membri da un guild.
    Se `guild_id` è None, usa il primo guild presente nel bot.
    Restituisce lista di dict con campi: id, name, display_name, discriminator, bot.
    """
    if not client.is_ready():
        return []

    guild = None
    if guild_id:
        guild = client.get_guild(int(guild_id))

    if guild is None:
        guilds = client.guilds
        if not guilds:
            return []
        guild = guilds[0]

    # START MODIFICATION - Exclude Verification Role and Bot Managed Roles
    # VERIF_ROLE_ID = os.getenv('VERIFICATION_ROLE_ID', '').strip()
    # Now using Cached Config (async fetch if miss)
    #VERIF_ROLE_ID = await bot_config.get_verification_role_id(PORTAL_HOST, PORTAL_PORT, REGISTER_SECRET)
    
    #def get_filtered_roles(member_roles):
    #    filtered = []
    #    for role in member_roles:
    #        if role.name == '@everyone':
    #            continue
    #        #if VERIF_ROLE_ID and str(role.id) == VERIF_ROLE_ID:
    #        #    continue
    #        if role.managed:
    #            continue
    #        filtered.append({'id': role.id, 'name': role.name})
    #    return filtered
    # END MODIFICATION

    members = []
    # fetch_members è un iterator asincrono che permette di ottenere tutti i membri
    try:
        async for member in guild.fetch_members(limit=None):
            if member.bot:
                continue  # Ignora i bot
            members.append({
                'id': member.id,
                'name': member.name,
                'display_name': member.display_name,
                'nick': member.nick,  # Soprannome sul server (se impostato)
                'discriminator': member.discriminator,
                'bot': member.bot,
                'is_owner': member.id == member.guild.owner_id, #modifica BYPASS OWNER
                'roles': [{'id': role.id, 'name': role.name} for role in member.roles if role.name != '@everyone'],
                # 'roles': get_filtered_roles(member.roles), # START/END MODIFICATION
            })
    except Exception:
        # In caso di errori, prova a usare la cache dei membri
        for member in guild.members:
            if member.bot:
                continue  # Ignora i bot
            members.append({
                'id': member.id,
                'name': member.name,
                'display_name': member.display_name,
                'nick': member.nick,  # Soprannome sul server (se impostato)
                'discriminator': member.discriminator,
                'bot': member.bot,
                'is_owner': member.id == member.guild.owner_id, #modifica BYPASS OWNER
                'roles': [{'id': role.id, 'name': role.name} for role in member.roles if role.name != '@everyone'],
                # 'roles': get_filtered_roles(member.roles), # START/END MODIFICATION
            })

    return members


async def update_equipment_handler(request):
    try:
        data = await request.json()
    except Exception:
        return web.json_response({'error': 'Invalid JSON'}, status=400)

    channel_id = EQUIPMENT_CHANNEL_ID
    if not channel_id:
        logging.warning("⚠️ EQUIPMENT_CHANNEL_ID non configurato")
        return web.json_response({'error': 'EQUIPMENT_CHANNEL_ID not set'}, status=500)
    
    try:
        channel = client.get_channel(int(channel_id))
        if not channel:
            try:
                channel = await client.fetch_channel(int(channel_id))
            except Exception:
                pass
    except ValueError:
        return web.json_response({'error': 'Invalid channel ID format'}, status=500)

    if not channel:
        logging.warning(f"⚠️ Canale equipaggiamenti {channel_id} non trovato")
        return web.json_response({'error': 'Channel not found'}, status=404)

    try:
        await channel.purge(limit=20) # Pulisce gli ultimi 20 messaggi - aumentarlo o eliminare del tutto il limite se necessario
    except Exception as e:
        logging.error(f"⚠️ Errore pulizia canale equipaggiamenti: {e}")

    embed_header = discord.Embed(
        title="🛡️ Unit Loadouts Configuration",
        description="Configurazione attuale degli equipaggiamenti per le unità.",
        color=discord.Color.gold()
    )
    await channel.send(embed=embed_header)

    roles = data.get('roles', [])
    
    for role in roles:
        role_name = role.get('role_name', 'Unknown Role')
        sets = role.get('sets', [])
        
        if not sets:
            continue

        embed = discord.Embed(title=f"🛡️ {role_name}", color=discord.Color.blue())
        
        for s in sets:
            set_name = s.get('name', 'Unnamed Set')
            helmet = s.get('helmet', 'N/A')
            undersuit = s.get('undersuit', 'N/A')
            weapons = s.get('weapons', [])
            
            desc_lines = []
            desc_lines.append(f"**Helmet:** {helmet}")
            desc_lines.append(f"**Undersuit:** {undersuit}")
            
            if s.get('torso'): desc_lines.append(f"**Torso:** {s['torso']}")
            if s.get('arms'): desc_lines.append(f"**Arms:** {s['arms']}")
            if s.get('legs'): desc_lines.append(f"**Legs:** {s['legs']}")
            if s.get('backpack'): desc_lines.append(f"**Backpack:** {s['backpack']}")
            
            if weapons:
                w_list = ", ".join(weapons)
                desc_lines.append(f"**Weapons:** {w_list}")
            
            embed.add_field(name=f"🔹 {set_name}", value="\n".join(desc_lines), inline=False)
        
        await channel.send(embed=embed)

    return web.json_response({'status': 'ok'})


async def _resolve_maintenance_channel(channel_id: str | None = None):
    """Resolve a suitable text channel for maintenance announcements."""
    if not client.is_ready():
        return None

    cid = (channel_id or '').strip()
    if not cid:
        cid = (MAINTENANCE_CHANNEL_ID or '').strip()

    if cid:
        try:
            ch = client.get_channel(int(cid))
            if ch is None:
                ch = await client.fetch_channel(int(cid))
            return ch
        except Exception:
            pass

    # Fallback: try to find a "general" channel in the first guild
    guilds = client.guilds
    if not guilds:
        return None

    guild = guilds[0]
    candidates = []
    try:
        candidates = list(getattr(guild, 'text_channels', []) or [])
    except Exception:
        candidates = []

    preferred_names = {'generale', 'general', 'chat', 'lobby'}
    for ch in candidates:
        try:
            if (ch.name or '').lower() in preferred_names:
                return ch
        except Exception:
            continue

    # Last resort: first text channel
    return candidates[0] if candidates else None


async def announce_maintenance_handler(request):
    try:
        data = await request.json()
    except Exception:
        return web.json_response({'error': 'Invalid JSON'}, status=400)

    # Reuse REGISTER_SECRET as shared secret (best effort)
    if REGISTER_SECRET:
        if (data.get('secret') or '') != REGISTER_SECRET:
            return web.json_response({'error': 'Forbidden'}, status=403)
    else:
        # If no secret is configured, only allow localhost calls.
        peer = request.remote or ''
        if peer not in ('127.0.0.1', '::1', 'localhost'):
            return web.json_response({'error': 'Forbidden'}, status=403)

    if not client.is_ready():
        return web.json_response({'error': 'Bot not ready'}, status=503)

    message = (data.get('message') or '').strip()
    if not message:
    #    message = '@everyone vado offline per manutenzione, ci vediamo tra pochi secondi... spero'
        return web.json_response({'status': 'warning', 'detail': 'Empty message, nothing sent'})

    channel_id = (data.get('channel_id') or '').strip() if isinstance(data.get('channel_id'), str) else None

    ch = await _resolve_maintenance_channel(channel_id)
    if ch is None:
        return web.json_response({'error': 'No channel available'}, status=404)

    try:
        allowed = discord.AllowedMentions(everyone=True, users=False, roles=False)
        await ch.send(message, allowed_mentions=allowed)
        return web.json_response({'status': 'ok'})
    except Exception as e:
        logging.error(f"❌ Errore invio annuncio manutenzione: {type(e).__name__}: {e}")
        return web.json_response({'error': 'Send failed'}, status=500)


async def start_webserver():
    app = web.Application()

    async def members_handler(request):
        # route: /members?guild_id=123
        gid = request.query.get('guild_id')
        try:
            gid_val = int(gid) if gid else None
        except Exception:
            return web.json_response({'error': 'invalid guild_id'}, status=400)

        members = await get_members(gid_val)
        return web.json_response(members)

    async def member_handler(request):
        user_id = request.match_info.get('user_id')
        gid = request.query.get('guild_id')
        try:
            uid = int(user_id)
            gid_val = int(gid) if gid else None
        except ValueError:
            return web.json_response({'error': 'Invalid ID format'}, status=400)

        if not client.is_ready():
            return web.json_response({'error': 'Bot not ready'}, status=503)

        guild = client.get_guild(gid_val) if gid_val else (client.guilds[0] if client.guilds else None)
        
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
            'is_owner': member.id == guild.owner_id
        }
        return web.json_response(data)

    app.add_routes([web.get('/members', members_handler)])
    app.add_routes([web.get('/members/{user_id}', member_handler)])
    app.router.add_post('/transazione-notification', notify_transazione)
    app.router.add_post('/item-notification', notify_item)
    app.router.add_post('/update-equipment', update_equipment_handler)
    app.router.add_post('/announce-maintenance', announce_maintenance_handler)
    
    # Event routes
    app.router.add_post('/create-event', events.create_scheduled_event)
    app.router.add_post('/edit-event', events.edit_scheduled_event)
    app.router.add_post('/refresh-event', events.refresh_event)
    app.router.add_post('/delete-event', events.delete_event)
    app.router.add_get('/channels', events.get_channels)

    runner = web.AppRunner(app)
    await runner.setup()
    
    # Prova prima sulla porta 8080, se occupata prova porte alternative
    #ports = [8080, 8081, 8082, 8083]
    #site = None
    
    #for port in ports:
    #    try:
    #        site = web.TCPSite(runner, '0.0.0.0', port)
    #        await site.start()
    #        logging.info(f'✅ Web server running on http://0.0.0.0:{port}')
    #        break
    #    except OSError as e:
    #        if e.errno == 98:  # Address already in use
    #            logging.warning(f'⚠️ Porta {port} già in uso, provo la successiva...')
    #            continue
    #        else:
    #            logging.error(f'❌ Errore avvio webserver sulla porta {port}: {e}')
    #            raise
    
    #if site is None:
    #    logging.error('❌ Impossibile avviare il webserver: tutte le porte sono occupate')
    
    bot_host = os.getenv('BOT_HOST', '127.0.0.1')
    #bot_port = int(os.getenv('BOT_PORT'))
    try:
        bot_port = int(os.getenv('BOT_PORT'))
    except Exception:
        logging.warning('⚠️ BOT_PORT not configured')
    #    bot_port = 8081
    site = None
    try:
        site = web.TCPSite(runner, bot_host, bot_port)
        await site.start()
        logging.info(f'✅ Web server running on http://{bot_host}:{bot_port}')
    except OSError as e:
        logging.error(f'❌ Error starting webserver on {bot_host}:{bot_port}: {e}')
    
    if site is None:
        logging.error('❌ Cannot start the webserver.')


async def lock_user_on_site(discord_id: int, reason: str = "removed"):
    """Invia richiesta al sito per bloccare un utente e terminare la sua sessione"""
    
    url = f"http://{PORTAL_HOST}:{PORTAL_PORT}/api/bot/user"
    payload = {
        'discord_id': discord_id,
        'reason': reason
    }
    
    #if REGISTER_SECRET:
    #    payload['secret'] = REGISTER_SECRET
    
    headers = {
        'User-Agent': ORG_TAG + '-Discord-Bot/1.0',
        'Accept': 'application/json'
    }

    if REGISTER_SECRET:
        headers['X-BOT-SECRET'] = REGISTER_SECRET

    try:
        timeout = aiohttp.ClientTimeout(total=10, connect=5, sock_read=5)
        connector = aiohttp.TCPConnector(resolver=ThreadedResolver())
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
            async with session.post(url, json=payload, headers=headers) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    if data.get('locked'):
                        logging.info(f"✅ Utente {discord_id} bloccato sul sito: {reason}")
                    return True
                else:
                    logging.warning(f"⚠️ Errore blocco utente {discord_id}: HTTP {resp.status}")
                    return False
    except Exception as e:
        logging.error(f"❌ Errore comunicazione con sito per blocco utente {discord_id}: {e}")
        return False


async def sync_user_on_site(member: discord.Member):
    """Sincronizza i ruoli Discord di un utente sul sito usando l'endpoint di lock (che gestisce anche i ruoli)"""
    url = f"http://{PORTAL_HOST}:{PORTAL_PORT}/api/bot/user"
    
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
    
    # Invia il secret nell'header
    #if REGISTER_SECRET:
    #    payload['secret'] = REGISTER_SECRET
    
    headers = {
        'User-Agent': ORG_TAG + '-Discord-Bot/1.0',
        'Accept': 'application/json'
    }

    if REGISTER_SECRET:
        headers['X-BOT-SECRET'] = REGISTER_SECRET

    try:
        timeout = aiohttp.ClientTimeout(total=10, connect=5, sock_read=5)
        connector = aiohttp.TCPConnector(resolver=ThreadedResolver())
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
            async with session.post(url, json=payload, headers=headers) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    if data.get('updated'):
                        logging.info(f"✅ Ruoli sincronizzati per {member.name} ({member.id}): {len(roles)} ruoli")
                    return True
                else:
                    logging.warning(f"⚠️ Errore sincronizzazione ruoli {member.id}: HTTP {resp.status}")
                    return False
    except Exception as e:
        logging.error(f"❌ Errore comunicazione con sito per sincronizzazione ruoli {member.id}: {e}")
        return False


async def sync_all_roles(guild: discord.Guild):
    """Sincronizza tutti i ruoli del server con il database"""
    url = f"http://{PORTAL_HOST}:{PORTAL_PORT}/api/bot/sync-roles"
    
    # START MODIFICATION - Exclude Verification Role and Bot Managed Roles
    #VERIF_ROLE_ID = os.getenv('VERIFICATION_ROLE_ID', '').strip()

    # Raccogli tutti i ruoli tranne @everyone
    roles_data = []
    for role in guild.roles:
        if role.name == '@everyone':
            continue
            
        # Esclude ruoli gestiti da integrazioni (come il ruolo del bot stesso)
        if role.managed:
            continue
            
        roles_data.append({
            'id': str(role.id),
            'name': role.name
        })
            
    payload = {
        'roles': roles_data
    }
    
    #if REGISTER_SECRET:
    #    payload['secret'] = REGISTER_SECRET
        
    headers = {
        'User-Agent': ORG_TAG + '-Discord-Bot/1.0',
        'Accept': 'application/json'
    }

    if REGISTER_SECRET:
        headers['X-BOT-SECRET'] = REGISTER_SECRET

    try:
        timeout = aiohttp.ClientTimeout(total=10, connect=5, sock_read=5)
        connector = aiohttp.TCPConnector(resolver=ThreadedResolver())
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
            async with session.post(url, json=payload, headers=headers) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    logging.info(f"✅ Ruoli sincronizzati per {guild.name}: {data.get('message')}")
                    return True
                else:
                    logging.warning(f"⚠️ Errore sincronizzazione ruoli {guild.name}: HTTP {resp.status}")
                    return False
    except Exception as e:
        logging.error(f"❌ Errore comunicazione con sito per sincronizzazione ruoli: {e}")
        return False


# Variabile globale per tracciare se il setup iniziale è stato fatto
_initial_setup_done = False

@client.event
async def on_ready():
    global _initial_setup_done
    logging.info(f'collegato come {client.user}')
    
    if not _initial_setup_done:
        # Load Config
        try:
            logging.info("↻ Updating Bot Configuration from Site...")
            await bot_config.update_config(PORTAL_HOST, PORTAL_PORT, REGISTER_SECRET)
        except Exception as e:
            logging.error(f"Failed to update config: {e}")

        try:
            events.setup(client)
            logging.info("✅ Eventi configurati")
        except Exception as e:
            logging.error(f"Errore setup eventi: {e}")
        
        try:
            presence_monitor.start()
            logging.info("✅ Monitoraggio presenze avviato")
        except Exception as e:
            logging.error(f"❌ Errore avvio monitoraggio presenze: {e}")

        # Sincronizza i ruoli per tutti i server
        for guild in client.guilds:
            client.loop.create_task(sync_all_roles(guild))

        # Avvia il webserver in background collegato al loop del client
        try:
            client.loop.create_task(start_webserver())
        except Exception as e:
            logging.error(f'⚠️ Errore avvio webserver: {e}. Il bot continuerà senza webserver.')

        _initial_setup_done = True
        logging.info("🚀 Setup iniziale completato")
    else:
        logging.info("🔄 Reconnected (Full Session). Setup skipped as already initialized.")


@client.event
async def on_member_remove(member: discord.Member):
    """Evento: un membro lascia il server o viene kickato"""
    logging.info(f"👋 {member.name} ({member.id}) ha lasciato il server {member.guild.name}")
    await lock_user_on_site(member.id, "left_server")


@client.event
async def on_member_ban(guild: discord.Guild, user: discord.User):
    """Evento: un utente viene bannato dal server"""
    logging.info(f"🔨 {user.name} ({user.id}) è stato bannato da {guild.name}")
    await lock_user_on_site(user.id, "banned")


@client.event
async def on_member_update(before: discord.Member, after: discord.Member):
    """Evento: un membro viene aggiornato (cambio ruoli, nickname, ecc.)"""
    # Verifica se i ruoli o il nickname sono cambiati
    roles_changed = before.roles != after.roles
    nick_changed = before.nick != after.nick
    
    if roles_changed or nick_changed:
        # Sincronizza sempre i ruoli aggiornati sul sito
        logging.info(f"🔄 Sincronizzazione ruoli per {after.name} ({after.id})")
        await sync_user_on_site(after)
        
        # Se i ruoli sono cambiati, controlla il ruolo di verifica
        #if roles_changed:
        #    VERIF_ROLE_ID = await bot_config.get_verification_role_id(PORTAL_HOST, PORTAL_PORT, REGISTER_SECRET)
            
        #    if VERIF_ROLE_ID:
                # Controlla se aveva il ruolo verificato prima
        #        had_verified = any(str(role.id) == VERIF_ROLE_ID for role in before.roles)
                # Controlla se ha il ruolo verificato ora
        #        has_verified = any(str(role.id) == VERIF_ROLE_ID for role in after.roles)
                
                # Se aveva il ruolo e ora non ce l'ha più, blocca l'utente
                # START MODIFICATION - Owner Bypass
        #        is_owner = after.guild.owner_id == after.id
                # if had_verified and not has_verified:
        #        if had_verified and not has_verified and not is_owner:
                # END MODIFICATION
        #            logging.warning(f"⚠️ {after.name} ({after.id}) ha perso il ruolo di verifica")
        #            await lock_user_on_site(after.id, "verification_role_removed")


@client.event
async def on_guild_role_create(role: discord.Role):
    """Evento: un ruolo viene creato"""
    logging.info(f"🆕 Ruolo creato: {role.name} ({role.id})")
    await sync_all_roles(role.guild)


@client.event
async def on_guild_role_delete(role: discord.Role):
    """Evento: un ruolo viene eliminato"""
    logging.info(f"🗑️ Ruolo eliminato: {role.name} ({role.id})")
    await sync_all_roles(role.guild)


@client.event
async def on_guild_role_update(before: discord.Role, after: discord.Role):
    """Evento: un ruolo viene aggiornato"""
    if before.name != after.name:
        logging.info(f"✏️ Ruolo rinominato: {before.name} -> {after.name} ({after.id})")
        await sync_all_roles(after.guild)


@client.event
async def on_message(message: discord.Message):
    # Ignora messaggi del bot
    if message.author.bot:
        return

    content = (message.content or '').strip()
    
    # Test commands
    await test.handle_test_commands(message, client)
    
    # Debug command: mostra i ruoli dell'utente nel server !myroles
    if content.lower().startswith('!myroles'):
        if message.guild is None:
            try:
                await message.reply("Sei in DM — nessun ruolo disponibile qui.")
            except Exception:
                pass
            return

        gm = message.guild.get_member(message.author.id)
        if gm is None:
            try:
                gm = await message.guild.fetch_member(message.author.id)
            except Exception:
                gm = None

        if not gm:
            try:
                await message.reply("Non sono riuscito a recuperare i tuoi ruoli (problema di cache/permessi).")
            except Exception:
                pass
            return

        role_names = [r.name for r in gm.roles if r.name != '@everyone']
        if not role_names:
            msg = "Non hai ruoli personalizzati"
        else:
            msg = "I tuoi ruoli: " + ", ".join(role_names)
        try:
            await message.reply(msg)
        except Exception:
            pass
        return
    
    # Test comando: verifica connessione al database via sito !testconnection
    if content.lower().startswith('!testconnection') or content.lower().startswith('/testconnection'):
        try:
            await message.reply("🔄 Test connessione in corso...")
            
            # Endpoint di test (puoi crearlo sul sito o usare uno esistente)
            url = f"http://{PORTAL_HOST}:{PORTAL_PORT}/api/bot/test"
            payload = {}
            
            # Invia il segreto nel payload JSON
            #if REGISTER_SECRET:
            #    payload['secret'] = REGISTER_SECRET
            
            headers = {
                'User-Agent': ORG_TAG + '-Discord-Bot/1.0',
                'Accept': 'application/json'
            }

            if REGISTER_SECRET:
                headers['X-BOT-SECRET'] = REGISTER_SECRET
            
            timeout = aiohttp.ClientTimeout(total=10, connect=5, sock_read=5)
            # Usa il resolver DNS del sistema (più stabile di aiodns)
            connector = aiohttp.TCPConnector(resolver=ThreadedResolver())
            async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
                async with session.post(url, json=payload, headers=headers) as resp:
                    try:
                        data = await resp.json()
                    except Exception:
                        text = await resp.text()
                        data = {'status': 'error', 'message': text}
                    
                    if resp.status == 200 and data.get('status') == 'ok':
                        db_status = data.get('database', 'N/A')
                        user_count = data.get('user_count', 'N/A')
                        msg = f"✅ Connessione OK!\n📊 Database: {db_status}\n👥 Utenti registrati: {user_count}"
                    else:
                        msg = f"⚠️ Connessione parziale: {data.get('message', 'Errore sconosciuto')}"
                    
                    await message.reply(msg)
        except asyncio.TimeoutError:
            try:
                await message.reply("❌ Timeout: il sito non risponde.")
            except Exception:
                pass
        except aiohttp.ClientError as e:
            try:
                await message.reply(f"❌ Errore di rete: {type(e).__name__}")
            except Exception:
                pass
        except Exception as e:
            logging.error(f"Errore test connessione: {e}")
            try:
                await message.reply(f"❌ Errore: {e}")
            except Exception:
                pass
        return
    
    # Comando semplice: !registrami
    if content.lower().startswith('!registrami') or content.lower().startswith('/registrami'):
        member = message.author
        # Se il comando non è stato inviato in un server, informiamo
        if message.guild is None:
            try:
                await message.reply("❌ Questo comando va eseguito all'interno del server, non in DM.")
            except Exception:
                pass
            return

        # Prova a ottenere l'oggetto Member dal guild (cache prima, poi fetch se necessario)
        guild_member = message.guild.get_member(member.id)
        if guild_member is None:
            try:
                guild_member = await message.guild.fetch_member(member.id)
            except Exception:
                guild_member = None

        # ID del ruolo di verifica
        VERIF_ROLE_ID = await bot_config.get_verification_role_id(PORTAL_HOST, PORTAL_PORT, REGISTER_SECRET)

        # Determina le roles dal guild_member
        # Solo ruoli diversi da '@everyone'
        roles = []
        has_verified = False
        if guild_member:
            for role in guild_member.roles:
                if role.name != '@everyone':
                    roles.append({'id': role.id, 'name': role.name})
                # Controllo tramite ID del ruolo
                if VERIF_ROLE_ID and str(role.id) == VERIF_ROLE_ID:
                    has_verified = True

        # Se non abbiamo trovato il ruolo verificato, rispondi
        # START MODIFICATION - Owner Bypass
        is_owner = message.guild.owner_id == member.id
        
        if is_owner:
            has_verified = True
            # Inject special owner role
            roles.append({'id': 'DISCORD_OWNER', 'name': 'Discord Owner'})

        # if not has_verified:
        if not has_verified and not is_owner:
        # END MODIFICATION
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

        url = f"http://{PORTAL_HOST}:{PORTAL_PORT}/api/bot/register"
        # Invia il segreto nel payload JSON per evitare blocchi di ModSecurity e compatibilità
        #if REGISTER_SECRET:
        #   payload['secret'] = REGISTER_SECRET

        headers = {
            'User-Agent': ORG_TAG + '-Discord-Bot/1.0',
            'Accept': 'application/json'
        }
        if REGISTER_SECRET:
            headers['X-BOT-SECRET'] = REGISTER_SECRET

        try:
            # Timeout più lungo per gestire problemi DNS
            timeout = aiohttp.ClientTimeout(total=30, connect=10, sock_read=10)
            # Usa il resolver DNS del sistema (più stabile di aiodns)
            connector = aiohttp.TCPConnector(resolver=ThreadedResolver())
            async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
                async with session.post(url, json=payload, headers=headers) as resp:
                    text = await resp.text()
                    try:
                        data = await resp.json()
                    except Exception:
                        data = {'status': 'error', 'message': text}

                    if resp.status == 200 and data.get('status') == 'ok':
                        username = data.get('username')
                        password = data.get('password')
                        
                        # Invia prima il messaggio di conferma nel canale
                        try:
                            await message.reply(f"✅ Richiesta di registrazione inviata per {member.mention}. Ti invierò la password in DM.")
                        except Exception as reply_err:
                            logging.error(f"Errore invio risposta canale: {reply_err}")
                        
                        # Poi invia la password in DM
                        if password:
                            try:
                                dm = await member.create_dm()
                                await dm.send(f"La tua password temporanea per il sito è: {password}\nConservala e cambiala dopo il primo accesso a {SITE_URL}.")
                            except Exception as dm_err:
                                logging.error(f"Errore invio DM: {dm_err}")
                                try:
                                    await message.reply(f"⚠️ Non sono riuscito a inviarti la password in DM: {dm_err}")
                                except Exception:
                                    pass
                    else:
                        try:
                            await message.reply(f"❌ Errore registrazione: {data.get('message', text)}")
                        except Exception as reply_err:
                            logging.error(f"Errore invio risposta errore: {reply_err}")
        except asyncio.TimeoutError:
            logging.error(f"Timeout durante la registrazione per {member.name}")
            try:
                await message.reply("❌ Timeout durante la comunicazione con il sito. Riprova tra qualche secondo.")
            except Exception:
                pass
        except aiohttp.ClientError as e:
            logging.error(f"Errore client HTTP per {member.name}: {e}")
            try:
                await message.reply(f"❌ Errore di rete durante la comunicazione con il sito. Riprova più tardi.")
            except Exception:
                pass
        except Exception as e:
            logging.error(f"Errore generico durante registrazione {member.name}: {e}")
            try:
                await message.reply(f"❌ Errore comunicazione con il sito: {e}")
            except Exception:
                pass
        return

    # Comando: !resetpassword (o /resetpassword)
    if content.lower().startswith('!resetpassword') or content.lower().startswith('/resetpassword'):
        member = message.author
        # Se il comando non è stato inviato in un server, informiamo
        if message.guild is None:
            try:
                await message.reply("❌ Questo comando va eseguito all'interno del server, non in DM.")
            except Exception:
                pass
            return

        # Prova a ottenere l'oggetto Member dal guild
        guild_member = message.guild.get_member(member.id)
        if guild_member is None:
            try:
                guild_member = await message.guild.fetch_member(member.id)
            except Exception:
                guild_member = None

        # ID del ruolo di verifica configurabile via env
        VERIF_ROLE_ID = await bot_config.get_verification_role_id(PORTAL_HOST, PORTAL_PORT, REGISTER_SECRET)

        # Determina le roles dal guild_member
        has_verified = False
        if guild_member:
            for role in guild_member.roles:
                # Controllo tramite ID del ruolo
                if VERIF_ROLE_ID and str(role.id) == VERIF_ROLE_ID:
                    has_verified = True
                    break
        # Se non abbiamo trovato il ruolo verificato, rispondi
        # START MODIFICATION - Owner Bypass
        is_owner = message.guild.owner_id == member.id
        # if not has_verified:
        if not has_verified and not is_owner:
        # END MODIFICATION
            try:
                await message.reply(f"❌ Devi avere il ruolo di verifica per poter resettare la password.")
            except Exception:
                pass
            return

        payload = {
            'discord_id': member.id,
        }

        url = f"http://{PORTAL_HOST}:{PORTAL_PORT}/api/bot/reset-password"
        # Invia il segreto nel payload JSON
        #if REGISTER_SECRET:
        #    payload['secret'] = REGISTER_SECRET

        headers = {
            'User-Agent': ORG_TAG + '-Discord-Bot/1.0',
            'Accept': 'application/json'
        }
        if REGISTER_SECRET:
             headers['X-BOT-SECRET'] = REGISTER_SECRET

        try:
            # Timeout più lungo per gestire problemi DNS
            timeout = aiohttp.ClientTimeout(total=30, connect=10, sock_read=10)
            # Usa il resolver DNS del sistema (più stabile di aiodns)
            connector = aiohttp.TCPConnector(resolver=ThreadedResolver())
            async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
                async with session.post(url, json=payload, headers=headers) as resp:
                    text = await resp.text()
                    try:
                        data = await resp.json()
                    except Exception:
                        data = {'status': 'error', 'message': text}

                    if resp.status == 200 and data.get('status') == 'ok':
                        username = data.get('username', '')
                        password = data.get('password', '')
                        
                        # Invia prima il messaggio di conferma nel canale
                        try:
                            await message.reply(f"✅ Password resettata con successo per {member.mention}. Ti invierò la nuova password in DM.")
                        except Exception as reply_err:
                            logging.error(f"Errore invio risposta canale: {reply_err}")
                        
                        # Poi invia la password in DM
                        if password:
                            try:
                                dm = await member.create_dm()
                                await dm.send(f"La tua nuova password temporanea per il sito è: {password}\nConservala e cambiala dopo il primo accesso a {SITE_URL}.")
                            except Exception as dm_err:
                                logging.error(f"Errore invio DM: {dm_err}")
                                try:
                                    await message.reply(f"⚠️ Non sono riuscito a inviarti la password in DM: {dm_err}")
                                except Exception:
                                    pass
                    else:
                        try:
                            await message.reply(f"❌ Errore reset password: {data.get('message', text)}")
                        except Exception as reply_err:
                            logging.error(f"Errore invio risposta errore: {reply_err}")
        except asyncio.TimeoutError:
            logging.error(f"Timeout durante il reset password per {member.name}")
            try:
                await message.reply("❌ Timeout durante la comunicazione con il sito. Riprova tra qualche secondo.")
            except Exception:
                pass
        except aiohttp.ClientError as e:
            logging.error(f"Errore client HTTP per {member.name}: {e}")
            try:
                await message.reply(f"❌ Errore di rete durante la comunicazione con il sito. Riprova più tardi.")
            except Exception:
                pass
        except Exception as e:
            logging.error(f"Errore generico durante reset password {member.name}: {e}")
            try:
                await message.reply(f"❌ Errore comunicazione con il sito: {e}")
            except Exception:
                pass
        return
    
    # Comando: !conferma id
    if content.lower().startswith('!conferma') or content.lower().startswith('/conferma'):
        await banca.handle_conferma_command(message)
        return
    # Comando: !donazione (o /donazione)
    if content.lower().startswith('!donazione') or content.lower().startswith('/donazione'):
        await banca.handle_donazione_command(message)
        return
    # Comando: !donazione (o /donazione)
    if content.lower().startswith('!prelievo') or content.lower().startswith('/prelievo'):
        await banca.handle_prelievo_command(message)
        return
    
    # Comando: !rifiuta (o /rifiuta)
    if content.lower().startswith('!rifiuta') or content.lower().startswith('/rifiuta'):
        await banca.handle_rifiuta_command(message)
        return


if __name__ == "__main__":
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
            if presence_monitor:
                presence_monitor.presence_task.stop()
        except Exception as e:
            logging.error(f"Error stopping loops: {e}")
            
        # 3. Wait for pending tasks to complete (e.g. active API calls)
        pending = asyncio.all_tasks(loop)
        if pending:
            logging.info(f"Waiting up to 5s for {len(pending)} tasks to complete...")
            try:
                # Run wait with timeout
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
