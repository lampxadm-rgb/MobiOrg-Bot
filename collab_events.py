"""Cross-org event collaboration — embed field for shared events.

Adds and maintains a field inside the event embed (not a separate message)
showing the org that shared the event, per-org participant counts, and the
list of vehicles each participating org has committed.

This mirrors the "Shared with/by" card on the org container website
(templates/events/show.php): for each OTHER participating org it shows the
org name, the participant count badge, and a badge list of vehicles (name xcount).

Data flow (production / registry mode):
  1. Bot calls POST /api/bot/event-collab-info on the org container with the
     Discord message_id -> gets {collab, share_id, is_shared_copy, from_org_name,
     participants (already filtered to exclude the current org)}.
  2. Bot calls GET /api/registry/collab/events/{share_id} on the portal registry
     for the authoritative detail (fresh participant counts + vehicle lists).
  3. The field value is built from that detail and inserted/updated in the embed.

The field is treated as a "static" field by events._rebuild_event_embed (it
matches on "evento condiviso" in the field name) so it persists through
signup-click embed rebuilds and site-triggered refreshes.

A periodic task (every 2 minutes) scans event channels, discovers shared
events, and keeps the field content fresh. It never touches the publish /
edit / refresh / delete flows — those remain unchanged.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import urllib.parse
from typing import Any

import discord
from discord.ext import tasks

import api_client
import registry_client
from guild_routing import routing_manager

_log = logging.getLogger(__name__)

# Registry credentials (resolved lazily from env, same as dsc_portal.py).
_REGISTRY_URL = os.getenv('REGISTRY_URL', '').rstrip('/')
_REGISTRY_KEY = os.getenv('REGISTRY_API_KEY', '')

# The field name used in the embed. events._rebuild_event_embed preserves
# any field whose lower-cased name contains "evento condiviso".
_COLLAB_FIELD_NAME = "🌍 Evento Condiviso"

# In-memory cache of known shared events: {(guild_id, message_id): share_id}.
# Persisted to a JSON file so a bot restart can re-attach without re-scanning.
_known_shared: dict[tuple[int, int], int] = {}
_KNOWN_FILE = os.getenv('COLLAB_SHARED_FILE', '/data/collab_shared.json')

# Cache: {slug: org_id} so we don't re-resolve on every refresh.
_org_id_cache: dict[str, int] = {}

_bot_ref: discord.Client | None = None
_sync_lock = asyncio.Lock()


# ── Persistence ────────────────────────────────────────────────────────

def _load_known() -> None:
    """Load the known-shared map from disk (best-effort)."""
    global _known_shared
    try:
        if os.path.exists(_KNOWN_FILE):
            with open(_KNOWN_FILE, 'r', encoding='utf-8') as f:
                raw = json.load(f)
            _known_shared = {
                (int(k.split('|')[0]), int(k.split('|')[1])): int(v)
                for k, v in raw.items()
            }
        _log.info(f"Loaded {len(_known_shared)} known shared events from {_KNOWN_FILE}")
    except Exception as e:
        _log.warning(f"Could not load known shared events from {_KNOWN_FILE}: {e}")
        _known_shared = {}


def _save_known() -> None:
    """Persist the known-shared map to disk (best-effort)."""
    try:
        os.makedirs(os.path.dirname(_KNOWN_FILE) or '.', exist_ok=True)
        raw = {f"{k[0]}|{k[1]}": v for k, v in _known_shared.items()}
        with open(_KNOWN_FILE, 'w', encoding='utf-8') as f:
            json.dump(raw, f)
    except Exception as e:
        _log.warning(f"Could not save known shared events to {_KNOWN_FILE}: {e}")


# ── Self-org resolution ────────────────────────────────────────────────

async def _resolve_self_org_id(slug: str) -> int | None:
    """Resolve this guild's portal org id from its slug (cached)."""
    if not slug:
        return None
    if slug in _org_id_cache:
        return _org_id_cache[slug]
    result = await registry_client.resolve_org_by_slug(_REGISTRY_URL, _REGISTRY_KEY, slug)
    if result is not None and isinstance(result, dict):
        # The portal endpoint returns {org_id: int} (see
        # CollabService::resolveOrgBySlug).  Accept both 'org_id' and 'id'
        # for forward-compat.
        oid = int(result.get('org_id') or result.get('id') or 0)
        if oid:
            _org_id_cache[slug] = oid
            return oid
    return None


# ── Collab info fetch ──────────────────────────────────────────────────

async def fetch_collab_info(gc, message_id: int) -> dict[str, Any] | None:
    """Fetch cross-org share info for one event message.

    Pipeline:
      1. Container call POST /api/bot/event-collab-info with message_id.
         Returns {collab: bool, share_id, is_shared_copy, from_org_name,
                 participants (filtered to exclude current org)}.
      2. If collab and registry is configured, fetch the authoritative detail
         from GET /api/registry/collab/events/{share_id} and re-filter
         participants to exclude self org (by slug->org_id).

    Returns a normalized dict:
      {is_shared_copy: bool, from_org_name: str|None,
       participants: [{org: {id, slug, name}, participant_count, vehicle_list}],
       share_id: int}
    or None if the event is not shared / container unreachable.
    """
    # Step 1: ask the container if this message is a shared event.
    data = await api_client.api_post(
        gc.portal_host_internal, gc.portal_port_internal,
        '/api/bot/event-collab-info',
        payload={'message_id': str(message_id)},
        secret=gc.bot_secret, org_tag=gc.org_tag,
        timeout_total=10,
    )
    if data is None or not data.get('collab'):
        return None

    share_id = int(data.get('share_id') or 0)
    is_shared_copy = bool(data.get('is_shared_copy'))
    from_org_name = data.get('from_org_name')
    container_participants = data.get('participants') or []

    # Step 2: if registry is configured, fetch the authoritative detail.
    participants = container_participants
    starcomms_available = False
    starcomms_host_org_name = None
    starcomms_launchers: list[dict[str, Any]] = []
    if _REGISTRY_URL and _REGISTRY_KEY and share_id:
        detail = await registry_client.fetch_event_share_detail(_REGISTRY_URL, _REGISTRY_KEY, share_id)
        if detail is not None:
            # Re-extract from_org_name from the share detail (more reliable).
            share = detail.get('share') or {}
            from_org_obj = share.get('from_org') or {}
            if from_org_obj.get('name'):
                from_org_name = from_org_obj['name']
            # Star Comms relay info from event_data JSONB
            event_data = share.get('event_data') or {}
            starcomms_available = bool(event_data.get('starcomms_available'))
            starcomms_host_org_name = event_data.get('starcomms_host_org_name')
            # Re-filter participants to exclude self org.
            all_participants = detail.get('participants') or []
            self_org_id = await _resolve_self_org_id(gc.slug) if gc.slug else None
            if self_org_id is not None:
                participants = [
                    p for p in all_participants
                    if int((p.get('org') or {}).get('id') or 0) != self_org_id
                ]
            else:
                participants = all_participants
            # Fetch Star Comms launcher URLs for this org (relay nets).
            if self_org_id is not None and starcomms_available:
                launchers_resp = await registry_client.fetch_starcomms_launchers(
                    _REGISTRY_URL, _REGISTRY_KEY, share_id, self_org_id
                )
                if launchers_resp is not None:
                    starcomms_launchers = list(launchers_resp.get('launchers') or [])
        # If registry fetch fails, fall back to container data (already filtered).

    return {
        'is_shared_copy': is_shared_copy,
        'from_org_name': from_org_name,
        'participants': participants,
        'share_id': share_id,
        'starcomms_available': starcomms_available,
        'starcomms_host_org_name': starcomms_host_org_name,
        'starcomms_launchers': starcomms_launchers,
        'public_site_url': getattr(gc, 'public_site_url', '') or '',
    }


# ── Field value builder ────────────────────────────────────────────────

def _escape_md(text: object) -> str:
    if text is None:
        return ''
    return discord.utils.escape_markdown(str(text), as_needed=True)


def build_collab_field_value(info: dict[str, Any]) -> str:
    """Build the collab field value text (italiano hardcoded).

    Mirrors the "Shared with/by" card on the website:
      - Shared copy:  "Evento condiviso da {from_org_name}"
      - Original:     "Evento condiviso con altre organizzazioni"
      - Then for each OTHER participating org:
          "{org_name} - {count} partecipante(i)"
          "{vehicle} x{count}, {vehicle} x{count}, ..." (if any vehicles)
      - If no other participants: "Nessun'altra organizzazione partecipante al momento."

    Truncates to 1024 chars (Discord field value limit).
    """
    is_shared_copy = info.get('is_shared_copy', False)
    from_org_name = info.get('from_org_name')
    participants = info.get('participants') or []

    lines: list[str] = []

    # The field name is already "🌍 Evento Condiviso" — the value just adds
    # the direction (shared by / shared with) without repeating the globe.
    # Participant list
    if participants:
        for p in participants:
            org_name = _escape_md((p.get('org') or {}).get('name') or '?')
            count = int(p.get('participant_count') or 0)
            word = 'partecipante' if count == 1 else 'partecipanti'
            lines.append(f"**{org_name}** — {count} {word}")
            vehicle_list = p.get('vehicle_list') or []
            if vehicle_list:
                badges = [f"{_escape_md(v.get('vehicle_name') or '?')} ×{int(v.get('count') or 0)}" for v in vehicle_list]
                lines.append(f"🚀 {', '.join(badges)}")
    else:
        lines.append("_Nessun'altra organizzazione partecipante al momento._")

    # Star Comms relay info (if available for this shared event)
    if info.get('starcomms_available'):
        host_name = info.get('starcomms_host_org_name')
        if host_name:
            lines.append(f"🎤 **Star Comms** — host: {_escape_md(host_name)}")
        else:
            lines.append("🎤 **Star Comms** — _host da assegnare_")
        # Single shard-level launcher URL (all members auto-join their
        # assigned nets upon connecting to the shard).
        launchers = info.get('starcomms_launchers') or []
        if launchers:
            lnk = launchers[0]  # single shard-level link
            direct = lnk.get('direct_uri') or ''
            web_url = lnk.get('launcher_url') or ''
            base = (info.get('public_site_url') or '').rstrip('/')
            if direct and base:
                url = f"{base}/sc-launch?uri={urllib.parse.quote(direct, safe='')}"
            elif web_url:
                url = web_url
            else:
                url = ''
            if url:
                lines.append(f"🔗 [Entra su Star Comms]({url})")

    text = "\n".join(lines)

    # Discord field value limit is 1024 chars.
    if len(text) > 1024:
        text = text[:1021] + "…"
    return text


# ── Embed field update ─────────────────────────────────────────────────

async def update_collab_field(
    message: discord.Message,
    info: dict[str, Any] | None,
) -> bool:
    """Insert / update / remove the collab field in the event embed.

    Returns True if the message was edited, False otherwise.

    - info is None (not shared): removes the collab field if present.
    - info is a dict (shared): inserts or updates the collab field at the
      top of the embed (position 0), preserving all other fields in order.

    Skips the edit if the field content is identical to avoid unnecessary
    API calls.
    """
    import events as _events

    if not message.embeds:
        return False

    embed = message.embeds[0]

    # Build the new field value (or None to remove).
    if info is not None:
        new_value = build_collab_field_value(info)
    else:
        new_value = None

    # Find the existing collab field.
    existing_idx: int | None = None
    for i, f in enumerate(embed.fields):
        if 'evento condiviso' in f.name.lower():
            existing_idx = i
            break

    if new_value is None:
        # Not shared — remove the field if it exists.
        if existing_idx is None:
            return False  # nothing to do
        # Rebuild embed without the collab field.
        new_fields = [(f.name, f.value, f.inline) for i, f in enumerate(embed.fields) if i != existing_idx]
    else:
        # Shared — check if the content is already correct.
        if existing_idx is not None:
            if embed.fields[existing_idx].value == new_value:
                return False  # already up-to-date
            # Update in place: rebuild fields, replacing the collab field value.
            new_fields = []
            for i, f in enumerate(embed.fields):
                if i == existing_idx:
                    new_fields.append((f.name, new_value, f.inline))
                else:
                    new_fields.append((f.name, f.value, f.inline))
        else:
            # Insert at the top.
            new_fields = [(_COLLAB_FIELD_NAME, new_value, False)]
            for f in embed.fields:
                new_fields.append((f.name, f.value, f.inline))

    # Rebuild the embed fields.
    embed.clear_fields()
    for name, value, inline in new_fields:
        embed.add_field(name=name, value=value, inline=inline)

    # Avoid the duplicate-image bug.  When the embed image references an
    # attachment via a CDN URL (https://cdn.discordapp.com/attachments/...)
    # AND the attachment is still on the message, Discord renders the image
    # twice: once as a loose attachment above the embed, once as the embed
    # image.  Converting the URL to the `attachment://<filename>` form (the
    # same trick used by events._rebuild_event_embed) tells Discord that the
    # attachment IS the embed image, so it is not shown separately.
    import events as _events_mod
    image_filename = _events_mod._find_image_attachment_filename(message, embed)
    if image_filename:
        embed.set_image(url=f"attachment://{image_filename}")
        # Never use a thumbnail alongside the image — that also triggers
        # duplicate rendering in some Discord clients.
        embed.set_thumbnail(url=None)

    # Apply the edit.  We must NOT pass `attachments=` with existing
    # Attachment objects: in discord.py 2.5 that triggers
    # "Object of type AttachmentFlags is not JSON serializable" and the edit
    # fails entirely.  A plain `message.edit(embed=...)` preserves existing
    # attachments in place; combined with the `attachment://` image URL
    # above, Discord keeps using the attachment as the embed image without
    # showing it as a separate file.
    try:
        await _events._safe_message_edit(
            message, embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
            _trace=f"collab_field:{message.channel.id}:{message.id}",
        )
        return True
    except Exception as e:
        _log.warning(f"Failed to edit collab field for message {message.id}: {e}")
        return False


# ── Discovery + sync ───────────────────────────────────────────────────

async def _sync_one_message(
    bot: discord.Client,
    guild: discord.Guild,
    gc,
    channel: discord.TextChannel,
    message_id: int,
) -> None:
    """Sync the collab field for a single event message.

    If (guild_id, message_id) is in _known_shared, skip discovery and just
    fetch fresh info + update. Otherwise, discover first.
    """
    k = (guild.id, message_id)
    known_share_id = _known_shared.get(k)

    if known_share_id is not None:
        # Already known — fetch fresh info and update.
        info = await fetch_collab_info(gc, message_id)
        if info is None:
            # Share was cancelled / withdrawn — remove the field + cache entry.
            try:
                msg = await channel.fetch_message(message_id)
            except discord.NotFound:
                _known_shared.pop(k, None)
                _save_known()
                return
            await update_collab_field(msg, None)
            _known_shared.pop(k, None)
            _save_known()
            return
        try:
            msg = await channel.fetch_message(message_id)
        except discord.NotFound:
            _known_shared.pop(k, None)
            _save_known()
            return
        await update_collab_field(msg, info)
        return

    # Discovery: check if this message is a shared event.
    info = await fetch_collab_info(gc, message_id)
    if info is None:
        return  # not shared — don't cache (cheap to re-check next cycle)

    # Shared — cache and update.
    share_id = info.get('share_id') or 0
    if share_id:
        _known_shared[k] = share_id
        _save_known()

    try:
        msg = await channel.fetch_message(message_id)
    except discord.NotFound:
        _known_shared.pop(k, None)
        _save_known()
        return
    await update_collab_field(msg, info)


async def discover_and_sync(bot: discord.Client) -> None:
    """Scan all managed guilds' event channels and sync collab fields.

    For each guild: fetch event channels (shared cache with events module),
    scan the last 50 messages per channel, filter bot-authored event embeds
    (title starts with a calendar emoji), and sync the collab field.
    """
    import events as _events
    from datetime import datetime, timedelta

    for gc in routing_manager.all_guilds():
        guild = bot.get_guild(gc.guild_id)
        if guild is None:
            continue

        # Reuse the event channel cache from the events module.
        cache_entry = _events._guild_channel_cache.get(gc.guild_id)
        should_refresh = False
        if not cache_entry or not cache_entry.get('channels'):
            should_refresh = True
        elif cache_entry.get('fetched_at') and (datetime.now() - cache_entry['fetched_at'] > timedelta(hours=12)):
            should_refresh = True

        if should_refresh:
            channels = await _events.fetch_event_channels(gc)
        else:
            channels = cache_entry.get('channels', [])

        if not channels:
            continue

        for cid in channels:
            try:
                channel_id = int(cid)
            except (ValueError, TypeError):
                continue
            channel = guild.get_channel(channel_id)
            if channel is None or not isinstance(channel, discord.TextChannel):
                continue

            try:
                async for message in channel.history(limit=50):
                    if message.author != bot.user:
                        continue
                    if not message.embeds:
                        continue
                    embed = message.embeds[0]
                    if not embed.title or not embed.title.startswith("📅"):
                        continue
                    try:
                        await _sync_one_message(bot, guild, gc, channel, message.id)
                    except Exception as e:
                        _log.warning(f"Collab sync failed for message {message.id} in guild {gc.slug}: {e}")
            except Exception as e:
                _log.warning(f"Collab sync channel scan failed for channel {cid} in guild {gc.slug}: {e}")


# ── Periodic task ───────────────────────────────────────────────────────

@tasks.loop(minutes=2)
async def sync_collab_event_fields() -> None:
    """Periodically discover shared events and refresh collab fields.

    Runs whenever REGISTRY_URL/REGISTRY_API_KEY are set, regardless of
    APP_ENV — in APP_ENV=development the routing fetch is disabled but
    this collab pull remains active (REGISTRY_URL serves collab only in dev).
    """
    if _bot_ref is None:
        return
    if not _REGISTRY_URL or not _REGISTRY_KEY:
        return
    async with _sync_lock:
        try:
            await discover_and_sync(_bot_ref)
        except Exception as e:
            _log.error(f"Collab field sync task error: {e}")


@sync_collab_event_fields.before_loop
async def _before_sync() -> None:
    """Wait until the bot is ready before starting the sync loop."""
    if _bot_ref is not None:
        await _bot_ref.wait_until_ready()


def setup_collab_field_task(bot: discord.Client) -> None:
    """Start the periodic collab field sync task. Call once at bot startup.

    Only starts if REGISTRY_URL and REGISTRY_API_KEY are configured (prod mode).
    """
    global _bot_ref
    _bot_ref = bot
    _load_known()
    if not _REGISTRY_URL or not _REGISTRY_KEY:
        _log.warning("⚠️ REGISTRY_URL/REGISTRY_API_KEY not set — collab field task disabled (dev mode)")
        return
    if not sync_collab_event_fields.is_running():
        sync_collab_event_fields.start()
        _log.info("✅ Collab event field task started (every 2 min)")


def stop_collab_field_task() -> None:
    """Stop the periodic collab field sync task (for graceful shutdown)."""
    if sync_collab_event_fields.is_running():
        sync_collab_event_fields.stop()
        _log.info("Collab event field task stopped")
