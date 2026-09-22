import discord
from discord.ext import tasks
import os
import logging
import asyncio

import events
import api_client
from guild_routing import routing_manager
from guild_config import GuildConfig


class PresenceMonitor:
    def __init__(self, client):
        self.client = client

    def start(self):
        if not self.presence_task.is_running():
            # Use a default interval; per-guild intervals are read at runtime
            self.presence_task.start()

    def cog_unload(self):
        self.presence_task.cancel()

    async def call_api(self, guild_config: GuildConfig, action, data=None):
        """Call the presence API for a specific guild's org container."""
        payload = {
            'action': action
        }
        if data:
            payload.update(data)

        result = await api_client.api_post(
            guild_config.portal_host_internal, guild_config.portal_port_internal, '/api/bot/presence',
            payload=payload, secret=guild_config.bot_secret, org_tag=guild_config.org_tag,
            timeout_total=10,
        )
        if result is None:
            logging.error(f"[{guild_config.slug}] Presence API Exception: network/timeout error")
        elif result.get('http_status') and result.get('http_status') != 200:
            logging.error(f"[{guild_config.slug}] Presence API Error {result.get('http_status')}: {result.get('message', '')}")
        return result

    @tasks.loop(seconds=60)  # Default, can be adjusted per-guild at runtime
    async def presence_task(self):
        """Iterate all managed guilds and check presence for active events."""
        for gc in routing_manager.all_guilds():
            try:
                await self._check_guild_presence(gc)
            except Exception as e:
                logging.error(f"[{gc.slug}] Error in presence check for guild {gc.guild_id}: {e}")

    async def _check_guild_presence(self, gc: GuildConfig):
        """Check presence for a single guild's active events."""
        # 1. Get active events from this guild's org container
        response = await self.call_api(gc, 'get_active_events')
        if not response or response.get('status') != 'ok':
            return

        events_list = response.get('events', [])

        guild = self.client.get_guild(gc.guild_id)
        if not guild:
            return

        # 2. Check presence for each active event
        if events_list:
            configured_voice_channels = gc.presence_voice_channels
            # Star Comms guard: when Star Comms is enabled AND the presence
            # source is 'starcomms', the site cron handles presence monitoring.
            # Skip the voice-channel check + update_presence call, but keep
            # updating embeds and finalizing events.
            # Checking BOTH flags prevents a misconfiguration trap: if the
            # admin disables Star Comms but leaves presence_source at its
            # default ('starcomms'), the bot must still monitor Discord voice
            # — otherwise nobody would monitor presence (the cron also
            # requires enabled=1).
            sc_presence = gc.starcomms_enabled and gc.starcomms_presence_source == 'starcomms'

            for event in events_list:
                event_id = event['id']
                participants = event.get('participants', [])

                # Per-event presence source (2026-09-13): the site computes
                # 'starcomms_presence' per event — false when the event's Star
                # Comms toggle is off (use_starcomms=0) or when the event has
                # no squad nets (net creation failed / no squads), in which
                # case the site cron cannot track it and THIS bot must monitor
                # Discord voice channels for that event. An ABSENT key means
                # an older container: default to the org-level decision
                # (backward compat — never double-count).
                if 'starcomms_presence' in event:
                    event_sc = sc_presence and bool(event['starcomms_presence'])
                else:
                    event_sc = sc_presence

                if not event_sc and participants:
                    present_users = []

                    # Check voice states in this guild only
                    for member_id_str in participants:
                        try:
                            member_id = int(member_id_str)
                            member = guild.get_member(member_id)
                            if member and member.voice and member.voice.channel:
                                channel_id_str = str(member.voice.channel.id)
                                if not configured_voice_channels or channel_id_str in configured_voice_channels:
                                    present_users.append(member_id_str)
                        except Exception:
                            continue

                    present_users = list(set(present_users))

                    if present_users:
                        await self.call_api(gc, 'update_presence', {
                            'event_id': event_id,
                            'discord_ids': present_users,
                            'increment': gc.event_check_interval / 60
                        })

                # Update Discord Message with latest data
                if 'channel_id' in event and 'message_id' in event:
                    try:
                        await events.update_event_message_internal(guild, event)
                    except Exception as e:
                        logging.error(f"[{gc.slug}] Error updating active event message: {e}")

        # 3. Finalize ended events for this guild
        fin_response = await self.call_api(gc, 'finalize_events', {'threshold_percent': gc.event_presence})

        if fin_response and fin_response.get('status') == 'ok':
            finalized = fin_response.get('finalized_events', [])
            if finalized:
                logging.info(f"[{gc.slug}] Finalized {len(finalized)} events. Updating Discord messages...")
                for ev_data in finalized:
                    try:
                        success, msg = await events.update_event_message_internal(guild, ev_data)
                        if success:
                            logging.info(f"[{gc.slug}] Updated event message {ev_data['message_id']}")
                        else:
                            logging.warning(f"[{gc.slug}] Failed to update event message {ev_data['message_id']}: {msg}")
                    except Exception as e:
                        logging.error(f"[{gc.slug}] Error updating event message: {e}")

    @presence_task.before_loop
    async def before_presence_task(self):
        await self.client.wait_until_ready()


def setup(client):
    return PresenceMonitor(client)