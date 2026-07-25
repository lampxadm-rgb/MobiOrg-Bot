import discord
from discord.ui import View, Button
from discord.ext import tasks
from aiohttp import web
import base64
from datetime import datetime, timezone, timedelta
import traceback
import os
import logging
import io
from urllib.parse import quote
from urllib.parse import urlparse
import asyncio

import api_client
from guild_routing import routing_manager
from guild_config import GuildConfig
import collab_events

bot_instance = None
# Per-guild event channel cache: {guild_id: {'channels': [...], 'fetched_at': datetime}}
_guild_channel_cache: dict[int, dict] = {}

# Verbose debugging for embed/attachments toggling.
# Enable with: DISCORD_EMBED_DEBUG=1
_DISCORD_EMBED_DEBUG = os.getenv('DISCORD_EMBED_DEBUG', '0').strip().lower() in ('1', 'true', 'yes', 'on')
_log = logging.getLogger(__name__)


def _guess_attachment_filename_from_embed(embed: discord.Embed | None) -> str | None:
    """If the embed image URL points to Discord's attachments CDN, extract the filename.

    This helps when `msg.attachments` is temporarily empty (partial message payload)
    but the embed still points at an uploaded attachment.
    """
    if not embed:
        return None
    try:
        url = (getattr(getattr(embed, 'image', None), 'url', None) or '').strip()
    except Exception:
        return None

    if not url:
        return None
    if url.startswith('attachment://'):
        fn = url[len('attachment://'):].strip()
        return fn or None

    try:
        parsed = urlparse(url)
        path = parsed.path or ''
        # Typical: /attachments/<channel_id>/<attachment_id>/<filename>
        if '/attachments/' not in path:
            return None
        filename = path.rsplit('/', 1)[-1]
        filename = filename.strip()
        if not filename:
            return None
        lower = filename.lower()
        if lower.endswith(('.png', '.jpg', '.jpeg', '.gif', '.webp')):
            return filename
        return None
    except Exception:
        return None


def _find_image_attachment_filename(msg: discord.Message, embed: discord.Embed | None = None) -> str | None:
    for a in getattr(msg, 'attachments', []) or []:
        fn = (getattr(a, 'filename', '') or '').strip()
        ct = (getattr(a, 'content_type', '') or '').lower()
        if ct.startswith('image/') or fn.lower().endswith(('.png', '.jpg', '.jpeg', '.gif', '.webp')):
            return fn or None
    return _guess_attachment_filename_from_embed(embed)

# Discord REST rate limits can be hit when many users click buttons quickly,
# because every click triggers a message edit (PATCH). We throttle edits per-message
# to reduce bursts and add a small 429 retry/backoff for safety.
_MESSAGE_EDIT_MIN_INTERVAL_S = float(os.getenv('MESSAGE_EDIT_MIN_INTERVAL_S', '1.2'))
_message_edit_locks: dict[tuple[int, int], asyncio.Lock] = {}
_message_last_edit_ts: dict[tuple[int, int], float] = {}


def _message_key(message: discord.Message) -> tuple[int, int]:
    return (int(message.channel.id), int(message.id))


def _get_message_lock(key: tuple[int, int]) -> asyncio.Lock:
    lock = _message_edit_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _message_edit_locks[key] = lock
    return lock


async def _safe_message_edit(message: discord.Message, **kwargs):
    trace = kwargs.pop('_trace', None)

    # Compatibility layer:
    # In this codebase/runtime, Message.edit() does NOT accept `file=` or `files=`.
    # It accepts `attachments=` (which can contain Attachment objects to keep AND File objects to upload).
    upload_files: list[discord.File] = []
    if 'file' in kwargs:
        f = kwargs.pop('file')
        if f is not None:
            upload_files.append(f)

    if 'files' in kwargs:
        files_val = kwargs.pop('files')
        if files_val is not None:
            upload_files.extend(list(files_val))

    if upload_files:
        existing_attachments = kwargs.get('attachments')
        if existing_attachments is None:
            kwargs['attachments'] = upload_files
        else:
            # Merge keep-attachments + new uploads.
            kwargs['attachments'] = list(existing_attachments) + upload_files
    key = _message_key(message)
    lock = _get_message_lock(key)

    def _attachments_summary(atts):
        out = []
        for a in atts or []:
            try:
                out.append({
                    'id': getattr(a, 'id', None),
                    'filename': getattr(a, 'filename', None),
                    'size': getattr(a, 'size', None),
                    'content_type': getattr(a, 'content_type', None),
                })
            except Exception:
                continue
        return out

    def _embed_summary(e: discord.Embed | None):
        if not e:
            return None
        try:
            img = getattr(getattr(e, 'image', None), 'url', None)
            thumb = getattr(getattr(e, 'thumbnail', None), 'url', None)
            return {
                'title': getattr(e, 'title', None),
                'url': getattr(e, 'url', None),
                'image_url': img,
                'thumbnail_url': thumb,
                'fields': len(getattr(e, 'fields', []) or []),
            }
        except Exception:
            return {'error': 'embed_summary_failed'}

    def _log_state(phase: str, msg: discord.Message, embed_for_log: discord.Embed | None = None, extra: dict | None = None):
        if not _DISCORD_EMBED_DEBUG:
            return
        try:
            emb = embed_for_log
            if emb is None and getattr(msg, 'embeds', None):
                emb = msg.embeds[0] if msg.embeds else None
            payload = {
                'trace': trace,
                'phase': phase,
                'channel_id': getattr(getattr(msg, 'channel', None), 'id', None),
                'message_id': getattr(msg, 'id', None),
                'embeds': len(getattr(msg, 'embeds', []) or []),
                'attachments': _attachments_summary(getattr(msg, 'attachments', []) or []),
                'embed': _embed_summary(emb),
            }
            if extra:
                payload.update(extra)
            _log.info(f"[EMBED_DEBUG] {payload}")
        except Exception:
            # Never fail edits due to debugging.
            pass

    async with lock:
        loop = asyncio.get_running_loop()
        now = loop.time()
        last = _message_last_edit_ts.get(key)
        if last is not None and _MESSAGE_EDIT_MIN_INTERVAL_S > 0:
            wait_s = _MESSAGE_EDIT_MIN_INTERVAL_S - (now - last)
            if wait_s > 0:
                await asyncio.sleep(wait_s)

        for attempt in range(3):
            try:
                embed_kw = kwargs.get('embed')
                files_kw = kwargs.get('files')
                attachments_kw = kwargs.get('attachments')
                _log_state(
                    'before_edit',
                    message,
                    embed_for_log=embed_kw,
                    extra={
                        'attempt': attempt + 1,
                        'edit_keys': sorted(list(kwargs.keys())),
                        'files_count': len(files_kw or []),
                        'attachments_param_count': None if attachments_kw is None else len(attachments_kw or []),
                        'attachments_param': _attachments_summary(attachments_kw) if attachments_kw is not None else None,
                    },
                )
                result = await message.edit(**kwargs)
                _message_last_edit_ts[key] = asyncio.get_running_loop().time()

                _log_state('after_edit_return', result, embed_for_log=embed_kw)
                if _DISCORD_EMBED_DEBUG:
                    try:
                        refetched = await result.channel.fetch_message(result.id)
                        _log_state('after_edit_refetch', refetched)
                    except Exception as e:
                        _log_state('after_edit_refetch_failed', result, extra={'error': str(e)})
                return result
            except discord.HTTPException as e:
                # Handle hard 429s defensively. discord.py retries some 429s internally,
                # but we still occasionally see failures when multiple edits stack up.
                if getattr(e, 'status', None) == 429:
                    retry_after = None
                    try:
                        retry_after_hdr = getattr(getattr(e, 'response', None), 'headers', {}).get('Retry-After')
                        if retry_after_hdr is not None:
                            retry_after = float(retry_after_hdr)
                    except Exception:
                        retry_after = None

                    if retry_after is None:
                        retry_after = min(8.0, 1.5 * (2 ** attempt))

                    logging.warning(
                        f"Rate limited editing message {key[1]} in channel {key[0]} (429). "
                        f"Retrying in {retry_after:.2f}s (attempt {attempt + 1}/3)."
                    )
                    await asyncio.sleep(retry_after)
                    continue
                raise


def _escape_md(text: object) -> str:
    if text is None:
        return ''
    return discord.utils.escape_markdown(str(text), as_needed=True)


def _chunk_list(items, max_len=1024) -> list[str]:
    """Chunks a list of strings into multiple strings, each <= max_len. Applies markdown escaping."""
    if not items:
        return ['Nessuno']
    safe_items = [_escape_md(x) for x in items if x is not None]
    if not safe_items:
        return ['Nessuno']
    
    chunks = []
    current_chunk = []
    current_len = 0
    for item in safe_items:
        # +1 for newline character
        if current_len + len(item) + 1 > max_len and current_chunk:
            chunks.append('\n'.join(current_chunk))
            current_chunk = [item]
            current_len = len(item) + 1
        else:
            current_chunk.append(item)
            current_len += len(item) + 1
            
    if current_chunk:
        chunks.append('\n'.join(current_chunk))
    return chunks

def _mention_from_id(discord_id: object) -> str | None:
    if discord_id is None:
        return None
    try:
        did = int(discord_id)
    except Exception:
        return None
    return f"<@{did}>"


def _display_user_from_dict(d: dict, *, name_key: str) -> str:
    # Always render plain text names (no Discord mentions).
    for key in (name_key, 'name', 'user_name', 'user', 'display_name', 'discord_nick', 'discord_name'):
        val = d.get(key) if isinstance(d, dict) else None
        if val:
            return _escape_md(val)
    return 'Unknown'

def generate_google_calendar_link(name, start_dt, end_dt, description, location):
    base = "https://www.google.com/calendar/render?action=TEMPLATE"
    fmt = "%Y%m%dT%H%M%SZ"
    
    # Ensure UTC
    if start_dt.tzinfo is None:
        start_dt = start_dt.replace(tzinfo=timezone.utc)
    else:
        start_dt = start_dt.astimezone(timezone.utc)
        
    if end_dt:
        if end_dt.tzinfo is None:
            end_dt = end_dt.replace(tzinfo=timezone.utc)
        else:
            end_dt = end_dt.astimezone(timezone.utc)
    else:
        end_dt = start_dt + timedelta(hours=1)

    start_str = start_dt.strftime(fmt)
    end_str = end_dt.strftime(fmt)
    
    link = f"{base}&text={quote(name)}&dates={start_str}/{end_str}&details={quote(description)}&location={quote(location or '')}"
    return link

async def send_signup_to_site(guild_config: GuildConfig, discord_id, message_id, status, user_data=None, force_expired=False):
    """Send a signup update to the org container for this guild.

    Uses per-guild portal endpoint + bot_secret from guild_config.
    """
    payload = {
        'discord_id': discord_id,
        'message_id': str(message_id),
        'status': status,
        'force_expired': force_expired
    }
    if user_data:
        payload['user_data'] = user_data

    data = await api_client.api_post(
        guild_config.portal_host_internal, guild_config.portal_port_internal, '/api/bot/event-signup',
        payload=payload, secret=guild_config.bot_secret, org_tag=guild_config.org_tag,
        timeout_total=10,
    )
    if data is None:
        logging.error(f"[{guild_config.slug}] Exception sending signup: network/timeout error")
    return data


def _rebuild_event_embed(msg: discord.Message, res: dict, *, trace: str = '') -> discord.Embed | None:
    """Rebuild the event embed fields from a signup/refresh API response.

    Shared by EventView.handle_click, update_event_message_internal, and test.py commands.
    Returns the modified embed, or None if the message has no embeds.
    """
    if not msg.embeds:
        return None

    embed = msg.embeds[0]

    # Keep image as embed image (big, below fields) and avoid duplicates.
    image_filename = _find_image_attachment_filename(msg, embed)
    if image_filename:
        embed.set_image(url=f"attachment://{image_filename}")
        embed.set_thumbnail(url=None)
    else:
        if embed.thumbnail and getattr(embed.thumbnail, 'url', None):
            embed.set_image(url=None)

    accepted_list = res.get('accepted', [])
    maybe_list = res.get('maybe', [])
    declined_list = res.get('declined', [])

    # Filter out dynamic fields, keep static ones (useful_vehicles etc.)
    new_fields = []
    is_squad_section = False

    for f in embed.fields:
        name_lower = f.name.lower()

        if "partecipano" in name_lower or "forse" in name_lower or "declinano" in name_lower:
            is_squad_section = False
            continue
        if "assegnazioni" in name_lower:
            is_squad_section = False
            continue
        if "squadre" in name_lower:
            is_squad_section = True
            continue
        if "veicoli richiesti" in name_lower:
            continue

        if f.name.startswith("🛡️"):
            continue
        if f.name == "\u200b":
            continue
        if is_squad_section:
            continue

        new_fields.append(f)

    embed.clear_fields()
    for f in new_fields:
        embed.add_field(name=f.name, value=f.value, inline=f.inline)

    useful_vehicles = res.get('useful_vehicles')
    if useful_vehicles:
        embed.add_field(name="🚜 Veicoli Richiesti", value=_escape_md(useful_vehicles), inline=False)

    if res.get('allow_join', True):
        acc_chunks = _chunk_list(accepted_list)
        for i, chunk in enumerate(acc_chunks):
            t_name = f"✅ Partecipano ({len(accepted_list)})" if i == 0 else "✅ (cont.)"
            embed.add_field(name=t_name, value=chunk, inline=True)

    if res.get('allow_maybe'):
        maybe_chunks = _chunk_list(maybe_list)
        for i, chunk in enumerate(maybe_chunks):
            t_name = f"🤔 Forse ({len(maybe_list)})" if i == 0 else "🤔 (cont.)"
            embed.add_field(name=t_name, value=chunk, inline=True)

    if res.get('allow_decline', True):
        dec_chunks = _chunk_list(declined_list)
        for i, chunk in enumerate(dec_chunks):
            t_name = f"❌ Declinano ({len(declined_list)})" if i == 0 else "❌ (cont.)"
            embed.add_field(name=t_name, value=chunk, inline=True)

    squads = res.get('squads')
    if squads:
        embed.add_field(name="\u200b", value="\u200b", inline=True)
        squads_list = list(squads or [])
        for idx, sq in enumerate(squads_list):
            lines = []
            sorted_members = sorted(sq['members'], key=lambda x: bool(x.get('is_leader')), reverse=True)
            for m in sorted_members:
                icon = "👑 " if m.get('is_leader') else "• "
                name = _display_user_from_dict(m, name_key='name')
                set_label = str((m.get('set_name') or '')).strip()
                if set_label:
                    lines.append(f"{icon}{name} ({_escape_md(set_label)})")
                else:
                    lines.append(f"{icon}{name}")
            val = '\n'.join(lines) if lines else "Nessun membro"
            s_name = _escape_md(sq.get('name'))
            embed.add_field(name=f"🛡️ **{s_name}**", value=val, inline=True)
            if (idx % 2) == 1:
                embed.add_field(name="\u200b", value="\u200b", inline=True)

    assignments = res.get('assignments')
    if assignments:
        assign_lines = []
        for a in assignments:
            if isinstance(a, dict):
                u = _display_user_from_dict(a, name_key='user_name')
            else:
                u = _escape_md('Unknown')
            v = _escape_md(a.get('vehicle_name', a.get('vehicle', 'Unknown')))
            l = _escape_md(a.get('location_name', a.get('location', 'Unknown')))
            assign_lines.append(f"**{u}**: {v} @ {l}")
        embed.add_field(name="🚀 Assegnazioni", value='\n'.join(assign_lines), inline=False)

    return embed


async def _apply_event_embed_edit(msg: discord.Message, embed: discord.Embed, *, trace: str = ''):
    """Apply the rebuilt embed to the message, preserving existing attachments."""
    attachments_to_keep = list(getattr(msg, 'attachments', []) or [])
    if attachments_to_keep:
        await _safe_message_edit(
            msg,
            embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
            attachments=attachments_to_keep,
            _trace=trace,
        )
    else:
        await _safe_message_edit(
            msg,
            embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
            _trace=trace,
        )


class EventView(View):
    def __init__(self, allow_join=True, allow_maybe=False, allow_decline=True, allow_remove=True):
        super().__init__(timeout=None)
        
        if allow_join:
            btn_join = discord.ui.Button(label="Partecipa", style=discord.ButtonStyle.green, custom_id="event_join")
            btn_join.callback = self.join_button
            self.add_item(btn_join)
            
        if allow_maybe:
            btn_maybe = discord.ui.Button(label="Forse", style=discord.ButtonStyle.blurple, custom_id="event_maybe")
            btn_maybe.callback = self.maybe_button
            self.add_item(btn_maybe)

        if allow_decline:
            btn_decl = discord.ui.Button(label="Declina", style=discord.ButtonStyle.red, custom_id="event_decline")
            btn_decl.callback = self.decline_button
            self.add_item(btn_decl)
            
        if allow_remove:
            btn_rem = discord.ui.Button(label="Annulla", style=discord.ButtonStyle.grey, custom_id="event_remove")
            btn_rem.callback = self.remove_button
            self.add_item(btn_rem)

    async def join_button(self, interaction: discord.Interaction):
        await self.handle_click(interaction, "accepted")
        
    async def maybe_button(self, interaction: discord.Interaction):
        await self.handle_click(interaction, "maybe")

    async def decline_button(self, interaction: discord.Interaction):
        await self.handle_click(interaction, "declined")
        
    async def remove_button(self, interaction: discord.Interaction):
        await self.handle_click(interaction, "removed")

    async def handle_click(self, interaction: discord.Interaction, status):
        try:
            await interaction.response.defer()
        except discord.NotFound:
            logging.warning(f"Interaction {interaction.id} not found or expired. Ignoring. (Network timeout or duplicate process?)")
            return
        except Exception as e:
            logging.error(f"Error deferring interaction {interaction.id}: {e}")
            return
        
        user_data = {
            'name': interaction.user.name,
            'display_name': interaction.user.display_name,
            'nick': interaction.user.nick if hasattr(interaction.user, 'nick') else None,
            'roles': [{'id': r.id, 'name': r.name} for r in interaction.user.roles if r.name != '@everyone'] if hasattr(interaction.user, 'roles') else []
        }
        
        trace = f"click:{getattr(interaction, 'id', None)}:{interaction.message.id}:{interaction.user.id}:{status}"

        # Refetch message removed for performance.
        # We rely on interaction.message and robust attachment guessing.
        msg = interaction.message

        if _DISCORD_EMBED_DEBUG:
            try:
                e0 = msg.embeds[0] if msg.embeds else None
                _log.info(
                    f"[EMBED_DEBUG] {{'trace': '{trace}', 'phase': 'click_refetch', "
                    f"'channel_id': {getattr(interaction.channel, 'id', None)}, 'message_id': {msg.id}, "
                    f"'attachments_count': {len(getattr(msg, 'attachments', []) or [])}, "
                    f"'embed_image_url': '{getattr(getattr(e0, 'image', None), 'url', None)}', "
                    f"'embed_thumbnail_url': '{getattr(getattr(e0, 'thumbnail', None), 'url', None)}'}}"
                )
            except Exception:
                pass

        # Derive guild config from the interaction's guild_id (works for persistent views across restarts)
        gc = routing_manager.get(interaction.guild_id) if interaction.guild_id else None
        if gc is None:
            await interaction.followup.send("Errore: guild non gestita dal bot.", ephemeral=True)
            return

        res = await send_signup_to_site(gc, interaction.user.id, msg.id, status, user_data)
        
        if res and res.get('status') == 'ok':
            try:
                embed = _rebuild_event_embed(msg, res, trace=trace)
                if embed is None:
                    await interaction.followup.send("Errore: il messaggio evento non contiene embed.", ephemeral=True)
                    return
                await _apply_event_embed_edit(msg, embed, trace=trace)
            except Exception as e:
                logging.error(f"Failed to edit event message after signup (message_id={msg.id}): {e}")

            # Cross-org collaboration: refresh the participating-orgs header
            # above the embed (participant counts may have changed). Best-effort.
            share_id = res.get('collab_share_id')
            if share_id and interaction.guild_id:
                try:
                    guild_obj = bot_instance.get_guild(interaction.guild_id) if bot_instance else None
                    if guild_obj is not None:
                        await collab_events.refresh_header_for(
                            bot_instance, guild_obj, int(msg.channel.id), int(msg.id), int(share_id),
                            self_slug=gc.slug,
                            self_org_name=None,
                        )
                except Exception as e:
                    logging.warning(f"collab header refresh after signup failed (share {share_id}): {e}")
        else:
            if res is None:
                # Network/timeout error — site unreachable
                error_msg = "Errore di rete: il sito non è raggiungibile. Riprova tra qualche minuto."
            else:
                # HTTP error response from the site
                error_msg = f"Errore dal sito: {res.get('message', 'Errore sconosciuto')}"
            await interaction.followup.send(error_msg, ephemeral=True)

async def fetch_event_channels(guild_config: GuildConfig) -> list[str]:
    """Fetch event channels for a specific guild from its org container."""
    data = await api_client.api_post(
        guild_config.portal_host_internal, guild_config.portal_port_internal, '/api/bot/event-channels',
        secret=guild_config.bot_secret, org_tag=guild_config.org_tag,
        timeout_total=10,
    )
    if data and data.get('status') == 'ok':
        channels = data.get('channels', [])
        _guild_channel_cache[guild_config.guild_id] = {
            'channels': channels,
            'fetched_at': datetime.now(),
        }
        logging.info(f"[{guild_config.slug}] Updated event channels cache: {len(channels)} channels found.")
        return channels
    elif data is not None:
        logging.error(f"[{guild_config.slug}] Error fetching channels: {data.get('http_status', 'unknown')}")
    return []

# Cleanup task — iterates all managed guilds
@tasks.loop(seconds=300)
async def cleanup_expired_events_task():
    """Scan all managed guilds for expired event messages and delete them."""
    try:
        if not bot_instance or not bot_instance.is_ready():
            return

        for gc in routing_manager.all_guilds():
            try:
                await _cleanup_guild(gc)
            except Exception as e:
                logging.error(f"[{gc.slug}] Error in cleanup for guild {gc.guild_id}: {e}")
    except Exception as ie:
        logging.error(f"CRITICAL ERROR in cleanup_expired_events_task (task loop preserved): {ie}")
        traceback.print_exc()


async def _cleanup_guild(gc: GuildConfig):
    """Clean up expired event messages for a single guild."""
    guild = bot_instance.get_guild(gc.guild_id)
    if not guild:
        return

    # Per-guild channel cache
    cache_entry = _guild_channel_cache.get(gc.guild_id)
    should_refresh = False
    if not cache_entry or not cache_entry.get('channels'):
        should_refresh = True
    elif cache_entry.get('fetched_at') and (datetime.now() - cache_entry['fetched_at'] > timedelta(hours=12)):
        should_refresh = True

    if should_refresh:
        channels = await fetch_event_channels(gc)
    else:
        channels = cache_entry.get('channels', [])

    if not channels:
        if _DISCORD_EMBED_DEBUG:
            logging.info(f"[{gc.slug}] [CLEANUP] No event channels in cache.")
        return

    if _DISCORD_EMBED_DEBUG:
        logging.info(f"[{gc.slug}] [CLEANUP] Starting cleanup. Channels: {channels}")

    for cid in channels:
        try:
            channel_id = int(cid)
        except ValueError:
            continue

        channel = guild.get_channel(channel_id)
        if not channel:
            if _DISCORD_EMBED_DEBUG:
                logging.warning(f"[{gc.slug}] [CLEANUP] Channel ID {channel_id} not reachable in guild.")
            continue

        if _DISCORD_EMBED_DEBUG:
            logging.info(f"[{gc.slug}] [CLEANUP] Scanning channel {channel.name} (ID: {channel_id}) for expired events.")

        try:
            async for message in channel.history(limit=50):
                if message.author != bot_instance.user:
                    continue
                if not message.embeds:
                    continue

                embed = message.embeds[0]
                if not embed.title or not embed.title.startswith("📅"):
                    continue

                event_id = None
                if embed.url:
                    parts = embed.url.split('/')
                    if 'events' in parts:
                        try:
                            event_id = int(parts[-1])
                        except ValueError:
                            pass

                should_delete = False

                if event_id:
                    try:
                        event = await guild.fetch_scheduled_event(event_id)
                        if event.end_time:
                            cleanup_delay = gc.event_cleanup_delay_hours
                            now_utc = datetime.now(timezone.utc)
                            cleanup_threshold = event.end_time + timedelta(hours=cleanup_delay)

                            if cleanup_threshold < now_utc:
                                should_delete = True
                                if _DISCORD_EMBED_DEBUG:
                                    logging.info(f"[{gc.slug}] [CLEANUP] Event {event_id} expired. DELETE.")
                            else:
                                if _DISCORD_EMBED_DEBUG:
                                    logging.info(f"[{gc.slug}] [CLEANUP] Event {event_id} still valid. KEEP.")
                        elif event.status in [discord.EventStatus.completed, discord.EventStatus.canceled]:
                            should_delete = True
                            if _DISCORD_EMBED_DEBUG:
                                logging.info(f"[{gc.slug}] [CLEANUP] Event {event_id} no end_time, status {event.status}. DELETE.")
                    except discord.NotFound:
                        should_delete = True
                        if _DISCORD_EMBED_DEBUG:
                            logging.info(f"[{gc.slug}] [CLEANUP] Event {event_id} not found on Discord. DELETE message.")
                    except Exception as e:
                        logging.error(f"[{gc.slug}] Error fetching event {event_id}: {e}")

                if should_delete:
                    try:
                        await message.delete()
                        logging.info(f"[{gc.slug}] Deleted expired event message {message.id} for event {event_id}")
                    except Exception as e:
                        logging.error(f"[{gc.slug}] Error deleting message {message.id}: {e}")
        except Exception as e:
            logging.error(f"[{gc.slug}] Error in cleanup loop for channel {channel_id}: {e}")

def setup(bot):
    # Register the view with all buttons enabled so listeners correctly hook to all custom_ids
    bot.add_view(EventView(allow_join=True, allow_maybe=True, allow_decline=True, allow_remove=True))

    @bot.event
    async def on_resumed():
        global _guild_channel_cache
        logging.info("Shard resumed: invalidating event channels cache.")
        _guild_channel_cache.clear()

    if not cleanup_expired_events_task.is_running():
        cleanup_expired_events_task.start()

    # Start the cross-org header sync task (loads persisted header mappings).
    try:
        collab_events.setup_collab_header_task(bot)
    except Exception as e:
        logging.warning(f"Could not start collab header sync task: {e}")

async def create_scheduled_event(request):
    if not bot_instance:
        return web.json_response({'error': 'Bot not initialized'}, status=500)

    try:
        data = await request.json()
        gc: GuildConfig = request['guild_config']
        guild = bot_instance.get_guild(gc.guild_id)
        if not guild:
            return web.json_response({'error': 'Guild not found'}, status=404)

        try:
            start_time = datetime.fromisoformat(data['start_time'])
            end_time = datetime.fromisoformat(data['end_time']) if data.get('end_time') else None
        except ValueError:
            return web.json_response({'error': 'Invalid date format'}, status=400)
        
        image_bytes = None
        if 'image' in data and data['image']:
            try:
                img_str = data['image']
                if ',' in img_str: img_str = img_str.split(',')[1]
                image_bytes = base64.b64decode(img_str)
            except Exception: pass

        entity_type_val = int(data.get('entity_type', 3))
        entity_type = discord.EntityType(entity_type_val)
        privacy_level = discord.PrivacyLevel.guild_only
        
        event_name = data['name']
        cat_name = data.get('category_name')
        if cat_name:
            event_name = f"[{cat_name}] {event_name}"
            if len(event_name) > 100:
                event_name = event_name[:97] + "..."

        event_desc = data.get('description', '')
        if len(event_desc) > 1000:
            event_desc = event_desc[:995] + "..."
            
        kwargs = {
            'name': event_name,
            'description': event_desc,
            'start_time': start_time,
            'end_time': end_time,
            'entity_type': entity_type,
            'privacy_level': privacy_level
        }
        
        if image_bytes:
            kwargs['image'] = image_bytes
        
        if entity_type == discord.EntityType.voice or entity_type == discord.EntityType.stage_instance:
            channel = None
            if 'channel_id' in data and data['channel_id']:
                channel = guild.get_channel(int(data['channel_id']))
            if not channel: return web.json_response({'error': 'Voice/Stage channel required'}, status=400)
            kwargs['channel'] = channel
            # Discord API requires 'location' to be missing or None for Voice channels, 
            # but sometimes passing it as None explicitly helps or hurts depending on library version.
            # discord.py handles this if we pass 'channel'.
            
        elif entity_type == discord.EntityType.external:
            location = data.get('location', 'Da definire')
            if not location: location = 'Da definire'
            kwargs['location'] = location
            # IMPORTANT: For external events, end_time is REQUIRED by Discord API
            if not end_time:
                return web.json_response({'error': 'End time is required for external events'}, status=400)

        event = await guild.create_scheduled_event(**kwargs)
        
        # Create Embed Message
        announce_channel_id = data.get('announce_channel_id')
        announce_channel = None

        if announce_channel_id:
            logging.info(f"Using dynamic announce_channel_id: {announce_channel_id}")
            if not announce_channel:
                announce_channel = guild.get_channel(int(announce_channel_id))
        
        if not announce_channel:
            # Fallback to first text channel if configured channel is not found
            announce_channel = guild.text_channels[0]

        message_id = None
        channel_id = None
        
        if announce_channel:
            # Prepare Description with Date, Countdown and Google Link
            ts_start = int(start_time.timestamp())
            date_str = f"<t:{ts_start}:F>"
            if end_time:
                ts_end = int(end_time.timestamp())
                date_str += f" - <t:{ts_end}:t>"
            
            google_link = generate_google_calendar_link(data['name'], start_time, end_time, data.get('description', ''), location if 'location' in locals() else '')
            
            desc_text = f"**{date_str}** [[Add to Google]]({google_link})\n"
            desc_text += f"🕒 <t:{ts_start}:R>\n"
            
            if location := data.get('location'):
                if location != 'Da definire':
                    desc_text += f"📍 **Luogo:** {location}\n"

            desc_text += "\n" + data.get('description', '')
            
            if len(desc_text) > 4000:
                desc_text = desc_text[:3995] + "..."

            embed = discord.Embed(title=f"📅 {event_name}", description=desc_text, color=0x00ff00)
            
            # Location is now in description
            
            if useful_vehicles := data.get('useful_vehicles'):
                embed.add_field(name="🚜 Veicoli Richiesti", value=useful_vehicles, inline=False)

            if data.get('allow_join', True):
                embed.add_field(name="✅ Partecipano (0)", value="Nessuno", inline=True)
            if data.get('allow_maybe', False):
                embed.add_field(name="🤔 Forse (0)", value="Nessuno", inline=True)
            if data.get('allow_decline', True):
                embed.add_field(name="❌ Declinano (0)", value="Nessuno", inline=True)
            
            if event.url:
                embed.url = event.url
            
            view = EventView(
                allow_join=data.get('allow_join', True),
                allow_maybe=data.get('allow_maybe', False),
                allow_decline=data.get('allow_decline', True),
                allow_remove=data.get('allow_remove', True)
            )

            if image_bytes:
                f = discord.File(io.BytesIO(image_bytes), filename="image.png")
                embed.set_image(url="attachment://image.png")
                embed.set_thumbnail(url=None)
                msg = await announce_channel.send(embed=embed, file=f, view=view)
            else:
                msg = await announce_channel.send(embed=embed, view=view)

            if _DISCORD_EMBED_DEBUG:
                try:
                    _log.info(
                        f"[EMBED_DEBUG] {{'trace': 'create:{event.id}:{msg.channel.id}:{msg.id}', 'phase': 'after_send', "
                        f"'has_image': {bool(image_bytes)}, 'attachments_count': {len(getattr(msg, 'attachments', []) or [])}, "
                        f"'embed_image_url': '{getattr(getattr(embed, 'image', None), 'url', None)}'}}"
                    )
                except Exception:
                    pass
            
            message_id = str(msg.id)
            channel_id = str(announce_channel.id)

        # Cross-org collaboration: if this event is shared, send/refresh the
        # participating-orgs header message above the embed. Best-effort —
        # never blocks the publish response.
        collab_share_id = data.get('collab_share_id')
        if collab_share_id and message_id and channel_id:
            try:
                await collab_events.refresh_header_for(
                    bot_instance, guild, int(channel_id), int(message_id), int(collab_share_id),
                    self_slug=gc.slug,
                    self_org_name=None,
                )
            except Exception as e:
                logging.warning(f"[{gc.slug}] collab header send failed (share {collab_share_id}): {e}")

        return web.json_response({
            'success': True, 
            'event_id': str(event.id), 
            'url': event.url,
            'message_id': message_id,
            'channel_id': channel_id
        })

    except Exception as e:
        traceback.print_exc()
        return web.json_response({'error': str(e)}, status=500)

async def edit_scheduled_event(request):
    if not bot_instance:
        return web.json_response({'error': 'Bot not initialized'}, status=500)

    try:
        data = await request.json()
        discord_event_id = data.get('discord_event_id')
        if not discord_event_id:
            return web.json_response({'error': 'Missing discord_event_id'}, status=400)

        gc: GuildConfig = request['guild_config']
        guild = bot_instance.get_guild(gc.guild_id)
        if not guild:
            return web.json_response({'error': 'Guild not found'}, status=404)

        # Fetch existing event
        try:
            # Try to get from cache first to save API call
            event = guild.get_scheduled_event(int(discord_event_id))
            if not event:
                event = await guild.fetch_scheduled_event(int(discord_event_id))
        except discord.NotFound:
            return web.json_response({'error': 'Event not found on Discord'}, status=404)

        # Prepare updates
        kwargs = {}
        
        if 'name' in data:
            event_name = data['name']
            cat_name = data.get('category_name')
            if cat_name:
                event_name = f"[{cat_name}] {event_name}"
                if len(event_name) > 100:
                    event_name = event_name[:97] + "..."
            kwargs['name'] = event_name

        if 'description' in data: 
            desc_text = data.get('description', '')
            if len(desc_text) > 1000:
                desc_text = desc_text[:995] + "..."
            kwargs['description'] = desc_text
        
        if 'start_time' in data:
            try:
                kwargs['start_time'] = datetime.fromisoformat(data['start_time'])
            except ValueError: pass
            
        if 'end_time' in data and data['end_time']:
            try:
                kwargs['end_time'] = datetime.fromisoformat(data['end_time'])
            except ValueError: pass
        
        # Handle Image Update
        if 'image' in data:
            if data['image']:
                try:
                    img_str = data['image']
                    if ',' in img_str: img_str = img_str.split(',')[1]
                    kwargs['image'] = base64.b64decode(img_str)
                except Exception: pass
            else:
                # If explicitly null/empty, maybe remove image? Discord API allows setting image to None?
                # kwargs['image'] = None # Not sure if this works, let's test or skip
                pass

        # Handle Location and Entity Type
        if 'entity_type' in data:
            entity_type_val = int(data['entity_type'])
            entity_type = discord.EntityType(entity_type_val)
            kwargs['entity_type'] = entity_type
            
            if entity_type == discord.EntityType.voice or entity_type == discord.EntityType.stage_instance:
                if 'channel_id' in data and data['channel_id']:
                    kwargs['channel'] = guild.get_channel(int(data['channel_id']))
                # when switching to voice/stage, location should be cleared or omitted based on discord.py rules
                kwargs['location'] = None
            elif entity_type == discord.EntityType.external:
                loc = data.get('location', event.location)
                kwargs['location'] = loc if loc else 'Da definire'
                kwargs['channel'] = None
        else:
            if 'location' in data:
                kwargs['location'] = data['location']
            
        # Apply edits to Scheduled Event
        if kwargs:
            await event.edit(**kwargs)
            
        # Update Announcement Message if exists
        if 'discord_channel_id' in data and 'discord_message_id' in data:
            trace = f"edit:{discord_event_id}:{data.get('discord_channel_id')}:{data.get('discord_message_id')}"
            # Reuse update_event_message_internal logic
            # We need to construct a data object that matches what refresh_event expects
            # But we also need to make sure we have the updated description/title/image/time
            
            # The data passed to edit_scheduled_event should ideally contain everything needed for the embed too
            # including roster, squads, assignments if we want to preserve them.
            
            # Let's assume the caller passes full state in 'roster', 'squads', 'assignments'
            # If not passed, we might wipe them out if we use update_event_message_internal blindly.
            # So the PHP side MUST pass them.
            
            # We need to inject the updated fields into the data object for update_event_message_internal?
            # Actually update_event_message_internal reads from 'data' passed to it.
            # It reads 'roster', 'assignments', 'squads', 'useful_vehicles'.
            # It DOES NOT read title/desc/time from data, it reads them from the EXISTING embed and only updates the fields!
            # Wait, let me check update_event_message_internal again.
            
            # update_event_message_internal:
            # "embed = msg.embeds[0]"
            # It filters fields and re-adds roster/squads.
            # It DOES NOT update Title, Description, Time in the embed!
            
            # So we need to manually update the embed header fields here.
            
            channel = guild.get_channel(int(data['discord_channel_id']))
            if channel:
                try:
                    msg = await channel.fetch_message(int(data['discord_message_id']))
                    embed = msg.embeds[0]
                    
                    # Update Header Fields
                    if 'name' in data: 
                        embed_title = data['name']
                        cat_name = data.get('category_name')
                        if cat_name:
                            embed_title = f"[{cat_name}] {embed_title}"
                            if len(embed_title) > 100:
                                embed_title = embed_title[:97] + "..."
                        embed.title = f"📅 {embed_title}"
                    if 'description' in data or 'start_time' in data or 'location' in data:
                        # Rebuild description
                        # We need start_time/end_time/location/description
                        # If some are missing in data, we should use what's in event object (which we just updated or fetched)
                        
                        st = kwargs.get('start_time', event.start_time)
                        et = kwargs.get('end_time', event.end_time)
                        loc = kwargs.get('location', event.location)
                        desc = kwargs.get('description', event.description)
                        
                        ts_start = int(st.timestamp())
                        date_str = f"<t:{ts_start}:F>"
                        if et:
                            ts_end = int(et.timestamp())
                            date_str += f" - <t:{ts_end}:t>"
                        
                        google_link = generate_google_calendar_link(event.name, st, et, desc, loc)
                        
                        desc_text = f"**{date_str}** [[Add to Google]]({google_link})\n"
                        desc_text += f"🕒 <t:{ts_start}:R>\n"
                        
                        if loc and loc != 'Da definire':
                            desc_text += f"📍 **Luogo:** {loc}\n"

                        desc_text += "\n" + data.get('description', desc)
                        
                        if len(desc_text) > 4000:
                            desc_text = desc_text[:3995] + "..."
                            
                        embed.description = desc_text
                        
                    file_to_send = None
                    if 'image' in kwargs:
                        file_to_send = discord.File(io.BytesIO(kwargs['image']), filename="image.png")
                        embed.set_image(url="attachment://image.png")
                        embed.set_thumbnail(url=None)

                    # Save changes (Header + Image)
                    # NOTE: discord.py expects new uploads via `files=`.
                    # To replace/remove existing attachments we must pass `attachments=[]`.
                    if file_to_send:
                        # Single-step edit for performance:
                        # Replace all attachments with the new one.
                        # This clears old attachments and uploads the new file in one request.
                        embed.set_image(url="attachment://image.png")
                        embed.set_thumbnail(url=None)
                        await _safe_message_edit(msg, embed=embed, files=[file_to_send], attachments=[], _trace=trace)
                    else:
                        await _safe_message_edit(msg, embed=embed, _trace=trace)
                         
                    # Now update the dynamic fields (roster etc)
                    # We can call update_event_message_internal logic here or just let it be if data doesn't contain roster
                    # But user said "maintain consistency".
                    # If PHP sends roster/squads, we update them.
                    
                    if 'roster' in data:
                         # We can reuse the logic by calling update_event_message_internal but we need to pass 'channel_id' and 'message_id' in data
                         # data already has discord_channel_id, map it
                         data['channel_id'] = data['discord_channel_id']
                         data['message_id'] = data['discord_message_id']
                         
                         # Now call internal update for roster
                         await update_event_message_internal(guild, data)

                except Exception as e:
                    logging.exception(f"Error updating message embed (event_id={discord_event_id}): {e}")
                    return web.json_response({'success': False, 'error': f'Error updating message embed: {e}'}, status=500)

        return web.json_response({'success': True})

    except Exception as e:
        traceback.print_exc()
        return web.json_response({'error': str(e)}, status=500)

async def get_channels(request):
    if not bot_instance: return web.json_response({'error': 'Bot not initialized'}, status=500)
    gc: GuildConfig = request['guild_config']
    guild = bot_instance.get_guild(gc.guild_id)
    if not guild: return web.json_response([], status=200)
    channels = []
    for ch in guild.voice_channels: channels.append({'id': str(ch.id), 'name': ch.name, 'type': 'voice'})
    for ch in guild.stage_channels: channels.append({'id': str(ch.id), 'name': ch.name, 'type': 'stage'})
    for ch in guild.text_channels: channels.append({'id': str(ch.id), 'name': ch.name, 'type': 'text'})
    return web.json_response(channels)

async def update_event_message_internal(guild, data):
    channel_id = int(data['channel_id'])
    message_id = int(data['message_id'])
    roster = data['roster']
    assignments = data.get('assignments', [])
    squads = data.get('squads', [])
    useful_vehicles = data.get('useful_vehicles')

    channel = guild.get_channel(channel_id)
    if not channel: return False, 'Channel not found'

    try:
        msg = await channel.fetch_message(message_id)
    except:
        return False, 'Message not found'

    trace = f"refresh:{channel_id}:{message_id}"

    # Build a unified res-like dict for _rebuild_event_embed
    res = {
        **roster,
        'assignments': assignments,
        'squads': squads,
        'useful_vehicles': useful_vehicles,
        'allow_join': data.get('allow_join', True),
        'allow_maybe': data.get('allow_maybe', False),
        'allow_decline': data.get('allow_decline', True),
    }

    embed = _rebuild_event_embed(msg, res, trace=trace)
    if embed is None:
        return False, 'No embed in message'

    try:
        await _apply_event_embed_edit(msg, embed, trace=trace)
    except Exception as e:
        return False, f'Edit failed: {e}'

    return True, 'Updated'

async def refresh_event(request):
    if not bot_instance: return web.json_response({'error': 'Bot not initialized'}, status=500)
    try:
        data = await request.json()
        gc: GuildConfig = request['guild_config']
        guild = bot_instance.get_guild(gc.guild_id)
        if not guild: return web.json_response({'error': 'Guild not found'}, status=404)

        success, msg = await update_event_message_internal(guild, data)
        if success:
            # Cross-org collaboration: refresh the participating-orgs header
            # above the embed (participant counts may have changed). Best-effort.
            share_id = data.get('collab_share_id')
            if share_id and data.get('message_id') and data.get('channel_id'):
                try:
                    await collab_events.refresh_header_for(
                        bot_instance, guild,
                        int(data['channel_id']), int(data['message_id']), int(share_id),
                        self_slug=gc.slug,
                        self_org_name=None,
                    )
                except Exception as e:
                    logging.warning(f"[{gc.slug}] collab header refresh failed (share {share_id}): {e}")
            return web.json_response({'success': True})
        else:
            return web.json_response({'error': msg}, status=404)

    except Exception as e:
        traceback.print_exc()
        return web.json_response({'error': str(e)}, status=500)

async def delete_event(request):
    if not bot_instance: return web.json_response({'error': 'Bot not initialized'}, status=500)
    try:
        data = await request.json()
        discord_event_id = data.get('discord_event_id')
        discord_message_id = data.get('discord_message_id')
        discord_channel_id = data.get('discord_channel_id')

        gc: GuildConfig = request['guild_config']
        guild = bot_instance.get_guild(gc.guild_id)
        if not guild: return web.json_response({'error': 'Guild not found'}, status=404)
        
        # Delete Scheduled Event
        if discord_event_id:
            try:
                ev = await guild.fetch_scheduled_event(int(discord_event_id))
                await ev.delete()
            except discord.NotFound:
                pass # Already deleted
            except Exception as e:
                print(f"Error deleting scheduled event: {e}")
            
        # Delete Message
        if discord_channel_id and discord_message_id:
            try:
                ch = guild.get_channel(int(discord_channel_id))
                if ch:
                    msg = await ch.fetch_message(int(discord_message_id))
                    await msg.delete()
            except discord.NotFound:
                pass # Already deleted
            except Exception as e:
                print(f"Error deleting message: {e}")

            # Cross-org: remove the participating-orgs header message too.
            try:
                await collab_events.remove_header_for(
                    bot_instance, guild, int(discord_channel_id), int(discord_message_id),
                )
            except Exception as e:
                logging.warning(f"[{gc.slug}] collab header removal failed: {e}")

        return web.json_response({'success': True})
    except Exception as e:
        traceback.print_exc()
        return web.json_response({'error': str(e)}, status=500)
