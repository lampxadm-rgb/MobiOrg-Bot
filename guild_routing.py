"""
GuildRoutingManager — central multi-tenant routing table for the bot.

Holds a dict[guild_id → GuildConfig] fetched from the portal Registry API.
Provides lookups by guild_id (for Discord events) and by bot_secret (for inbound HTTP auth).

Module-level singleton: `routing_manager = GuildRoutingManager()`
"""
from __future__ import annotations

import logging
from typing import Any

import registry_client
import api_client
from guild_config import GuildConfig, build_config_from_api_response


class GuildRoutingManager:
    """Manages the per-guild routing table with full data isolation."""

    def __init__(self):
        self._guilds: dict[int, GuildConfig] = {}
        self._secret_index: dict[str, GuildConfig] = {}  # bot_secret → GuildConfig (for inbound auth)
        self._synced_guild_ids: set[int] = set()  # guild IDs that have had a successful role sync

    async def refresh(self, registry_url: str, registry_key: str) -> int:
        """Fetch the full routing table from the portal registry.

        Replaces all entries. Returns the number of guilds loaded.
        """
        data = await registry_client.fetch_routing(registry_url, registry_key)
        if data is None:
            logging.error("❌ Failed to fetch routing table from registry")
            return len(self._guilds)  # Keep existing entries on failure

        new_guilds: dict[int, GuildConfig] = {}
        new_secret_index: dict[str, GuildConfig] = {}

        for guild_id_str, entry in data.items():
            try:
                gc = GuildConfig.from_registry_entry(guild_id_str, entry)
                new_guilds[gc.guild_id] = gc
                if gc.bot_secret:
                    new_secret_index[gc.bot_secret] = gc
            except Exception as e:
                logging.error(f"❌ Error parsing routing entry for guild {guild_id_str}: {e}")

        # Enrich each GuildConfig with per-org settings from /api/bot/config.
        # The registry routing blob (orgs.config) is not populated by any writer
        # today, so we fetch the live config from each org container directly.
        # This ensures the bot picks up event_presence, presence_voice_channels,
        # starcomms_enabled, starcomms_presence_source, etc.
        if new_guilds:
            await self._enrich_configs(new_guilds)

        old_count = len(self._guilds)
        self._guilds = new_guilds
        self._secret_index = new_secret_index

        added = set(new_guilds.keys()) - set(old_count and self._guilds.keys() or set())
        # Note: on first load, all are "new"
        if old_count == 0:
            added = set(new_guilds.keys())

        logging.info(f"✅ Routing table loaded: {len(self._guilds)} guild(s)"
                     f"{f' (new: {len(added)})' if added else ''}")
        for gc in self._guilds.values():
            logging.info(f"   → Guild {gc.guild_id} ({gc.slug}) → {gc.site_url}")

        return len(self._guilds)

    async def _enrich_configs(self, guilds: dict[int, GuildConfig]) -> None:
        """Fetch per-org config from each org container's ``/api/bot/config``.

        The registry routing blob (``orgs.config`` JSONB) is not populated by
        any writer today. Without this enrichment, all GuildConfig derived
        properties (event_presence, presence_voice_channels, starcomms_*)
        would stay at their hardcoded defaults in production.

        On failure (container down, network error, non-200), the GuildConfig
        keeps its existing defaults from the registry blob (usually empty).
        The next successful refresh will pick up the correct config.
        """
        import asyncio

        async def _fetch_one(gc: GuildConfig):
            try:
                data = await api_client.api_get(
                    gc.portal_host_internal, gc.portal_port_internal, '/api/bot/config',
                    secret=gc.bot_secret, org_tag=gc.org_tag, timeout_total=5,
                    max_retries=1, retry_delay=0.5,
                )
                if data and isinstance(data, dict):
                    api_config = build_config_from_api_response(data)
                    # Preserve _public_site_url from the registry blob if present
                    if '_public_site_url' in gc.config:
                        api_config['_public_site_url'] = gc.config['_public_site_url']
                    gc.config = api_config
                    logging.debug(f"   ↳ Config enriched for {gc.slug}: "
                                  f"starcomms_enabled={gc.starcomms_enabled}, "
                                  f"presence_source={gc.starcomms_presence_source}")
                else:
                    logging.warning(f"   ↳ Config enrichment failed for {gc.slug}: "
                                    f"no response from /api/bot/config (container down?)")
            except Exception as e:
                logging.warning(f"   ↳ Config enrichment error for {gc.slug}: {e}")

        # Fetch all guilds concurrently to minimize refresh latency
        await asyncio.gather(*[_fetch_one(gc) for gc in guilds.values()],
                             return_exceptions=True)

    async def fetch_single(self, registry_url: str, registry_key: str, guild_id: int) -> bool:
        """Fetch a single org from the registry and add/update it.

        Returns True if the guild was found and added, False otherwise.
        """
        data = await registry_client.fetch_org(registry_url, registry_key, guild_id)
        if data is None:
            return False

        try:
            # Build entry in routing-table format
            entry = {
                'slug': data.get('slug', ''),
                'site_url': data.get('site_url', ''),
                'bot_secret': data.get('bot_secret', ''),
                'internal_host': data.get('internal_host'),
                'config': data.get('config') or {},
            }
            gc = GuildConfig.from_registry_entry(str(guild_id), entry)
            # Enrich with live config from the org container
            await self._enrich_configs({gc.guild_id: gc})
            self._guilds[gc.guild_id] = gc
            if gc.bot_secret:
                self._secret_index[gc.bot_secret] = gc
            logging.info(f"✅ Fetched single guild {gc.guild_id} ({gc.slug}) → {gc.site_url}")
            return True
        except Exception as e:
            logging.error(f"❌ Error parsing single org data for guild {guild_id}: {e}")
            return False

    def get(self, guild_id: int) -> GuildConfig | None:
        """Look up a GuildConfig by Discord guild_id."""
        return self._guilds.get(guild_id)

    def get_by_secret(self, bot_secret: str) -> GuildConfig | None:
        """Reverse-lookup a GuildConfig by its bot_secret.

        Used for inbound HTTP auth: the caller sends X-BOT-SECRET,
        we find which guild they belong to.
        """
        return self._secret_index.get(bot_secret)

    def all_guilds(self) -> list[GuildConfig]:
        """Return all registered guild configs."""
        return list(self._guilds.values())

    def guild_ids(self) -> list[int]:
        """Return all registered guild IDs."""
        return list(self._guilds.keys())

    def remove(self, guild_id: int) -> None:
        """Remove a guild from the routing table (on_guild_remove)."""
        gc = self._guilds.pop(guild_id, None)
        if gc and gc.bot_secret:
            self._secret_index.pop(gc.bot_secret, None)
        self._synced_guild_ids.discard(guild_id)
        if gc:
            logging.info(f"🗑️ Removed guild {guild_id} ({gc.slug}) from routing table")

    def mark_synced(self, guild_id: int) -> None:
        """Mark a guild as having been successfully role-synced."""
        self._synced_guild_ids.add(guild_id)

    def mark_sync_failed(self, guild_id: int) -> None:
        """Mark a guild as NOT synced (e.g. after a failed sync attempt) so it can be retried."""
        self._synced_guild_ids.discard(guild_id)

    def is_synced(self, guild_id: int) -> bool:
        """Check if a guild has been successfully synced."""
        return guild_id in self._synced_guild_ids

    def get_unsynced_guilds(self) -> list[GuildConfig]:
        """Return guild configs for guilds that have not yet been successfully synced."""
        return [gc for gid, gc in self._guilds.items() if gid not in self._synced_guild_ids]

    def __len__(self) -> int:
        return len(self._guilds)

    def __contains__(self, guild_id: int) -> bool:
        return guild_id in self._guilds


# Module-level singleton
routing_manager = GuildRoutingManager()