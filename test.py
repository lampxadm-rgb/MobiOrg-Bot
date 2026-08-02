"""Legacy prefix-command module — MIGRATED to bot/commands.py.

All former prefix commands (!partecipa, !declina, !annulla, !forse,
!myroles, !testconnection) are now slash commands under the /mobiorg
group (see bot/commands.py). This module is kept only for backwards
import compatibility; ``handle_test_commands`` is a no-op.

The bot no longer dispatches prefix commands (on_message in dsc_portal.py
is a no-op), so this module is effectively dead code. Safe to remove once
no external references remain.
"""

import logging

import discord

_log = logging.getLogger(__name__)


async def handle_test_commands(message, client, gc) -> None:
    """Deprecated no-op.

    Former prefix commands have been migrated to /mobiorg slash commands.
    Kept only so any stale caller doesn't crash; it does nothing.
    """
    _log.debug("handle_test_commands is a no-op (prefix commands migrated to /mobiorg)")
    return


def _escape_md(text: object) -> str:
    """Escape Markdown special characters from a string (kept for any
    external callers; bot/commands.py has its own copy)."""
    if text is None:
        return ''
    return discord.utils.escape_markdown(str(text), as_needed=True)
