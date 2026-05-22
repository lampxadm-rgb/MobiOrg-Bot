import discord
import events
import os


def _escape_md(text: object) -> str:
    if text is None:
        return ''
    return discord.utils.escape_markdown(str(text), as_needed=True)


def _fmt_list(items) -> str:
    if not items:
        return 'Nessuno'
    safe_items = [_escape_md(x) for x in items if x is not None]
    return '\n'.join(safe_items) if safe_items else 'Nessuno'

async def handle_test_commands(message, client):
    content = message.content.strip()
    
    if content.lower().startswith('!partecipa ') or content.lower().startswith('!declina ') or content.lower().startswith('!annulla ') or content.lower().startswith('!forse '):
        # Check permissions
        if not message.guild:
            return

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
                    # Check if it looks like an event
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
        
        # Call site with force_expired=True for admins using commands
        res = await events.send_signup_to_site(target_user.id, event_message.id, status, user_data, force_expired=True)
        
        if res and res.get('status') == 'ok':
            # Update Embed (Logic aligned with events.py)
            if not event_message.embeds:
                await message.reply("Errore: il messaggio evento non contiene embed.")
                return

            embed = event_message.embeds[0]
            trace = f"testcmd:{message.id}:{event_message.id}:{target_user.id}:{status}"
            
            # Keep image as embed image (big, below fields) and avoid duplicates
            image_filename = events._find_image_attachment_filename(event_message, embed)
            if image_filename:
                embed.set_image(url=f"attachment://{image_filename}")
                embed.set_thumbnail(url=None)
            else:
                if embed.thumbnail and getattr(embed.thumbnail, 'url', None):
                    embed.set_image(url=None)
            
            accepted_list = res.get('accepted', [])
            maybe_list = res.get('maybe', [])
            declined_list = res.get('declined', [])
            
            new_fields = []
            is_squad_section = False
            
            for f in embed.fields:
                name_lower = f.name.lower()
                if "partecipano" in name_lower or "forse" in name_lower or "declinano" in name_lower:
                    is_squad_section = False
                    continue
                if "assegnazioni" in name_lower:
                    is_squad_section = False
                    continue
                if "squadre" in name_lower:
                    is_squad_section = True
                    continue
                
                # Check for squad fields (icon indicator)
                if f.name.startswith("🛡️"):
                    continue
                
                # Check for layout spacers
                if f.name == "\u200b":
                    continue
                
                if is_squad_section:
                    continue
                    
                new_fields.append(f)
            
            embed.clear_fields()
            for f in new_fields:
                embed.add_field(name=f.name, value=f.value, inline=f.inline)
            
            if res.get('allow_join', True):
                acc_chunks = events._chunk_list(accepted_list)
                for i, chunk in enumerate(acc_chunks):
                    title = f"✅ Partecipano ({len(accepted_list)})" if i == 0 else "✅ Partecipano (cont.)"
                    embed.add_field(name=title, value=chunk, inline=True)

            if res.get('allow_maybe'):
                maybe_chunks = events._chunk_list(maybe_list)
                for i, chunk in enumerate(maybe_chunks):
                    title = f"❓ Forse ({len(maybe_list)})" if i == 0 else "❓ Forse (cont.)"
                    embed.add_field(name=title, value=chunk, inline=True)

            if res.get('allow_decline', True):
                dec_chunks = events._chunk_list(declined_list)
                for i, chunk in enumerate(dec_chunks):
                    title = f"❌ Declinano ({len(declined_list)})" if i == 0 else "❌ Declinano (cont.)"
                    embed.add_field(name=title, value=chunk, inline=True)
            
            if 'squads' in res and res['squads']:
                embed.add_field(name="\u200b", value="\u200b", inline=True)
                squads_list = list(res['squads'] or [])
                for idx, sq in enumerate(squads_list):
                    lines = []
                    # Sort members: Leader first
                    sorted_members = sorted(sq['members'], key=lambda x: bool(x.get('is_leader')), reverse=True)
                    for m in sorted_members:
                        icon = "👑 " if m.get('is_leader') else "• "
                        name = _escape_md(m.get('name'))
                        set_label = _escape_md(m.get('set_name')) if m.get('set_name') else ''
                        if set_label:
                            lines.append(f"{icon}{name} ({set_label})")
                        else:
                            lines.append(f"{icon}{name}")
                    val = '\n'.join(lines) if lines else "Nessun membro"
                    s_name = _escape_md(sq.get('name'))
                    embed.add_field(name=f"🛡️ **{s_name}**", value=val, inline=True)
                    # Force a 2-column layout by filling the 3rd slot with an invisible spacer.
                    if (idx % 2) == 1:
                        embed.add_field(name="\u200b", value="\u200b", inline=True)

            if 'assignments' in res and res['assignments']:
                assign_lines = []
                for a in res['assignments']:
                    # Handle both old keys (just in case) and new keys
                    u_name = _escape_md(a.get('user_name', a.get('user', 'Unknown')))
                    v_name = _escape_md(a.get('vehicle_name', a.get('vehicle', 'Unknown')))
                    l_name = _escape_md(a.get('location_name', 'Unknown'))
                    assign_lines.append(f"**{u_name}**: {v_name} @ {l_name}")
                embed.add_field(name="🚀 Assegnazioni", value='\n'.join(assign_lines), inline=False)
            
            attachments_to_keep = list(getattr(event_message, 'attachments', []) or [])
            if attachments_to_keep:
                await events._safe_message_edit(
                    event_message,
                    embed=embed,
                    allowed_mentions=discord.AllowedMentions.none(),
                    attachments=attachments_to_keep,
                    _trace=trace,
                )
            else:
                await events._safe_message_edit(
                    event_message,
                    embed=embed,
                    allowed_mentions=discord.AllowedMentions.none(),
                    _trace=trace,
                )
        else:
            error_msg = res.get('message', 'Errore sconosciuto') if res else "Errore di comunicazione con il sito."
            await message.reply(f"Errore: {error_msg}")
