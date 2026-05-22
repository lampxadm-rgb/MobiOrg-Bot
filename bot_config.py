import os
import aiohttp
import logging
from aiohttp.resolver import ThreadedResolver

# Cached Role ID
VERIFICATION_ROLE_ID = None

async def update_config(portal_host, portal_port, secret):
    global VERIFICATION_ROLE_ID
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
                    new_role_id = data.get('verification_role_id')
                    if new_role_id:
                        VERIFICATION_ROLE_ID = str(new_role_id)
                        logging.info(f"✅ Config updated: VERIFICATION_ROLE_ID = {VERIFICATION_ROLE_ID}")
                    else:
                        logging.warning("⚠️ Config endpoint returned no verification_role_id")
                else:
                    logging.warning(f"⚠️ Failed to fetch config: HTTP {resp.status}")
    except Exception as e:
        logging.error(f"❌ Error fetching config from site: {e}")

async def get_verification_role_id(portal_host, portal_port, secret):
    global VERIFICATION_ROLE_ID
    if VERIFICATION_ROLE_ID is None:
        await update_config(portal_host, portal_port, secret)
    return VERIFICATION_ROLE_ID
