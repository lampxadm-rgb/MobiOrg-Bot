import logging

import discord

import events
import api_client
from guild_config import GuildConfig


def _escape_md(text: object) -> str:
    if text is None:
        return ''
    return discord.utils.escape_markdown(str(text), as_needed=True)


async def handle_test_commands(message, client, gc: GuildConfig | None):
    """Handle test/diagnostic prefix commands.

    Args:
        message: The Discord message.
        client: The discord.Client instance.
        gc: The GuildConfig for the message's guild (None if guild not managed).
    """
    content = message.content.strip()

    # --- !myroles : mostra i ruoli dell'utente nel server ---
    if content.lower().startswith('!myroles'):
        if message.guild is None:
            try:
                await message.reply("Sei in DM — nessun ruolo disponibile qui.")
            except Exception:
                pass
            return

        gm = message.guild.get_member(message.author.id)
        if gm is None:
            try:
                gm = await message.guild.fetch_member(message.author.id)
            except Exception:
                gm = None

        if not gm:
            try:
                await message.reply("Non sono riuscito a recuperare i tuoi ruoli (problema di cache/permessi).")
            except Exception:
                pass
            return

        role_names = [r.name for r in gm.roles if r.name != '@everyone']
        if not role_names:
            msg = "Non hai ruoli personalizzati"
        else:
            msg = "I tuoi ruoli: " + ", ".join(role_names)
        try:
            await message.reply(msg)
        except Exception:
            pass
        return

    # --- !testconnection / /testconnection : verifica connessione al database via sito ---
    if content.lower().startswith('!testconnection') or content.lower().startswith('/testconnection'):
        if gc is None:
            try:
                await message.reply("❌ Guild non gestita dal bot.")
            except Exception:
                pass
            return

        try:
            await message.reply("🔄 Test connessione in corso...")

            data = await api_client.api_post(
                gc.portal_host_internal, gc.portal_port_internal, '/api/bot/test',
                payload={}, secret=gc.bot_secret, org_tag=gc.org_tag,
                timeout_total=10, timeout_connect=5, timeout_read=5,
            )

            if data and data.get('status') == 'ok' and 'http_status' not in data:
                db_status = data.get('database', 'N/A')
                user_count = data.get('user_count', 'N/A')
                msg = f"✅ Connessione OK!\n📊 Database: {db_status}\n👥 Utenti registrati: {user_count}"
            else:
                msg = f"⚠️ Connessione parziale: {data.get('message', 'Errore sconosciuto') if data else 'Nessuna risposta dal sito'}"

            await message.reply(msg)
        except Exception as e:
            logging.error(f"Errore test connessione: {e}")
            try:
                await message.reply(f"❌ Errore: {e}")
            except Exception:
                pass
        return

    # --- !partecipa / !declina / !annulla / !forse : admin test commands for event signups ---
    if content.lower().startswith('!partecipa ') or content.lower().startswith('!declina ') or content.lower().startswith('!annulla ') or content.lower().startswith('!forse '):
        if not message.guild or gc is None:
            return

        # Check permissions
        is_authorized = message.author.id == message.guild.owner_id or message.author.guild_permissions.manage_events
        if not is_authorized:
            return

        if content.lower().startswith('!partecipa '):
            status = 'accepted'
        elif content.lower().startswith('!declina '):
            status = 'declined'
        elif content.lower().startswith('!forse '):
            status = 'maybe'
        else:
            status = 'removed'

        # Get target user
        if not message.mentions:
            await message.reply("Menziona un utente: !partecipa @utente, !declina @utente, !annulla @utente o !forse @utente")
            return

        target_user = message.mentions[0]

        # Find event message
        event_message = None
        if message.reference:
            try:
                ref_msg = await message.channel.fetch_message(message.reference.message_id)
                if ref_msg.author == client.user and ref_msg.embeds:
                    event_message = ref_msg
            except:
                pass

        if not event_message:
            # Search in history
            async for msg in message.channel.history(limit=20):
                if msg.author == client.user and msg.embeds and msg.id != message.id:
                    if msg.embeds[0].title and msg.embeds[0].title.startswith("📅"):
                        event_message = msg
                        break

        if not event_message:
            await message.reply("Non ho trovato un messaggio evento recente o risposto.")
            return

        # Simulate action
        user_data = {
            'name': target_user.name,
            'display_name': target_user.display_name,
            'nick': target_user.nick if hasattr(target_user, 'nick') else None,
            'roles': [{'id': r.id, 'name': r.name} for r in target_user.roles if r.name != '@everyone'] if hasattr(target_user, 'roles') else []
        }

        # Call site with force_expired=True for admins using commands (per-guild)
        res = await events.send_signup_to_site(gc, target_user.id, event_message.id, status, user_data, force_expired=True)

        if res and res.get('status') == 'ok':
            if not event_message.embeds:
                await message.reply("Errore: il messaggio evento non contiene embed.")
                return

            trace = f"testcmd:{message.id}:{event_message.id}:{target_user.id}:{status}"

            embed = events._rebuild_event_embed(event_message, res, trace=trace)
            if embed is None:
                await message.reply("Errore: il messaggio evento non contiene embed.")
                return

            try:
                await events._apply_event_embed_edit(event_message, embed, trace=trace)
            except Exception as e:
                logging.error(f"Failed to edit event message in test command: {e}")
        else:
            error_msg = res.get('message', 'Errore sconosciuto') if res else "Errore di comunicazione con il sito."
            await message.reply(f"Errore: {error_msg}")