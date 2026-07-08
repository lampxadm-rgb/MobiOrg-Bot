import logging

import api_client

# Cached config values fetched from the site (/api/bot/config)
VERIFICATION_ROLE_ID = None
# Cached voice channel IDs for presence monitoring
# None = not yet loaded from API
# [] = no config saved on site (monitor ALL voice channels)
# ["123", "456"] = specific channels configured (monitor only those)
PRESENCE_VOICE_CHANNELS = None
# Org tag from site config (default 'DSC' until first config fetch)
ORG_TAG = 'DSC'
# Site public URL (from site config, used in DM messages)
SITE_URL = ''
# Bot event settings (defaults match the PHP defaults)
EVENT_PRESENCE = 50.0
EVENT_CHECK_INTERVAL = 60
EVENTS_CLEANUP_INTERVAL = 300
EVENT_CLEANUP_DELAY_HOURS = 24.0
_config_loaded = False

async def update_config(portal_host, portal_port, secret):
    global VERIFICATION_ROLE_ID, PRESENCE_VOICE_CHANNELS, ORG_TAG, SITE_URL
    global EVENT_PRESENCE, EVENT_CHECK_INTERVAL, EVENTS_CLEANUP_INTERVAL, EVENT_CLEANUP_DELAY_HOURS
    global _config_loaded

    data = await api_client.api_get(
        portal_host, portal_port, '/api/bot/config',
        secret=secret, org_tag=ORG_TAG, timeout_total=10,
    )

    if data is None:
        logging.warning("⚠️ Failed to fetch config: network/timeout error")
        return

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

    # Cache org tag from site config
    org_tag = data.get('org_tag')
    if org_tag:
        ORG_TAG = str(org_tag)
        logging.info(f"✅ Config updated: ORG_TAG = {ORG_TAG}")

    # Cache site URL
    site_url = data.get('site_url')
    if site_url:
        SITE_URL = str(site_url)
        logging.info(f"✅ Config updated: SITE_URL = {SITE_URL}")

    # Cache bot event settings
    if 'event_presence' in data:
        EVENT_PRESENCE = float(data['event_presence'])
    if 'event_check_interval' in data:
        EVENT_CHECK_INTERVAL = int(data['event_check_interval'])
    if 'events_cleanup_interval' in data:
        EVENTS_CLEANUP_INTERVAL = int(data['events_cleanup_interval'])
    if 'event_cleanup_delay_hours' in data:
        EVENT_CLEANUP_DELAY_HOURS = float(data['event_cleanup_delay_hours'])
    logging.info(f"✅ Config updated: EVENT_PRESENCE={EVENT_PRESENCE}, CHECK_INTERVAL={EVENT_CHECK_INTERVAL}, CLEANUP_INTERVAL={EVENTS_CLEANUP_INTERVAL}, CLEANUP_DELAY_HOURS={EVENT_CLEANUP_DELAY_HOURS}")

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

def get_org_tag() -> str:
    """Return the cached org tag (from site config or default fallback)."""
    return ORG_TAG

def get_site_url() -> str:
    """Return the cached site public URL (from site config)."""
    return SITE_URL

def get_event_presence() -> float:
    return EVENT_PRESENCE

def get_event_check_interval() -> int:
    return EVENT_CHECK_INTERVAL

def get_events_cleanup_interval() -> int:
    return EVENTS_CLEANUP_INTERVAL

def get_event_cleanup_delay_hours() -> float:
    return EVENT_CLEANUP_DELAY_HOURS
