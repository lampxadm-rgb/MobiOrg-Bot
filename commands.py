"""MobiOrg slash command group.

Consolidates all former prefix commands (!partecipa, !declina, !annulla,
!forse, !registrami, !resetpassword, !myroles, !testconnection) under a
single ``/mobiorg`` slash-command group with a nested ``test`` subgroup.

Event discovery for the test sub-commands reads the bot's own event embeds
directly from the interaction channel history (no site API call) — the
embed message id is exactly what ``events.send_signup_to_site`` needs.

All command names and user-facing strings are in English. A full i18n pass
on the whole bot is a separate effort; this module is English-first.
"""

from __future__ import annotations

import logging

import discord
from discord import app_commands

import events
import api_client
from guild_routing import routing_manager
from guild_config import GuildConfig

_log = logging.getLogger(__name__)

# Set by register_setup() — the discord.Client instance (for embed-author
# checks in the autocomplete + the event-message fetch).
_client: discord.Client | None = None


def _escape_md(text: object) -> str:
    if text is None:
        return ''
    return discord.utils.escape_markdown(str(text), as_needed=True)


# ── Command group ──────────────────────────────────────────────────────

mobiorg = app_commands.Group(
    name="mobiorg",
    description="MobiOrg commands",
)
test_group = app_commands.Group(
    name="test",
    description="Test commands",
    parent=mobiorg,
)


# ── Helpers ────────────────────────────────────────────────────────────

def _gc_for(interaction: discord.Interaction) -> GuildConfig | None:
    """Resolve the per-guild GuildConfig for an interaction."""
    if interaction.guild is None:
        return None
    return routing_manager.get(interaction.guild.id)


async def _has_verification_role(member: discord.Member, gc: GuildConfig) -> bool:
    """True if the member has the configured verification role, or is the
    guild owner / administrator (owner/admin bypass the verification gate,
    mirroring the former !registrami / !resetpassword logic)."""
    verif_id = gc.verification_role_id
    if verif_id:
        for role in member.roles:
            if str(role.id) == verif_id:
                return True
    if member.guild.owner_id == member.id:
        return True
    if member.guild_permissions.administrator:
        return True
    return False


def _event_display_name(title: str | None) -> str:
    """Strip the "📅 " prefix (and an optional "[category] " prefix) from an
    event embed title for display in autocomplete choices."""
    if not title:
        return "(untitled event)"
    name = title
    if name.startswith("📅 "):
        name = name[len("📅 "):]
    # Optional "[Category] " prefix used when a category is set
    if name.startswith("["):
        close = name.find("]")
        if close != -1 and close + 1 < len(name):
            name = name[close + 1:].lstrip()
    return name or "(untitled event)"


async def event_autocomplete(
    interaction: discord.Interaction,
    current: str,
) -> list[app_commands.Choice[str]]:
    """Autocomplete for the ``event`` parameter of the test sub-commands.

    Scans the interaction channel history for the bot's own event embeds
    (title starts with "📅") and returns them as choices whose value is the
    message id (stringified) — exactly what ``send_signup_to_site`` needs.
    """
    if _client is None or interaction.channel is None:
        return []
    choices: list[app_commands.Choice[str]] = []
    current_lower = current.lower().strip()
    try:
        async for msg in interaction.channel.history(limit=50):
            if msg.author != _client.user:
                continue
            if not msg.embeds:
                continue
            embed = msg.embeds[0]
            if not embed.title or not embed.title.startswith("📅"):
                continue
            display = _event_display_name(embed.title)
            if current_lower and current_lower not in display.lower():
                continue
            choices.append(app_commands.Choice(name=display[:100], value=str(msg.id)))
            if len(choices) >= 25:  # Discord autocomplete limit
                break
    except discord.HTTPException as e:
        _log.warning(f"event_autocomplete: history fetch failed: {e}")
    return choices


async def _resolve_event_message(
    interaction: discord.Interaction,
    event: str,
) -> discord.Message | None:
    """Fetch the event message by id (the ``event`` param value).

    Returns None and sends an ephemeral error if the message can't be
    fetched or isn't a bot embed with a 📅-prefixed title.
    """
    if interaction.channel is None:
        await interaction.followup.send(
            "This command must be run in a server text channel."
        )
        return None
    try:
        event_id = int(event)
    except (TypeError, ValueError):
        await interaction.followup.send(
            "Invalid event selection. Please pick an event from the autocomplete list."
        )
        return None
    try:
        msg = await interaction.channel.fetch_message(event_id)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException) as e:
        _log.warning(f"event message fetch failed (id={event_id}): {e}")
        await interaction.followup.send(
            "Could not find the event message. Run this command in the event "
            "channel and select an event from the autocomplete list."
        )
        return None
    if _client is not None and msg.author != _client.user:
        await interaction.followup.send("The selected message is not an event embed.")
        return None
    if not msg.embeds or not msg.embeds[0].title or not msg.embeds[0].title.startswith("📅"):
        await interaction.followup.send("The selected message is not an event embed.")
        return None
    return msg


_STATUS_BY_CMD = {
    "join": "accepted",
    "decline": "declined",
    "maybe": "maybe",
    "leave": "removed",
}


async def _run_signup(
    interaction: discord.Interaction,
    member: discord.Member,
    event: str,
    status: str,
) -> None:
    """Shared body for join/decline/maybe/leave test sub-commands."""
    gc = _gc_for(interaction)
    if interaction.guild is None or gc is None:
        await interaction.followup.send("Guild not managed by the bot.")
        return

    # Permission gate: owner or manage_events (same as former !partecipa)
    author = interaction.user
    if not isinstance(author, discord.Member):
        await interaction.followup.send("This command must be run in a server.")
        return
    is_authorized = author.id == interaction.guild.owner_id or author.guild_permissions.manage_events
    if not is_authorized:
        await interaction.followup.send("You are not authorized to use this command.")
        return

    event_message = await _resolve_event_message(interaction, event)
    if event_message is None:
        return

    user_data = {
        'name': member.name,
        'display_name': member.display_name,
        'nick': member.nick if hasattr(member, 'nick') else None,
        'roles': [
            {'id': r.id, 'name': r.name}
            for r in member.roles if r.name != '@everyone'
        ] if hasattr(member, 'roles') else [],
    }

    res = await events.send_signup_to_site(
        gc, member.id, event_message.id, status, user_data, force_expired=True
    )

    if res and res.get('status') == 'ok':
        if not event_message.embeds:
            await interaction.followup.send("Error: the event message has no embed.")
            return
        trace = f"slashcmd:{interaction.id}:{event_message.id}:{member.id}:{status}"
        embed = events._rebuild_event_embed(event_message, res, trace=trace)
        if embed is None:
            await interaction.followup.send("Error: the event message has no embed.")
            return
        try:
            await events._apply_event_embed_edit(event_message, embed, trace=trace)
        except Exception as e:
            _log.error(f"Failed to edit event message in slash command: {e}")
        await interaction.followup.send(
            f"✅ Signup updated for {member.mention} as **{status}**."
        )
    else:
        error_msg = res.get('message', 'Unknown error') if res else "Site communication error."
        await interaction.followup.send(f"❌ {error_msg}")


# ── Top-level subcommands ──────────────────────────────────────────────

@mobiorg.command(name="register", description="Register your Discord account on the site")
async def register(interaction: discord.Interaction) -> None:
    """Self-registration: creates a site account and DMs a temp password.
    Requires the verification role (owner/admin bypass)."""
    gc = _gc_for(interaction)
    if interaction.guild is None or gc is None:
        await interaction.response.send_message(
            "This command must be run in a managed server.", ephemeral=True
        )
        return
    member = interaction.user
    if not isinstance(member, discord.Member):
        # Resolve the full member object for roles
        try:
            member = await interaction.guild.fetch_member(interaction.user.id)
        except discord.HTTPException:
            await interaction.response.send_message(
                "Could not resolve your member object.", ephemeral=True
            )
            return

    if not await _has_verification_role(member, gc):
        await interaction.response.send_message(
            "❌ You need the verification role to register.", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)

    roles = []
    for role in member.roles:
        if role.name != '@everyone':
            roles.append({'id': role.id, 'name': role.name})
    if member.id == interaction.guild.owner_id:
        roles.append({'id': 'DISCORD_OWNER', 'name': 'Discord Owner'})
    if member.guild_permissions.administrator:
        roles.append({'id': 'DISCORD_ADMIN', 'name': 'Discord Admin'})

    payload = {
        'discord_id': member.id,
        'name': member.name,
        'display_name': getattr(member, 'display_name', member.name),
        'nick': member.nick,
        'roles': roles,
    }

    data = await api_client.api_post(
        gc.portal_host_internal, gc.portal_port_internal, '/api/bot/register',
        payload=payload, secret=gc.bot_secret, org_tag=gc.org_tag,
        timeout_total=30, timeout_connect=10, timeout_read=10,
    )

    if data is None:
        _log.error(f"[{gc.slug}] Network error during registration for {member.name}")
        await interaction.followup.send(
            "❌ Network error: the site is unreachable. Try again in a few minutes."
        )
        return

    if data.get('status') == 'ok' and 'http_status' not in data:
        password = data.get('password')
        await interaction.followup.send(
            f"✅ Registration request sent for {member.mention}. I'll DM you the password."
        )
        if password:
            try:
                dm = await member.create_dm()
                await dm.send(
                    f"Your temporary password for the site is: {password}\n"
                    f"Save it and change it after first login at {gc.public_site_url}."
                )
            except Exception as dm_err:
                _log.error(f"DM send failed: {dm_err}")
                await interaction.followup.send(
                    f"⚠️ Couldn't DM you the password: {dm_err}"
                )
    else:
        await interaction.followup.send(
            f"❌ Registration error: {data.get('message', 'Unknown error')}"
        )


@mobiorg.command(name="resetpassword", description="Reset your site password and DM you a new one")
async def resetpassword(interaction: discord.Interaction) -> None:
    """Self password reset: calls /api/bot/reset-password and DMs the new
    password. Requires the verification role (owner/admin bypass)."""
    gc = _gc_for(interaction)
    if interaction.guild is None or gc is None:
        await interaction.response.send_message(
            "This command must be run in a managed server.", ephemeral=True
        )
        return
    member = interaction.user
    if not isinstance(member, discord.Member):
        try:
            member = await interaction.guild.fetch_member(interaction.user.id)
        except discord.HTTPException:
            await interaction.response.send_message(
                "Could not resolve your member object.", ephemeral=True
            )
            return

    if not await _has_verification_role(member, gc):
        await interaction.response.send_message(
            "❌ You need the verification role to reset your password.", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)

    payload = {'discord_id': member.id}
    data = await api_client.api_post(
        gc.portal_host_internal, gc.portal_port_internal, '/api/bot/reset-password',
        payload=payload, secret=gc.bot_secret, org_tag=gc.org_tag,
        timeout_total=30, timeout_connect=10, timeout_read=10,
    )

    if data is None:
        _log.error(f"[{gc.slug}] Network error during password reset for {member.name}")
        await interaction.followup.send(
            "❌ Network error: the site is unreachable. Try again in a few minutes."
        )
        return

    if data.get('status') == 'ok' and 'http_status' not in data:
        password = data.get('password', '')
        await interaction.followup.send(
            f"✅ Password reset successfully for {member.mention}. I'll DM you the new password."
        )
        if password:
            try:
                dm = await member.create_dm()
                await dm.send(
                    f"Your new temporary password for the site is: {password}\n"
                    f"Save it and change it after first login at {gc.public_site_url}."
                )
            except Exception as dm_err:
                _log.error(f"DM send failed: {dm_err}")
                await interaction.followup.send(
                    f"⚠️ Couldn't DM you the password: {dm_err}"
                )
    else:
        await interaction.followup.send(
            f"❌ Password reset error: {data.get('message', 'Unknown error')}"
        )


@mobiorg.command(name="myroles", description="Show your roles in this server")
async def myroles(interaction: discord.Interaction) -> None:
    if interaction.guild is None:
        await interaction.response.send_message(
            "You're in a DM — no roles available here.", ephemeral=True
        )
        return
    member = interaction.user
    if not isinstance(member, discord.Member):
        try:
            member = await interaction.guild.fetch_member(interaction.user.id)
        except discord.HTTPException:
            member = None
    if member is None:
        await interaction.response.send_message(
            "Couldn't fetch your roles (cache/permission issue).", ephemeral=True
        )
        return
    role_names = [r.name for r in member.roles if r.name != '@everyone']
    if not role_names:
        msg = "You have no custom roles."
    else:
        msg = "Your roles: " + ", ".join(role_names)
    await interaction.response.send_message(msg, ephemeral=True)


@mobiorg.command(name="testconnection", description="Test the connection to the site database")
async def testconnection(interaction: discord.Interaction) -> None:
    gc = _gc_for(interaction)
    if interaction.guild is None or gc is None:
        await interaction.response.send_message(
            "❌ Guild not managed by the bot.", ephemeral=True
        )
        return
    await interaction.response.defer(ephemeral=True)
    try:
        data = await api_client.api_post(
            gc.portal_host_internal, gc.portal_port_internal, '/api/bot/test',
            payload={}, secret=gc.bot_secret, org_tag=gc.org_tag,
            timeout_total=10, timeout_connect=5, timeout_read=5,
        )
        if data and data.get('status') == 'ok' and 'http_status' not in data:
            db_status = data.get('database', 'N/A')
            user_count = data.get('user_count', 'N/A')
            msg = f"✅ Connection OK!\n📊 Database: {db_status}\n👥 Registered users: {user_count}"
        else:
            msg = (
                "⚠️ Partial connection: "
                + (data.get('message', 'Unknown error') if data else 'No response from site')
            )
        await interaction.followup.send(msg)
    except Exception as e:
        _log.error(f"Connection test error: {e}")
        await interaction.followup.send(f"❌ Error: {e}")


@mobiorg.command(name="help", description="Show available MobiOrg commands")
async def help(interaction: discord.Interaction) -> None:
    embed = discord.Embed(
        title="MobiOrg Commands",
        description="All commands are available under `/mobiorg`.",
        color=0x00ff00,
    )
    embed.add_field(
        name="/mobiorg register",
        value="Register your Discord account on the site (requires verification role).",
        inline=False,
    )
    embed.add_field(
        name="/mobiorg resetpassword",
        value="Reset your site password — a new one is DM'd to you (requires verification role).",
        inline=False,
    )
    embed.add_field(
        name="/mobiorg myroles",
        value="Show your roles in this server.",
        inline=False,
    )
    embed.add_field(
        name="/mobiorg testconnection",
        value="Test the connection to the site database (admin/owner).",
        inline=False,
    )
    embed.add_field(
        name="/mobiorg help",
        value="Show this help message.",
        inline=False,
    )
    embed.add_field(
        name="/mobiorg test join | decline | maybe | leave",
        value=(
            "Force a member's signup status on an event (admin/owner — manage_events). "
            "Run in the event channel; pick the event from the autocomplete list.\n"
            "• **join** — mark as participating\n"
            "• **decline** — mark as declined\n"
            "• **maybe** — mark as maybe\n"
            "• **leave** — remove the signup"
        ),
        inline=False,
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)


# ── test subgroup ──────────────────────────────────────────────────────

@test_group.command(name="join", description="Force-signup a member to an event as accepted")
@app_commands.describe(
    member="The member to sign up",
    event="Pick the event from the autocomplete list (run in the event channel)",
)
@app_commands.autocomplete(event=event_autocomplete)
async def test_join(interaction: discord.Interaction, member: discord.Member, event: str) -> None:
    await interaction.response.defer(ephemeral=True)
    await _run_signup(interaction, member, event, _STATUS_BY_CMD["join"])


@test_group.command(name="decline", description="Mark a member as declined on an event")
@app_commands.describe(
    member="The member to mark as declined",
    event="Pick the event from the autocomplete list (run in the event channel)",
)
@app_commands.autocomplete(event=event_autocomplete)
async def test_decline(interaction: discord.Interaction, member: discord.Member, event: str) -> None:
    await interaction.response.defer(ephemeral=True)
    await _run_signup(interaction, member, event, _STATUS_BY_CMD["decline"])


@test_group.command(name="maybe", description="Mark a member as maybe on an event")
@app_commands.describe(
    member="The member to mark as maybe",
    event="Pick the event from the autocomplete list (run in the event channel)",
)
@app_commands.autocomplete(event=event_autocomplete)
async def test_maybe(interaction: discord.Interaction, member: discord.Member, event: str) -> None:
    await interaction.response.defer(ephemeral=True)
    await _run_signup(interaction, member, event, _STATUS_BY_CMD["maybe"])


@test_group.command(name="leave", description="Remove a member's signup from an event")
@app_commands.describe(
    member="The member whose signup to remove",
    event="Pick the event from the autocomplete list (run in the event channel)",
)
@app_commands.autocomplete(event=event_autocomplete)
async def test_leave(interaction: discord.Interaction, member: discord.Member, event: str) -> None:
    await interaction.response.defer(ephemeral=True)
    await _run_signup(interaction, member, event, _STATUS_BY_CMD["leave"])


# ── Setup ──────────────────────────────────────────────────────────────

def register_setup(client: discord.Client) -> None:
    """Register the /mobiorg group on the client's command tree.

    Call once in on_ready (guarded against re-runs). Per-guild syncing is
    performed separately by the caller via ``sync_commands()``.
    """
    global _client
    _client = client
    if mobiorg not in client.tree.get_commands():
        client.tree.add_command(mobiorg)
    _log.info("Registered /mobiorg slash command group")


async def sync_commands(client: discord.Client) -> None:
    """Sync the command tree globally (commands are the same for all guilds).

    The /mobiorg command group is identical for every guild — only the
    *execution* is per-guild (the callback resolves the GuildConfig via
    ``routing_manager.get(interaction.guild_id)`` and calls the correct org
    container). So the command *registration* is global: a single
    ``tree.sync()`` (no ``guild=``) pushes it to Discord once, and it's
    available in every guild the bot is in — including new guilds that join
    later, with no per-guild sync needed.

    Data isolation is guaranteed at execution time by the routing table, NOT
    by the command registration scope. A command run in guild A resolves
    guild A's GuildConfig and calls guild A's container — it can never reach
    guild B's data regardless of how the command was registered.

    Downside: global commands can take up to 1 hour to appear in every guild
    (Discord cache propagation). In practice it's usually faster.

    Idempotent (Discord diffs the payload).
    """
    try:
        synced = await client.tree.sync()
        _log.info(f"Global slash command sync — {len(synced)} command(s) pushed")
        for c in synced:
            _log.info(f"  - {c.name}")
    except Exception as e:
        _log.error(f"Failed to sync slash commands globally: {e}")