import discord
from discord.ext import tasks
import os
import logging
import asyncio

import events
import bot_config
import api_client

PORTAL_HOST = os.getenv('PORTAL_HOST', '127.0.0.1')
PORTAL_PORT = int(os.getenv('PORTAL_PORT', '81'))

class PresenceMonitor:
    def __init__(self, client):
        self.client = client
        self.register_secret = os.getenv('REGISTER_SECRET', '')

    def start(self):
        if not self.presence_task.is_running():
            # Apply configured interval from site config
            self.presence_task.change_interval(seconds=bot_config.get_event_check_interval())
            self.presence_task.start()

    def cog_unload(self):
        self.presence_task.cancel()

    async def call_api(self, action, data=None):
        payload = {
            'action': action
        }
        if data:
            payload.update(data)

        result = await api_client.api_post(
            PORTAL_HOST, PORTAL_PORT, '/api/bot/presence',
            payload=payload, secret=self.register_secret, org_tag=bot_config.get_org_tag(),
            timeout_total=10,
        )
        if result is None:
            logging.error("Presence API Exception: network/timeout error")
        elif result.get('http_status') and result.get('http_status') != 200:
            logging.error(f"Presence API Error {result.get('http_status')}: {result.get('message', '')}")
        return result

    @tasks.loop(seconds=60)  # Default, updated via change_interval on start
    async def presence_task(self):
        # 1. Get active events
        response = await self.call_api('get_active_events')
        if not response or response.get('status') != 'ok':
            return

        events_list = response.get('events', [])
        
        # If no active events, we still might need to finalize ended events.
        # But to avoid spamming finalize_events every minute when nothing is happening,
        # we could check if we have any events to finalize.
        # However, the current API structure requires calling finalize_events to know.
        # Optimization: Only call finalize if we had active events recently OR every X minutes?
        # For now, let's keep it simple but maybe less frequent if no active events?
        # Actually, let's just proceed. The PHP script is fast if nothing to do.
        
        # 2. Check presence for each active event
        if events_list:
            # Fetch configured voice channels for presence monitoring
            # [] = no config saved → monitor all voice channels
            # None = API unreachable → fallback: monitor all voice channels
            # ["123","456"] = specific channels configured → monitor only those
            configured_voice_channels = await bot_config.get_presence_voice_channels(PORTAL_HOST, PORTAL_PORT, self.register_secret)

            for event in events_list:
                event_id = event['id']
                participants = event.get('participants', []) # List of discord_ids (strings)
                
                if not participants:
                    continue
                    
                present_users = []
                
                # Check all guilds the bot is in (usually just one)
                for guild in self.client.guilds:
                    for member_id_str in participants:
                        try:
                            member_id = int(member_id_str)
                            member = guild.get_member(member_id)
                            if member and member.voice and member.voice.channel:
                                # If specific channels are configured (non-empty list), only count presence in those channels
                                # If no config or API unreachable (None or empty list), count presence in any voice channel
                                channel_id_str = str(member.voice.channel.id)
                                if not configured_voice_channels or channel_id_str in configured_voice_channels:
                                    present_users.append(member_id_str)
                        except Exception:
                            continue
                
                # Remove duplicates if any
                present_users = list(set(present_users))
                
                if present_users:
                    await self.call_api('update_presence', {
                        'event_id': event_id,
                        'discord_ids': present_users,
                        'increment': bot_config.get_event_check_interval() / 60
                    })

                # Update Discord Message with latest data
                if 'channel_id' in event and 'message_id' in event:
                    guild = self.client.guilds[0] if self.client.guilds else None
                    if guild:
                        try:
                            await events.update_event_message_internal(guild, event)
                        except Exception as e:
                            logging.error(f"Error updating active event message: {e}")

        # 3. Finalize ended events
        # We call this every time to ensure we catch events that just ended
        fin_response = await self.call_api('finalize_events', {'threshold_percent': bot_config.get_event_presence()})
        
        if fin_response and fin_response.get('status') == 'ok':
            finalized = fin_response.get('finalized_events', [])
            if finalized:
                logging.info(f"Finalized {len(finalized)} events. Updating Discord messages...")
                for ev_data in finalized:
                    # Update Discord Message
                    # We need to find the guild. Assuming first guild for now or we need guild_id in data
                    guild = self.client.guilds[0] if self.client.guilds else None
                    if guild:
                        try:
                            success, msg = await events.update_event_message_internal(guild, ev_data)
                            if success:
                                logging.info(f"Updated event message {ev_data['message_id']}")
                            else:
                                logging.warning(f"Failed to update event message {ev_data['message_id']}: {msg}")
                        except Exception as e:
                            logging.error(f"Error updating event message: {e}")

    @presence_task.before_loop
    async def before_presence_task(self):
        await self.client.wait_until_ready()

def setup(client):
    return PresenceMonitor(client)
