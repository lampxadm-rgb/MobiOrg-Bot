#!/usr/bin/env python3
"""
Script per verificare i permessi del bot Discord e lo stato degli intents
Mostra informazioni dettagliate su permessi, ruoli, e configurazione
"""

import os
import asyncio
import discord
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.getenv('DISCORD_TOKEN')

if not TOKEN:
    print("❌ ERRORE: DISCORD_TOKEN non trovato in .env")
    exit(1)

# Configurazione intents
intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.message_content = True

client = discord.Client(intents=intents)


@client.event
async def on_ready():
    print("\n" + "="*60)
    print(f"✅ Bot connesso come: {client.user}")
    print(f"   ID Bot: {client.user.id}")
    print("="*60 + "\n")

    # Stampa stato degli intents
    print("📋 INTENTS ABILITATI:")
    print(f"   • Guilds: {intents.guilds}")
    print(f"   • Members: {intents.members}")
    print(f"   • Message Content: {intents.message_content}")
    print()

    # Per ogni guild del bot
    if not client.guilds:
        print("❌ Il bot non è membro di nessun server!")
        await client.close()
        return

    for guild in client.guilds:
        print("-" * 60)
        print(f"🏠 SERVER: {guild.name}")
        print(f"   ID: {guild.id}")
        print(f"   Proprietario: {guild.owner}")
        print(f"   Membri totali: {guild.member_count}")
        print()

        # Informazioni sul bot nel server
        bot_member = guild.get_member(client.user.id)
        if bot_member:
            print(f"🤖 BOT NEL SERVER:")
            print(f"   Nome display: {bot_member.display_name}")
            print(f"   Nick: {bot_member.nick if bot_member.nick else '(nessuno)'}")
            print(f"   Ruoli: {', '.join([r.name for r in bot_member.roles if r.name != '@everyone']) or '(nessuno)'}")
            print()

            # Permessi del bot
            permissions = bot_member.guild_permissions
            print(f"🔑 PERMESSI DEL BOT:")
            print(f"   • Administrator: {'✅' if permissions.administrator else '❌'}")
            print(f"   • Manage Guild: {'✅' if permissions.manage_guild else '❌'}")
            print(f"   • Manage Roles: {'✅' if permissions.manage_roles else '❌'}")
            print(f"   • View Members: {'✅' if permissions.view_audit_log else '❌'}")
            print(f"   • Send Messages: {'✅' if permissions.send_messages else '❌'}")
            print(f"   • Embed Links: {'✅' if permissions.embed_links else '❌'}")
            print(f"   • Read Message History: {'✅' if permissions.read_message_history else '❌'}")
            print()

            # Verifica la capacità di leggere i membri
            print(f"📊 VERIFICA MEMBERS INTENT:")
            try:
                # Prova a leggere i membri
                member_count = 0
                users_with_nick = 0
                users_with_roles = 0

                async for member in guild.fetch_members(limit=10):  # Prova con i primi 10
                    member_count += 1
                    if member.nick:
                        users_with_nick += 1
                    if len(member.roles) > 1:  # Più di @everyone
                        users_with_roles += 1
                    print(f"   Membro: {member.name} | nick: {member.nick} | ruoli: {len(member.roles)-1}")

                print()
                print(f"   ✅ Members Intent FUNZIONA!")
                print(f"      - Membri letti: {member_count}")
                print(f"      - Con nick: {users_with_nick}/{member_count}")
                print(f"      - Con ruoli personalizzati: {users_with_roles}/{member_count}")

            except discord.Forbidden:
                print(f"   ❌ ERRORE: Permesso negato. Il bot non ha accesso ai membri.")
                print(f"      Soluzione: Abilita 'SERVER MEMBERS INTENT' nel Developer Portal")
            except Exception as e:
                print(f"   ❌ ERRORE: {e}")

        else:
            print(f"❌ Il bot non è membro di questo server!")

        print()

    print("="*60)
    print("✅ Verifica completata!")
    print("="*60 + "\n")

    # Suggerimenti finali
    print("📝 SUGGERIMENTI:")
    print()
    print("Se vedi ❌ su 'Members Intent FUNZIONA!':")
    print("1. Vai su https://discord.com/developers/applications")
    print("2. Seleziona la tua applicazione bot")
    print("3. Vai su 'Bot' nel menu")
    print("4. Abilita 'SERVER MEMBERS INTENT' in Privileged Gateway Intents")
    print("5. Salva e riavvia il bot")
    print()

    if intents.members:
        print("✅ L'intent 'members' è abilitato nel codice.")
    else:
        print("❌ L'intent 'members' NON è abilitato nel codice!")
        print("   Modifica sfo_portal.py e aggiungi: intents.members = True")
    print()

    await client.close()


# Avvia il bot
try:
    client.run(TOKEN)
except Exception as e:
    print(f"❌ Errore di connessione: {e}")
    exit(1)
