import os
import re
import html
import logging
import aiohttp
import discord

from discord.ext import commands, tasks
from discord import app_commands

logging.basicConfig(level=logging.INFO)

TOKEN = os.getenv("DISCORD_TOKEN")
API = "https://tempfastmail.com"

intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!", intents=intents)

# Active temporary inboxes
active_inboxes = {}


async def api_request(method, url):
    timeout = aiohttp.ClientTimeout(total=20)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.request(method, url) as response:
            response.raise_for_status()
            return await response.json()


def extract_otp(message):
    subject = message.get("subject") or ""
    body = message.get("html") or ""

    body = html.unescape(body)
    body = re.sub(r"<[^>]*>", " ", body)

    content = subject + " " + body

    # Find exactly 6 digits
    matches = re.findall(r"(?<!\d)\d{6}(?!\d)", content)

    return matches[0] if matches else None


@bot.tree.command(
    name="create",
    description="Create a temporary email inbox"
)
async def create_email(interaction: discord.Interaction):

    await interaction.response.defer(ephemeral=True)

    try:
        data = await api_request(
            "POST",
            f"{API}/api/email-box"
        )

        email_address = data["email"]
        inbox_uuid = data["uuid"]

        active_inboxes[inbox_uuid] = {
            "email": email_address,
            "channel_id": interaction.channel_id,
            "seen": set()
        }

        # Email visible only to the person who used /create
        await interaction.followup.send(
            f"Your temporary email:\n`{email_address}`",
            ephemeral=True
        )

        # Public announcement in the channel
        embed = discord.Embed(
            title="📩 New Email Created",
            color=discord.Color.blue()
        )

        embed.add_field(
            name="User",
            value=interaction.user.mention,
            inline=False
        )

        embed.add_field(
            name="Email",
            value=f"`{email_address}`",
            inline=False
        )

        await interaction.channel.send(
            embed=embed,
            allowed_mentions=discord.AllowedMentions.none()
        )

    except Exception as error:
        logging.exception("Email creation failed")

        await interaction.followup.send(
            f"Email creation failed: {error}",
            ephemeral=True
        )


@tasks.loop(seconds=10)
async def check_inboxes():

    for inbox_uuid, inbox in list(active_inboxes.items()):

        try:
            messages = await api_request(
                "GET",
                f"{API}/api/email-box/{inbox_uuid}/emails"
            )

            if not isinstance(messages, list):
                continue

            for mail in messages:

                mail_uuid = mail.get("uuid")

                if not mail_uuid:
                    continue

                if mail_uuid in inbox["seen"]:
                    continue

                # Prevent duplicate notifications
                inbox["seen"].add(mail_uuid)

                message = await api_request(
                    "GET",
                    f"{API}/api/email-box/{inbox_uuid}/email/{mail_uuid}"
                )

                otp = extract_otp(message)

                if not otp:
                    continue

                channel = bot.get_channel(inbox["channel_id"])

                if channel is None:
                    channel = await bot.fetch_channel(
                        inbox["channel_id"]
                    )

                embed = discord.Embed(
                    title="🔐 New OTP Received!",
                    color=discord.Color.green()
                )

                embed.add_field(
                    name="📧 Email",
                    value=f"`{inbox['email']}`",
                    inline=False
                )

                embed.add_field(
                    name="🔢 OTP Code",
                    value=f"```{otp}```",
                    inline=False
                )

                embed.add_field(
                    name="From",
                    value=message.get("from", "Unknown"),
                    inline=False
                )

                embed.add_field(
                    name="Subject",
                    value=message.get("subject", "No subject"),
                    inline=False
                )

                await channel.send(
                    embed=embed,
                    allowed_mentions=discord.AllowedMentions.none()
                )

                logging.info(
                    "OTP posted for %s",
                    inbox["email"]
                )

        except Exception:
            logging.exception(
                "Inbox check failed for %s",
                inbox.get("email")
            )


@check_inboxes.before_loop
async def before_check():
    await bot.wait_until_ready()


@bot.event
async def on_ready():

    logging.info("Logged in as %s", bot.user)

    if not check_inboxes.is_running():
        check_inboxes.start()

    if not getattr(bot, "commands_synced", False):
        await bot.tree.sync()
        bot.commands_synced = True
        logging.info("Slash commands synced")


if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN is missing in Railway Variables")

bot.run(TOKEN)
