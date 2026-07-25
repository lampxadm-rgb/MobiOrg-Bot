"""Cross-org event collaboration — participating-orgs header message.

Sends and maintains a plain-text Discord message ABOVE the event embed
showing the org that shared the event and the per-org participant counts.
Kept as a separate message (not part of the embed) so that embed edits
triggered by Partecipa/Declina clicks and site refreshes are not affected.

Data source: the Portal Registry API (`GET /api/registry/collab/events/{id}`),
called directly by the bot using `registry_client.fetch_event_share_detail`.
The bot already holds REGISTRY_URL + REGISTRY_API_KEY for routing-table
fetches, so no new credentials are needed.

Persistence: header message ids are stored in a JSON file so that a bot
restart can re-attach to existing header messages (edit) rather than
re-sending duplicates.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timezone
from typing import Any

import discord
from discord.ext import tasks

import registry_client
from guild_routing import routing_manager

_log = logging.getLogger(__name__)

# In-memory + on-disk registry of header messages:
#   {(guild_id, event_message_id): (header_message_id, channel_id, share_id)}
_collab_header_messages: dict[tuple[int, int], tuple[int, int, int]] = {}
_HEADERS_FILE = os.getenv('COLLAB_HEADERS_FILE', '/data/collab_headers.json')

# Registry credentials (resolved lazily from env, same as dsc_portal.py).
_REGISTRY_URL = os.getenv('REGISTRY_URL', '').rstrip('/')
_REGISTRY_KEY = os.getenv('REGISTRY_API_KEY', '')


# ── Persistence ────────────────────────────────────────────────────────

def _load_headers() -> None:
    """Load the header-message map from disk (best-effort)."""
    global _collab_header_messages
    try:
        if os.path.exists(_HEADERS_FILE):
            with open(_HEADERS_FILE, 'r', encoding='utf-8') as f:
                raw = json.load(f)
            # JSON keys are strings; convert back to int tuples.
            _collab_header_messages = {
                (int(k.split('|')[0]), int(k.split('|')[1])): tuple(int(x) for x in v)
                for k, v in raw.items()
            }
        _log.info(f"Loaded {len(_collab_header_messages)} collab header mappings from {_HEADERS_FILE}")
    except Exception as e:
        _log.warning(f"Could not load collab headers from {_HEADERS_FILE}: {e}")
        _collab_header_messages = {}


def _save_headers() -> None:
    """Persist the header-message map to disk (best-effort)."""
    try:
        os.makedirs(os.path.dirname(_HEADERS_FILE) or '.', exist_ok=True)
        raw = {f"{k[0]}|{k[1]}": list(v) for k, v in _collab_header_messages.items()}
        with open(_HEADERS_FILE, 'w', encoding='utf-8') as f:
            json.dump(raw, f)
    except Exception as e:
        _log.warning(f"Could not save collab headers to {_HEADERS_FILE}: {e}")

# ── Content builder ────────────────────────────────────────────────────

def build_collab_header_content(
    share: dict[str, Any] | None,
    participants: list[dict[str, Any]],
    *,
    self_org_id: int | None,
    self_org_name: str | None,
) -> str:
    """Build the plain-text header content.

    - For an accepted copy: shows "🌍 Evento condiviso da {from_org_name}".
    - For the original: shows "🌍 Evento condiviso con altre organizzazioni".
    - Then lists each OTHER participating org with its participant count.

    Args:
        share: The share dict from the registry ({from_org, to_org, status, ...}).
        participants: List of {org: {id, slug, name}, participant_count, updated_at}.
        self_org_id: The current guild's portal org id (to filter out).
        self_org_name: The current guild's org name (unused for now, reserved).
    """
    lines: list[str] = []
    from_org = share.get('from_org') if share else None
    from_name = (from_org or {}).get('name') if from_org else None

    # Header line
    if from_name and (self_org_id is None or (from_org or {}).get('id') != self_org_id):
        lines.append(f"🌍 **Evento condiviso da {from_name}**")
    else:
        lines.append("🌍 **Evento condiviso con altre organizzazioni**")

    # Participant list (exclude self org)
    others = [
        p for p in (participants or [])
        if self_org_id is None or int((p.get('org') or {}).get('id') or 0) != self_org_id
    ]
    if others:
        lines.append("")
        lines.append("**Organizzazioni partecipanti:**")
        for p in others:
            org_name = (p.get('org') or {}).get('name') or '?'
            count = int(p.get('participant_count') or 0)
            lines.append(f"• {org_name}: {count} partecipante{'i' if count != 1 else ''}")
    else:
        lines.append("")
        lines.append("_Nessun'altra organizzazione partecipante al momento._")

    return "\n".join(lines)


# Cache: {slug: org_id} so we don't re-resolve on every refresh.
_org_id_cache: dict[str, int] = {}


async def _resolve_self_org_id(slug: str) -> int | None:
    """Resolve this guild's portal org id from its slug (cached)."""
    if not slug:
        return None
    if slug in _org_id_cache:
        return _org_id_cache[slug]
    org_id = await registry_client.resolve_org_by_slug(_REGISTRY_URL, _REGISTRY_KEY, slug)
    if org_id is not None:
        _org_id_cache[slug] = org_id
    return org_id


# ── Registry fetch ─────────────────────────────────────────────────────

async def fetch_collab_event_info(share_id: int) -> dict[str, Any] | None:
    """Fetch share detail (share + participants) from the portal registry.

    Returns {share, participants} or None on failure / not configured.
    """
    if not _REGISTRY_URL or not _REGISTRY_KEY:
        return None
    return await registry_client.fetch_event_share_detail(_REGISTRY_URL, _REGISTRY_KEY, share_id)


# ── Header send / edit ─────────────────────────────────────────────────

async def _send_header_message(
    channel: discord.TextChannel,
    content: str,
) -> discord.Message | None:
    """Send a new header message (plain text, no embed)."""
    try:
        return await channel.send(content=content, allowed_mentions=discord.AllowedMentions.none())
    except discord.Forbidden:
        _log.warning(f"No permission to send collab header in channel {channel.id}")
    except discord.HTTPException as e:
        _log.warning(f"Failed to send collab header in channel {channel.id}: {e}")
    return None


async def _edit_header_message(message: discord.Message, content: str) -> bool:
    """Edit an existing header message content."""
    try:
        await message.edit(content=content, allowed_mentions=discord.AllowedMentions.none())
        return True
    except discord.NotFound:
        _log.info(f"Collab header message {message.id} no longer exists — will re-send.")
    except discord.Forbidden:
        _log.warning(f"No permission to edit collab header message {message.id}")
    except discord.HTTPException as e:
        _log.warning(f"Failed to edit collab header message {message.id}: {e}")
    return False


async def refresh_header_for(
    bot: discord.Client,
    guild: discord.Guild,
    channel_id: int,
    event_message_id: int,
    share_id: int,
    *,
    self_slug: str | None = None,
    self_org_name: str | None = None,
) -> None:
    """Refresh (or create) the collab header message for one shared event.

    Called from:
      - create_scheduled_event / edit_scheduled_event (after embed send)
      - EventView.handle_click (after embed edit on Partecipa/Declina)
      - the periodic sync_collab_event_headers task

    self_slug: the guild's org slug (from GuildConfig.slug) used to resolve
    the portal org id so the current org can be filtered out of the
    participant list.
    """
    info = await fetch_collab_event_info(share_id)
    if info is None:
        # Registry unreachable or share not found — do nothing (best-effort).
        return

    self_org_id = await _resolve_self_org_id(self_slug) if self_slug else None

    content = build_collab_header_content(
        info.get('share'),
        info.get('participants') or [],
        self_org_id=self_org_id,
        self_org_name=self_org_name,
    )

    channel = guild.get_channel(int(channel_id))
    if channel is None or not isinstance(channel, discord.TextChannel):
        return

    k = _key(guild.id, event_message_id)
    entry = _collab_header_messages.get(k)
    header_id = entry[0] if entry else None

    if header_id:
        try:
            header_msg = await channel.fetch_message(header_id)
            if await _edit_header_message(header_msg, content):
                # Update the stored entry (channel id may change if re-sent).
                _collab_header_messages[k] = (header_msg.id, int(channel.id), int(share_id))
                _save_headers()
                return
        except discord.NotFound:
            pass
        except Exception as e:
            _log.warning(f"Failed to fetch header message {header_id}: {e}")

    # No existing header (or it was deleted) → send a new one.
    new_msg = await _send_header_message(channel, content)
    if new_msg is not None:
        _collab_header_messages[k] = (new_msg.id, int(channel.id), int(share_id))
        _save_headers()


async def remove_header_for(
    bot: discord.Client,
    guild: discord.Guild,
    channel_id: int,
    event_message_id: int,
) -> None:
    """Delete the collab header message when an event is deleted/withdrawn."""
    k = _key(guild.id, event_message_id)
    entry = _collab_header_messages.pop(k, None)
    if entry is None:
        return
    header_id = entry[0]
    _save_headers()
    channel = guild.get_channel(int(channel_id))
    if channel is None:
        return
    try:
        msg = await channel.fetch_message(header_id)
        await msg.delete()
    except discord.NotFound:
        pass
    except Exception as e:
        _log.warning(f"Failed to delete collab header message {header_id}: {e}")


# ── Periodic sync task ─────────────────────────────────────────────────
#
# The bot does not have a global list of all shared event message ids across
# guilds. Instead, the header is created/refreshed reactively (on publish,
# edit, and Partecipa clicks). The periodic task below re-validates existing
# header messages: if the message is gone, it re-sends; otherwise it edits
# with fresh participant counts. This keeps counts live even when signups
# happen on the website (site → cron pushes counts to portal → bot fetches).

_bot_ref: discord.Client | None = None

_sync_lock = asyncio.Lock()
_SYNC_INTERVAL_MIN = float(os.getenv('COLLAB_HEADER_SYNC_MIN', '1'))


@tasks.loop(minutes=1)
async def sync_collab_event_headers() -> None:
    """Periodically refresh all known collab header messages.

    For each tracked header, fetch fresh participant counts from the portal
    registry and edit the header content. If the header message was deleted,
    drop the mapping (the next publish/refresh-event re-creates it).
    """
    if _bot_ref is None:
        return
    async with _sync_lock:
        # Snapshot keys to avoid mutation during iteration.
        keys = list(_collab_header_messages.keys())
        for k in keys:
            guild_id, event_message_id = k
            entry = _collab_header_messages.get(k)
            if entry is None:
                continue
            header_id, channel_id, share_id = entry
            guild = _bot_ref.get_guild(guild_id)
            if guild is None:
                continue
            channel = guild.get_channel(channel_id)
            if channel is None or not isinstance(channel, discord.TextChannel):
                continue
            # Fetch fresh info from the registry.
            info = await fetch_collab_event_info(share_id)
            if info is None:
                # Registry unreachable — just verify the header still exists.
                try:
                    await channel.fetch_message(header_id)
                except discord.NotFound:
                    _collab_header_messages.pop(k, None)
                    _save_headers()
                except Exception:
                    pass
                continue
            # Resolve this guild's slug from the routing manager so we can
            # filter the current org out of the participant list.
            self_slug = None
            gc = routing_manager.get(guild_id) if routing_manager else None
            if gc is not None:
                self_slug = gc.slug
            self_org_id = await _resolve_self_org_id(self_slug) if self_slug else None
            content = build_collab_header_content(
                info.get('share'),
                info.get('participants') or [],
                self_org_id=self_org_id,
                self_org_name=None,
            )
            try:
                header_msg = await channel.fetch_message(header_id)
                if not await _edit_header_message(header_msg, content):
                    # Header was deleted → drop mapping; next reactive
                    # refresh will re-create it.
                    _collab_header_messages.pop(k, None)
                    _save_headers()
            except discord.NotFound:
                _collab_header_messages.pop(k, None)
                _save_headers()
            except Exception as e:
                _log.warning(f"Periodic collab header refresh failed for {k}: {e}")


def setup_collab_header_task(bot: discord.Client) -> None:
    """Start the periodic header sync task. Call once at bot startup."""
    global _bot_ref
    _bot_ref = bot
    _load_headers()
    if not sync_collab_event_headers.is_running():
        sync_collab_event_headers.start()