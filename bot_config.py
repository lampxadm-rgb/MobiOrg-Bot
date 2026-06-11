import os
import aiohttp
import logging
from aiohttp.resolver import ThreadedResolver

# Cached Role ID
VERIFICATION_ROLE_ID = None
# Cached voice channel IDs for presence monitoring
# None = not yet loaded from API
# [] = no config saved on site (monitor ALL voice channels)
# ["123", "456"] = specific channels configured (monitor only those)
PRESENCE_VOICE_CHANNELS = None
_config_loaded = False

async def update_config(portal_host, portal_port, secret):
    global VERIFICATION_ROLE_ID, PRESENCE_VOICE_CHANNELS, _config_loaded
    url = f"http://{portal_host}:{portal_port}/api/bot/config"
    headers = {
        'User-Agent': 'DSC-Discord-Bot/1.0',
        'Accept': 'application/json'
    }
    if secret:
        headers['X-BOT-SECRET'] = secret

    try:
        timeout = aiohttp.ClientTimeout(total=10)
        connector = aiohttp.TCPConnector(resolver=ThreadedResolver())
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
            async with session.get(url, headers=headers) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    _config_loaded = True

                    new_role_id = data.get('verification_role_id')
                    if new_role_id:
                        VERIFICATION_ROLE_ID = str(new_role_id)
                        logging.info(f"✅ Config updated: VERIFICATION_ROLE_ID = {VERIFICATION_ROLE_ID}")
                    else:
                        logging.warning("⚠️ Config endpoint returned no verification_role_id")

                    # Cache presence voice channels
                    voice_channels = data.get('presence_voice_channels')
                    if voice_channels is not None and isinstance(voice_channels, list):
                        PRESENCE_VOICE_CHANNELS = [str(ch) for ch in voice_channels]
                        logging.info(f"✅ Config updated: PRESENCE_VOICE_CHANNELS = {PRESENCE_VOICE_CHANNELS}")
                    else:
                        # API returned no presence_voice_channels key — means no config saved
                        # Use empty list to mean "monitor all voice channels" (backward compatible)
                        PRESENCE_VOICE_CHANNELS = []
                        logging.info("ℹ️ No presence_voice_channels configured, will monitor all voice channels")
                else:
                    logging.warning(f"⚠️ Failed to fetch config: HTTP {resp.status}")
    except Exception as e:
        logging.error(f"❌ Error fetching config from site: {e}")

async def get_verification_role_id(portal_host, portal_port, secret):
    global VERIFICATION_ROLE_ID
    if VERIFICATION_ROLE_ID is None:
        await update_config(portal_host, portal_port, secret)
    return VERIFICATION_ROLE_ID

async def get_presence_voice_channels(portal_host, portal_port, secret):
    """Return the list of configured voice channel IDs for presence monitoring.
    Returns [] if no configuration has been saved (meaning: monitor all voice channels).
    Returns a non-empty list of channel ID strings if configured (monitor only those).
    Returns None only if the config API could not be reached.
    """
    global PRESENCE_VOICE_CHANNELS, _config_loaded
    if not _config_loaded:
        await update_config(portal_host, portal_port, secret)
    return PRESENCE_VOICE_CHANNELS
