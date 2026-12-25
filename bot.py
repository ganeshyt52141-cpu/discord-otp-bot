import os
import re
import sqlite3
import requests
import discord
from discord import app_commands

TOKEN = os.getenv("DISCORD_TOKEN")
API = "https://tempfastmail.com"

db = sqlite3.connect("inboxes.db")
db.execute("""
CREATE TABLE IF NOT EXISTS inboxes (
    user_id TEXT,
    email TEXT,
    uuid TEXT,
    PRIMARY KEY (user_id, email)
)
""")
db.commit()

intents = discord.Intents.default()
client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)


@tree.command(name="create", description="Create a new temporary email")
async def create(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    try:
        response = requests.post(
            f"{API}/api/email-box", timeout=20
        )
        response.raise_for_status()
        data = response.json()

        email = data["email"]
        inbox_uuid = data["uuid"]

        db.execute(
            "INSERT INTO inboxes VALUES (?, ?, ?)",
            (str(interaction.user.id), email, inbox_uuid)
        )
        db.commit()

        await interaction.followup.send(
            f"Email created: `{email}`",
            ephemeral=True
        )

        await interaction.channel.send(
            f"📧 **New Email Created**\n"
            f"👤 User: {interaction.user.mention}\n"
            f"✉️ Email: `{email}`"
        )

    except Exception as error:
        await interaction.followup.send(
            f"Error creating email: {error}",
            ephemeral=True
        )


@tree.command(name="otp", description="Check your email OTP privately")
@app_commands.describe(email="Your temporary email address")
async def otp(interaction: discord.Interaction, email: str):
    await interaction.response.defer(ephemeral=True)

    row = db.execute(
        "SELECT uuid FROM inboxes WHERE user_id=? AND email=?",
        (str(interaction.user.id), email)
    ).fetchone()

    if not row:
        await interaction.followup.send(
            "This email does not belong to your account.",
            ephemeral=True
        )
        return

    inbox_uuid = row[0]

    try:
        response = requests.get(
            f"{API}/api/email-box/{inbox_uuid}/emails",
            timeout=20
        )
        response.raise_for_status()
        messages = response.json()

        if not messages:
            await interaction.followup.send(
                "No emails received yet.",
                ephemeral=True
            )
            return

        results = []

        for mail in messages[:5]:
            detail = requests.get(
                f"{API}/api/email-box/{inbox_uuid}/email/{mail['uuid']}",
                timeout=20
            )
            detail.raise_for_status()
            content = detail.json()

            html = content.get("html") or ""
            text = re.sub(r"<[^>]+>", " ", html)
            text = text.replace("&nbsp;", " ")

            codes = list(dict.fromkeys(
                re.findall(r"(?<!\d)\d{4,8}(?!\d)", text)
            ))

            if codes:
                results.append(
                    f"Subject: {content.get('subject', 'Email')}\n"
                    f"OTP: {', '.join(codes)}"
                )

        if results:
            await interaction.followup.send(
                "**🔐 Your Private OTPs**\n\n" +
                "\n\n".join(results),
                ephemeral=True
            )
        else:
            await interaction.followup.send(
                "No OTP found in your latest emails.",
                ephemeral=True
            )

    except Exception as error:
        await interaction.followup.send(
            f"Error checking inbox: {error}",
            ephemeral=True
        )


@client.event
async def setup_hook():
    await tree.sync()


@client.event
async def on_ready():
    print(f"Bot online: {client.user}")


if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN environment variable is missing")

client.run(TOKEN)
