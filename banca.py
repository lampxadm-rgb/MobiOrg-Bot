"""
Modulo per la gestione delle donazioni bancarie
"""
import os
import asyncio
import logging
import aiohttp
from aiohttp.resolver import ThreadedResolver
import discord
from aiohttp import web
import bot_config

ORG_TAG = os.getenv('ORG_TAG', 'DSC')
PORTAL_HOST = os.getenv('PORTAL_HOST', '127.0.0.1')
PORTAL_PORT = int(os.getenv('PORTAL_PORT', '81'))

async def send_donazione_to_site(discord_id: int, donazione_type: str, note: str, auec: int = None, item: str = None, item_id: int = None):
    """Invia la donazione al sito tramite endpoint PHP"""
    #site_url = os.getenv('SITE_URL', 'http://localhost')
    # Force HTTPS if not localhost to avoid 301 redirects converting POST to GET
    #if site_url.startswith('http://') and 'localhost' not in site_url and '127.0.0.1' not in site_url:
    #    site_url = site_url.replace('http://', 'https://')
    register_secret = os.getenv('REGISTER_SECRET', '')
    
    url = f"http://{PORTAL_HOST}:{PORTAL_PORT}/api/bot/donazione"
    
    payload = {
        'discord_id': discord_id,
        'type': donazione_type,
        'note': note
    }
    
    if (donazione_type == 'transazione' or donazione_type == 'prelievo') and auec:
        payload['auec'] = auec
    elif donazione_type == 'item':
        if item:
            payload['item'] = item
        if item_id:
            payload['item_id'] = item_id
            
    headers = {
        'User-Agent': ORG_TAG + '-Discord-Bot/1.0',
        'Accept': 'application/json'
    }
    if register_secret:
        headers['X-BOT-SECRET'] = register_secret
    
    try:
        timeout = aiohttp.ClientTimeout(total=30, connect=10, sock_read=10)
        connector = aiohttp.TCPConnector(resolver=ThreadedResolver())
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
            async with session.post(url, json=payload, headers=headers) as resp:
                text = await resp.text()
                try:
                    data = await resp.json()
                except Exception:
                    data = {'status': 'error', 'message': text}
                
                if resp.status == 200 and data.get('status') == 'ok':
                    return {'success': True, 'data': data}
                else:
                    return {'success': False, 'message': data.get('message', text)}
    except asyncio.TimeoutError:
        return {'success': False, 'message': 'Timeout durante la comunicazione con il sito'}
    except aiohttp.ClientError as e:
        return {'success': False, 'message': f'Errore di rete: {type(e).__name__}'}
    except Exception as e:
        return {'success': False, 'message': f'Errore: {e}'}


async def get_available_items():
    """Recupera la lista degli item disponibili dal sito"""
    #site_url = os.getenv('SITE_URL', 'http://localhost')
    site_url = f"http://{PORTAL_HOST}:{PORTAL_PORT}"
    register_secret = os.getenv('REGISTER_SECRET', '')
    
    url = site_url.rstrip('/') + '/api/bot/items'
    
    headers = {
        'User-Agent': 'DSC-Discord-Bot/1.0',
        'Accept': 'application/json'
    }
    if register_secret:
        headers['X-BOT-SECRET'] = register_secret
    
    try:
        timeout = aiohttp.ClientTimeout(total=10, connect=5, sock_read=5)
        connector = aiohttp.TCPConnector(resolver=ThreadedResolver())
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
            async with session.post(url, headers=headers) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    if data.get('status') == 'ok':
                        return data.get('items', [])
                return []
    except Exception as e:
        logging.error(f"❌ Errore recupero items: {e}")
        return []


async def send_conferma_to_site(donazione_id: int, conferma_type: str, note: str = None):
    """Invia la conferma al sito tramite endpoint PHP"""
    #site_url = os.getenv('SITE_URL', 'http://localhost')
    site_url = f"http://{PORTAL_HOST}:{PORTAL_PORT}"

    register_secret = os.getenv('REGISTER_SECRET', '')
    url = site_url.rstrip('/') + '/api/bot/conferma'
    payload = {
        'id': donazione_id,
        'type': conferma_type
    }
    if conferma_type == 'item' and note:
        payload['note'] = note
        
    headers = {
        'User-Agent': 'DSC-Discord-Bot/1.0',
        'Accept': 'application/json'
    }
    if register_secret:
        headers['X-BOT-SECRET'] = register_secret
        
    try:
        timeout = aiohttp.ClientTimeout(total=10, connect=5, sock_read=5)
        connector = aiohttp.TCPConnector(resolver=ThreadedResolver())
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
            async with session.post(url, json=payload, headers=headers) as resp:
                data = await resp.json()
                return data
    except Exception as e:
        return {'status': 'error', 'message': str(e)}


async def handle_donazione_command(message: discord.Message):
    """
    Gestisce il comando !donazione
    Sintassi:
    - !donazione 20000 causale della donazione
    - !donazione item_name causale della donazione
    - !donazione 20000 (senza causale)
    """
    content = message.content.strip()
    
    # Rimuovi il comando iniziale
    if content.lower().startswith('!donazione'):
        content = content[10:].strip()
    elif content.lower().startswith('/donazione'):
        content = content[10:].strip()
    else:
        return
    
    # Se il comando non è stato inviato in un server, informiamo
    if message.guild is None:
        try:
            await message.reply("❌ Questo comando va eseguito all'interno del server, non in DM.")
        except Exception:
            pass
        return

    # Prova a ottenere l'oggetto Member dal guild
    member = message.author
    guild_member = message.guild.get_member(member.id)
    if guild_member is None:
        try:
            guild_member = await message.guild.fetch_member(member.id)
        except Exception:
            guild_member = None

    # ID del ruolo di verifica configurabile via env
    # Fetch fresh if needed (async)
    register_secret = os.getenv('REGISTER_SECRET', '')
    VERIF_ROLE_ID = await bot_config.get_verification_role_id(PORTAL_HOST, PORTAL_PORT, register_secret)

    # Determina se ha il ruolo verificato
    has_verified = False
    if guild_member:
        for role in guild_member.roles:
            # Controllo tramite ID del ruolo
            if VERIF_ROLE_ID and str(role.id) == VERIF_ROLE_ID:
                has_verified = True
                break

    # Se non abbiamo trovato il ruolo verificato, rispondi
    if not has_verified:
        try:
            await message.reply("❌ Devi avere il ruolo di verifica per poter effettuare donazioni.")
        except Exception:
            pass
        return

    # Split argomenti (primo argomento = importo/item, resto = causale)
    parts = content.split(maxsplit=1)
    amount_or_item = parts[0].strip() if parts else ''
    note = parts[1].strip() if len(parts) > 1 else ''
    
    if not amount_or_item:
        try:
            await message.reply("❌ Sintassi errata. Usa: `!donazione <importo|item> [causale]`\nEsempi:\n- `!donazione 20000 causale della donazione`\n- `!donazione 20000` (senza causale)\n- `!donazione item_name Luogo di stoccaggio`")
        except Exception:
            pass
        return
    
    # Controlla se è un numero (transazione monetaria)
    if amount_or_item.isdigit():
        auec = int(amount_or_item)
        
        if auec <= 0:
            try:
                await message.reply("❌ L'importo deve essere positivo.")
            except Exception:
                pass
            return
        
        # Invia transazione al sito
        result = await send_donazione_to_site(
            discord_id=message.author.id,
            donazione_type='transazione',
            note=note,
            auec=auec
        )
        
        if result['success']:
            donation_id = result['data'].get('id')
            try:
                await message.reply(f"✅ Donazione di **{auec:,} aUEC** registrata con successo!\n📝 Causale: {note if note else '(nessuna)'}\n⏳ In attesa di conferma da un amministratore.")
            except Exception:
                pass
            # Invia nel canale #banca
            BANK_CHANNEL_ID = os.getenv('BANK_CHANNEL_ID', '').strip()
            banca_channel = message.guild.get_channel(int(BANK_CHANNEL_ID)) if BANK_CHANNEL_ID and BANK_CHANNEL_ID.isdigit() else None
            if banca_channel:
                try:
                    await banca_channel.send(f"💸 Donazione registrata (ID: {donation_id})\nUtente: {message.author.mention}\nImporto: **{auec:,} aUEC**\nCausale: {note if note else '(nessuna)'}")
                except Exception:
                    pass
        else:
            try:
                await message.reply(f"❌ Errore: {result.get('message', 'Errore sconosciuto')}")
            except Exception:
                pass
    else:
        # È un item - verifica che esista
        available_items = await get_available_items()
        
        if not available_items:
            try:
                await message.reply("❌ Impossibile recuperare la lista degli item disponibili.")
            except Exception:
                pass
            return
        
        # Cerca l'item (case-insensitive) e prendi id e nome
        item_found = None
        item_id = None
        for item in available_items:
            # item è un dict: {'id': ..., 'name': ...}
            if item['name'].lower() == amount_or_item.lower():
                item_found = item['name']
                item_id = item['id']
                break

        if not item_found or not item_id:
            try:
                await message.reply(f"❌ Item `{amount_or_item}` non trovato.")
            except Exception:
                pass
            return

        # Invia solo item_id al sito
        result = await send_donazione_to_site(
            discord_id=message.author.id,
            donazione_type='item',
            note=note,
            item_id=item_id
        )
        
        if result['success']:
            donation_id = result['data'].get('id')
            try:
                await message.reply(f"✅ Donazione di **{item_found}** registrata con successo!\n📝 Causale: {note}\n⏳ In attesa di conferma da un amministratore.")
            except Exception:
                pass
            # Invia nel canale #magazzino
            STOREHOUSE_CHANNEL_ID = os.getenv('STOREHOUSE_CHANNEL_ID', '').strip()
            magazzino_channel = message.guild.get_channel(int(STOREHOUSE_CHANNEL_ID)) if STOREHOUSE_CHANNEL_ID and STOREHOUSE_CHANNEL_ID.isdigit() else None
            if magazzino_channel:
                try:
                    await magazzino_channel.send(f"📦 Donazione item registrata (ID: {donation_id})\nUtente: {message.author.mention}\nItem: **{item_found}**\nCausale: {note}")
                except Exception:
                    pass
        else:
            try:
                await message.reply(f"❌ Errore: {result.get('message', 'Errore sconosciuto')}")
            except Exception:
                pass


async def handle_conferma_command(message: discord.Message):
    """
    Gestisce il comando !conferma id (o !conferma id note per item)
    Solo chi ha il ruolo corretto può confermare nel canale giusto
    """
    content = message.content.strip()
    if not (content.lower().startswith('!conferma') or content.lower().startswith('/conferma')):
        return
    parts = content.split(maxsplit=2)
    channel_name = message.channel.name.lower()
    member = message.author
    guild_member = message.guild.get_member(member.id)
    if guild_member is None:
        try:
            guild_member = await message.guild.fetch_member(member.id)
        except Exception:
            guild_member = None
    # Ruoli e Canali da .env
    BANKER_ROLE_ID = os.getenv('BANKER_ROLE_ID', '').strip()
    STOREKEEPER_ROLE_ID = os.getenv('STOREKEEPER_ROLE_ID', '').strip()
    BANK_CHANNEL_ID = os.getenv('BANK_CHANNEL_ID', '').strip()
    STOREHOUSE_CHANNEL_ID = os.getenv('STOREHOUSE_CHANNEL_ID', '').strip()

    if BANK_CHANNEL_ID and str(message.channel.id) == BANK_CHANNEL_ID:
        if len(parts) != 2 or not parts[1].isdigit():
            try:
                await message.reply("❌ Sintassi: !conferma <id>")
            except Exception:
                pass
            return
        if not BANKER_ROLE_ID or not any(str(role.id) == BANKER_ROLE_ID for role in guild_member.roles):
            try:
                await message.reply("❌ Solo chi ha il ruolo banchiere può confermare donazioni in questo canale.")
            except Exception:
                pass
            return
        conferma_id = int(parts[1])
        conferma_type = 'transazione'
        result = await send_conferma_to_site(conferma_id, conferma_type)
        # Recupera dettagli per messaggio
        if result.get('status') == 'ok':
            mention = message.author.mention
            #segno = result.get('segno', '+')
            auec = result.get('auec', 0)
            note = result.get('note', '')
            data_str = result.get('data', '')
            status = "ACCETTATA"
            msg = (
                f"💸 Transazione {status} (ID: {conferma_id})\n"
                f"Utente: {mention}\n"
                f"Importo: **{auec:,} aUEC**\n"
                #f"Segno: {segno}\n"
                f"Note: {note if note else '(nessuna)'}\n"
                f"Data: {data_str}"
            )
            try:
                await message.reply(msg)
            except Exception:
                pass
        else:
            try:
                await message.reply(f"❌ Errore: {result.get('message', 'Errore sconosciuto')}")
            except Exception:
                pass
    elif STOREHOUSE_CHANNEL_ID and str(message.channel.id) == STOREHOUSE_CHANNEL_ID:
        if len(parts) < 3 or not parts[1].isdigit():
            try:
                await message.reply("❌ Sintassi: !conferma <id> <luogo di stoccaggio>")
            except Exception:
                pass
            return
        if not STOREKEEPER_ROLE_ID or not any(str(role.id) == STOREKEEPER_ROLE_ID for role in guild_member.roles):
            try:
                await message.reply("❌ Solo chi ha il ruolo magazziniere può confermare donazioni in questo canale.")
            except Exception:
                pass
            return
        conferma_id = int(parts[1])
        note = parts[2] if len(parts) > 2 else ''
        conferma_type = 'item'
        result = await send_conferma_to_site(conferma_id, conferma_type, note)
        if result.get('status') == 'ok':
            mention = message.author.mention
            item_val = result.get('item', '')
            note_val = result.get('note', '')
            data_str = result.get('data', '')
            status = "ACCETTATA"
            msg = (
                f"📦 Item {status} (ID: {conferma_id})\n"
                f"Utente: {mention}\n"
                f"Item: {item_val}\n"
                f"Note: {note_val if note_val else '(nessuna)'}\n"
                f"Data: {data_str}"
            )
            try:
                await message.reply(msg)
            except Exception:
                pass
        else:
            try:
                await message.reply(f"❌ Errore: {result.get('message', 'Errore sconosciuto')}")
            except Exception:
                pass
    else:
        try:
            await message.reply("❌ Puoi confermare solo nel canale #banca o #magazzino.")
        except Exception:
            pass
        return


async def handle_rifiuta_command(message: discord.Message):
    """
    Gestisce il comando !rifiuta id (banchiere in #banca, magazziniere in #magazzino)
    Imposta conferma=2 (rifiutata) nella tabella transazioni o item tramite endpoint PHP
    """
    content = message.content.strip()
    if not (content.lower().startswith('!rifiuta') or content.lower().startswith('/rifiuta')):
        return
    parts = content.split(maxsplit=2)
    channel_name = message.channel.name.lower()
    member = message.author
    guild_member = message.guild.get_member(member.id)
    if guild_member is None:
        try:
            guild_member = await message.guild.fetch_member(member.id)
        except Exception:
            guild_member = None
    BANKER_ROLE_ID = os.getenv('BANKER_ROLE_ID', '').strip()
    STOREKEEPER_ROLE_ID = os.getenv('STOREKEEPER_ROLE_ID', '').strip()
    BANK_CHANNEL_ID = os.getenv('BANK_CHANNEL_ID', '').strip()
    STOREHOUSE_CHANNEL_ID = os.getenv('STOREHOUSE_CHANNEL_ID', '').strip()

    if BANK_CHANNEL_ID and str(message.channel.id) == BANK_CHANNEL_ID:
        if len(parts) != 2 or not parts[1].isdigit():
            try:
                await message.reply("❌ Sintassi: !rifiuta <id>")
            except Exception:
                pass
            return
        if not BANKER_ROLE_ID or not any(str(role.id) == BANKER_ROLE_ID for role in guild_member.roles):
            try:
                await message.reply("❌ Solo chi ha il ruolo banchiere può rifiutare donazioni in questo canale.")
            except Exception:
                pass
            return
        rifiuta_id = int(parts[1])
        #site_url = os.getenv('SITE_URL', 'http://localhost')
        site_url = f"http://{PORTAL_HOST}:{PORTAL_PORT}"
        register_secret = os.getenv('REGISTER_SECRET', '')
        url = site_url.rstrip('/') + '/api/bot/conferma'
        payload = {
            'id': rifiuta_id,
            'type': 'transazione',
            'conferma': 2
        }
        
        headers = {
            'User-Agent': 'DSC-Discord-Bot/1.0',
            'Accept': 'application/json'
        }
        if register_secret:
            headers['X-BOT-SECRET'] = register_secret
            
        try:
            timeout = aiohttp.ClientTimeout(total=10, connect=5, sock_read=5)
            connector = aiohttp.TCPConnector(resolver=ThreadedResolver())
            async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
                async with session.post(url, json=payload, headers=headers) as resp:
                    data = await resp.json()
                    if data.get('status') == 'ok':
                        mention = message.author.mention
                        #segno = data.get('segno', '+')
                        auec = data.get('auec', 0)
                        note = data.get('note', '')
                        data_str = data.get('data', '')
                        status = "RIFIUTATA"
                        msg = (
                            f"💸 Transazione {status} (ID: {rifiuta_id})\n"
                            f"Utente: {mention}\n"
                            f"Importo: **{auec:,} aUEC**\n"
                            #f"Segno: {segno}\n"
                            f"Note: {note if note else '(nessuna)'}\n"
                            f"Data: {data_str}"
                        )
                        try:
                            await message.reply(msg)
                        except Exception:
                            pass
                    else:
                        try:
                            await message.reply(f"❌ Errore: {data.get('message', 'Errore sconosciuto')}")
                        except Exception:
                            pass
        except Exception as e:
            try:
                await message.reply(f"❌ Errore comunicazione con il sito: {e}")
            except Exception:
                pass
        return
    elif STOREHOUSE_CHANNEL_ID and str(message.channel.id) == STOREHOUSE_CHANNEL_ID:
        if len(parts) != 2 or not parts[1].isdigit():
            try:
                await message.reply("❌ Sintassi: !rifiuta <id>")
            except Exception:
                pass
            return
        if not STOREKEEPER_ROLE_ID or not any(str(role.id) == STOREKEEPER_ROLE_ID for role in guild_member.roles):
            try:
                await message.reply("❌ Solo chi ha il ruolo magazziniere può rifiutare donazioni in questo canale.")
            except Exception:
                pass
            return
        rifiuta_id = int(parts[1])
        #1 note = parts[2] if len(parts) > 2 else ''
        #site_url = os.getenv('SITE_URL', 'http://localhost')
        site_url = f"http://{PORTAL_HOST}:{PORTAL_PORT}"
        register_secret = os.getenv('REGISTER_SECRET', '')
        url = site_url.rstrip('/') + '/api/bot/conferma'
        payload = {
            'id': rifiuta_id,
            'type': 'item',
            'conferma': 2
            #2 'note': note,
        }
        
        headers = {
            'User-Agent': 'DSC-Discord-Bot/1.0',
            'Accept': 'application/json'
        }
        if register_secret:
            headers['X-BOT-SECRET'] = register_secret
            
        try:
            timeout = aiohttp.ClientTimeout(total=10, connect=5, sock_read=5)
            connector = aiohttp.TCPConnector(resolver=ThreadedResolver())
            async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
                async with session.post(url, json=payload, headers=headers) as resp:
                    data = await resp.json()
                    if data.get('status') == 'ok':
                        mention = message.author.mention
                        item_val = data.get('item', '')
                        note_val = data.get('note', '')
                        data_str = data.get('data', '')
                        status = "RIFIUTATA"
                        msg = (
                            f"📦 Item {status} (ID: {rifiuta_id})\n"
                            f"Utente: {mention}\n"
                            f"Item: {item_val}\n"
                            f"Note: {note_val if note_val else '(nessuna)'}\n"
                            f"Data: {data_str}"
                        )
                        try:
                            await message.reply(msg)
                        except Exception:
                            pass
                    else:
                        try:
                            await message.reply(f"❌ Errore: {data.get('message', 'Errore sconosciuto')}")
                        except Exception:
                            pass
        except Exception as e:
            try:
                await message.reply(f"❌ Errore comunicazione con il sito: {e}")
            except Exception:
                pass
        return
    else:
        try:
            await message.reply("❌ Puoi rifiutare solo nel canale #banca o #magazzino.")
        except Exception:
            pass
        return

async def handle_prelievo_command(message: discord.Message):
    """
    Gestisce il comando !prelievo
    Sintassi: !prelievo 20000 causale
    Solo per chi ha il ruolo BANCHIERE
    """
    content = message.content.strip()
    
    if content.lower().startswith('!prelievo'):
        content = content[9:].strip()
    elif content.lower().startswith('/prelievo'):
        content = content[9:].strip()
    else:
        return
    
    if message.guild is None:
        return

    member = message.author
    guild_member = message.guild.get_member(member.id)
    if guild_member is None:
        try:
            guild_member = await message.guild.fetch_member(member.id)
        except Exception:
            guild_member = None

    # Verifica ruolo banchiere
    BANKER_ROLE_ID = os.getenv('BANKER_ROLE_ID', '').strip()
    if not BANKER_ROLE_ID or not any(str(role.id) == BANKER_ROLE_ID for role in guild_member.roles):
        try:
            await message.reply("❌ Solo chi ha il ruolo banchiere può registrare prelievi.")
        except Exception:
            pass
        return

    parts = content.split(maxsplit=1)
    amount_str = parts[0].strip() if parts else ''
    note = parts[1].strip() if len(parts) > 1 else ''
    
    if not amount_str or not amount_str.isdigit():
        try:
            await message.reply("❌ Sintassi errata. Usa: `!prelievo <importo> [causale]`")
        except Exception:
            pass
        return
    
    auec = int(amount_str)
    if auec <= 0:
        try:
            await message.reply("❌ L'importo deve essere positivo.")
        except Exception:
            pass
        return

    # Invia prelievo al sito
    result = await send_donazione_to_site(
        discord_id=message.author.id,
        donazione_type='prelievo',
        note=note,
        auec=auec
    )
    
    if result['success']:
        donation_id = result['data'].get('id')
        try:
            await message.reply(f"✅ Prelievo di **{auec:,} aUEC** registrato con successo!\n📝 Causale: {note if note else '(nessuna)'}")
        except Exception:
            pass
        
        # Invia notifica nel canale #banca
        BANK_CHANNEL_ID = os.getenv('BANK_CHANNEL_ID', '').strip()
        banca_channel = message.guild.get_channel(int(BANK_CHANNEL_ID)) if BANK_CHANNEL_ID and BANK_CHANNEL_ID.isdigit() else None
        if banca_channel:
            try:
                await banca_channel.send(f"💸 Prelievo registrato (ID: {donation_id})\nUtente: {message.author.mention}\nImporto: **{auec:,} aUEC**\nCausale: {note if note else '(nessuna)'}")
            except Exception:
                pass
    else:
        try:
            await message.reply(f"❌ Errore: {result.get('message', 'Errore sconosciuto')}")
        except Exception:
            pass

bot_instance = None  # Da valorizzare con l'istanza del bot

async def notify_transazione(request):
    data = await request.json()
    trans_id = data.get('id')
    #user_id = data.get('user_id')
    #username = data.get('username', f"<@{user_id}>")
    discord_id = data.get('discord_id')
    #segno = data.get('segno')
    auec = data.get('auec')
    conferma = data.get('conferma')
    note = data.get('note')
    data_str = data.get('data')
    action = data.get('action', 'conferma')

    # Usa la menzione Discord se discord_id è presente
    #if discord_id:
    #    mention = f"<@{discord_id}>"
    #else:
    #    mention = f"@{username}"
    mention = f"<@{discord_id}>" if discord_id else "Utente sconosciuto"

    if action == 'donazione':
        msg = (
            f"💸 Donazione registrata (ID: {trans_id})\n"
            f"Utente: {mention}\n"
            f"Importo: **{auec:,} aUEC**\n"
            f"Causale: {note if note else '(nessuna)'}\n"
            f"Data: {data_str}"
        )
    elif action == 'prelievo':
        msg = (
            f"💸 Prelievo registrato (ID: {trans_id})\n"
            f"Utente: {mention}\n"
            f"Importo: **{auec:,} aUEC**\n"
            f"Causale: {note if note else '(nessuna)'}\n"
            f"Data: {data_str}"
        )
    else:
        status = "ACCETTATA" if conferma == 1 else "RIFIUTATA"
        msg = (
            f"💸 Transazione {status} (ID: {trans_id})\n"
            f"Utente: {mention}\n"
            f"Importo: **{auec:,} aUEC**\n"
            f"Note: {note if note else '(nessuna)'}\n"
            f"Data: {data_str}"
        )

    # Invia su #banca
    BANK_CHANNEL_ID = os.getenv('BANK_CHANNEL_ID', '').strip()
    if bot_instance and bot_instance.guilds:
        for guild in bot_instance.guilds:
            channel = guild.get_channel(int(BANK_CHANNEL_ID)) if BANK_CHANNEL_ID and BANK_CHANNEL_ID.isdigit() else None
            if channel:
                await channel.send(msg)
    return web.json_response({'status': 'ok'})


async def notify_item(request):
    """Gestisce le notifiche per le operazioni sul magazzino items"""
    data = await request.json()
    item_id = data.get('id')
    item_name = data.get('item_name')
    #username = data.get('username')
    discord_id = data.get('discord_id')
    action = data.get('action')
    note = data.get('note', '')
    ceduto_user = data.get('ceduto_user')
    richiedente = data.get('richiedente')
    
    mention = f"<@{discord_id}>" if discord_id else None
    ceduto_mention = f"<@{ceduto_user}>" if ceduto_user else None
    richiedente_mention = f"<@{richiedente}>" if richiedente else None

    # Costruisci il messaggio in base all'azione
    if action == 'accettata':
        msg = (
            f"📦 Item ACCETTATO e stoccato (ID: {item_id})\n"
            f"Item: **{item_name}**\n"
            f"Donatore: {mention}\n"
            f"Hangar: {note if note else '(nessuno)'}"
        )
    elif action == 'rifiutata':
        msg = (
            f"❌ Item RIFIUTATO (ID: {item_id})\n"
            f"Item: **{item_name}**\n"
            f"Donatore: {mention}\n"
            f"Hangar: {note if note else '(nessuno)'}"
        )
    elif action == 'ceduto':
        msg = (
            f"✅ Item CEDUTO (ID: {item_id})\n"
            f"Item: **{item_name}**\n"
            f"Ceduto a: {ceduto_mention}\n"
            f"Donatore: {mention}\n"
            f"Hangar: {note if note else '(nessuno)'}"
        )
    elif action == 'richiesta_accettata':
        msg = (
            f"✅ Richiesta ACCETTATA (ID: {item_id})\n"
            f"Item: **{item_name}**\n"
            f"Richiedente: {richiedente_mention}\n"
            f"Donatore originale: {mention}\n"
            f"Hangar: {note if note else '(nessuno)'}"
        )
    elif action == 'richiesta_rifiutata':
        msg = (
            f"❌ Richiesta RIFIUTATA (ID: {item_id})\n"
            f"Item: **{item_name}**\n"
            f"Richiedente: {richiedente_mention}\n"
            f"Hangar: {note if note else '(nessuno)'}"
        )
    elif action == 'donazione':
        msg = (
            f"✅ Donazione Item (ID: {item_id})\n"
            f"Item: **{item_name}**\n"
            f"Donatore: {mention}\n"
            f"Hangar: {note if note else '(nessuno)'}"
        )
    elif action == 'richiesta':
        msg = (
            f"✅ Richiesta Item (ID: {item_id})\n"
            f"Item: **{item_name}**\n"
            f"Richiedente: {richiedente_mention}\n"
            f"Hangar: {note if note else '(nessuno)'}"
        )
    elif action == 'trasferito':
        msg = (
            f"✅ Trasferimento Item\n"
            #f"✅ Richiesta Item (ID: {item_id})\n"
            f"Item: **{item_name}**\n"
            f"magazziniere: {mention}\n"
            f"Hangar: {note if note else '(nessuno)'}"
        )
    else:
        msg = f"📦 Operazione magazzino (ID: {item_id}) - {action}"
    
    # Invia su #magazzino
    STOREHOUSE_CHANNEL_ID = os.getenv('STOREHOUSE_CHANNEL_ID', '').strip()
    if bot_instance and bot_instance.guilds:
        for guild in bot_instance.guilds:
            channel = guild.get_channel(int(STOREHOUSE_CHANNEL_ID)) if STOREHOUSE_CHANNEL_ID and STOREHOUSE_CHANNEL_ID.isdigit() else None
            if channel:
                await channel.send(msg)
    
    return web.json_response({'status': 'ok'})



