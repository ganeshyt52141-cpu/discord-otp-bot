
import os
import re
import html
import logging
import aiohttp
import discord

from urllib.parse import urlparse
from discord.ext import commands, tasks
from discord import app_commands

# ==========================================
# CONFIGURATION
# ==========================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

TOKEN = os.getenv("DISCORD_TOKEN")
API = "https://tempfastmail.com"

intents = discord.Intents.default()

bot = commands.Bot(
    command_prefix="!",
    intents=intents
)

active_inboxes = {}


# ==========================================
# API REQUEST
# ==========================================

async def api_request(method, url):

    timeout = aiohttp.ClientTimeout(total=20)

    async with aiohttp.ClientSession(
        timeout=timeout
    ) as session:

        async with session.request(
            method, url
        ) as response:

            response.raise_for_status()

            return await response.json()


# ==========================================
# SAFE DISCORD INTERACTION
# ==========================================

async def safe_defer(interaction):

    try:

        if not interaction.response.is_done():

            await interaction.response.defer(
                ephemeral=True,
                thinking=True
            )

        return True

    except discord.NotFound:

        logging.warning(
            "Interaction expired. Retry /create."
        )

        return False

    except discord.HTTPException as error:

        logging.error(
            "Interaction response failed: %s",
            error
        )

        return False


# ==========================================
# OTP DETECTION
# ==========================================

def extract_otp(message):

    subject = message.get("subject") or ""
    body = message.get("html") or ""
    text = message.get("text") or ""

    body = html.unescape(body)
    body = re.sub(r"<[^>]*>", " ", body)

    content = subject + " " + body + " " + text

    matches = re.findall(
        r"(?<!\d)\d{6}(?!\d)",
        content
    )

    return matches[0] if matches else None


# ==========================================
# VERIFICATION LINK DETECTION
# ==========================================

def extract_verification_link(message):

    body = message.get("html") or ""
    text = message.get("text") or ""

    content = html.unescape(
        body + " " + text
    )

    keywords = (
        "verify",
        "verification",
        "confirm",
        "activate",
        "activation",
        "validate"
    )

    anchors = re.findall(
        r'<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>'
        r'(.*?)</a>',
        content,
        flags=re.IGNORECASE | re.DOTALL
    )

    for url, label in anchors:

        label = re.sub(
            r"<[^>]*>",
            " ",
            label
        )

        parsed = urlparse(url)

        if parsed.scheme != "https":
            continue

        if not parsed.hostname:
            continue

        if any(
            word in (url + " " + label).lower()
            for word in keywords
        ):
            return url

    links = re.findall(
        r'https://[^\s<>"\']+',
        content
    )

    for link in links:

        if any(
            word in link.lower()
            for word in keywords
        ):
            return link

    return None


# ==========================================
# DISCORD BUTTONS
# ==========================================

class EmailView(discord.ui.View):

    def __init__(
        self,
        owner_id,
        otp=None,
        verification_link=None
    ):

        super().__init__(timeout=3600)

        self.owner_id = owner_id
        self.otp = otp

        if otp:

            copy_button = discord.ui.Button(
                label="Copy OTP",
                emoji="📋",
                style=discord.ButtonStyle.secondary
            )

            copy_button.callback = self.copy_otp

            self.add_item(copy_button)

        if verification_link:

            verify_button = discord.ui.Button(
                label="Verify Email",
                emoji="✅",
                style=discord.ButtonStyle.link,
                url=verification_link
            )

            self.add_item(verify_button)

    async def copy_otp(
        self,
        interaction: discord.Interaction
    ):

        try:

            if interaction.user.id != self.owner_id:

                await interaction.response.send_message(
                    "❌ This OTP does not belong to you.",
                    ephemeral=True
                )

                return

            await interaction.response.send_message(
                f"📋 Your OTP:\n```{self.otp}```",
                ephemeral=True
            )

        except discord.NotFound:

            logging.warning(
                "OTP button interaction expired."
            )

        except discord.HTTPException:

            logging.exception(
                "OTP button response failed."
            )


# ==========================================
# CREATE EMAIL COMMAND
# ==========================================

@bot.tree.command(
    name="create",
    description="Create a temporary email inbox"
)
async def create_email(
    interaction: discord.Interaction
):

    # Respond to Discord immediately
    if not await safe_defer(interaction):
        return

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
            "seen": set(),
            "user_id": interaction.user.id,
            "username": interaction.user.display_name,
            "avatar_url": str(
                interaction.user.display_avatar.url
            )
        }

        # Private response
        await interaction.followup.send(
            f"Your temporary email:\n`{email_address}`",
            ephemeral=True
        )

        # Email created embed
        embed = discord.Embed(
            title="📩 New Email Created",
            color=discord.Color.blue()
        )

        embed.set_author(
            name=interaction.user.display_name,
            icon_url=interaction.user.display_avatar.url
        )

        embed.set_thumbnail(
            url=interaction.user.display_avatar.url
        )

        embed.add_field(
            name="👤 User",
            value=interaction.user.mention,
            inline=False
        )

        embed.add_field(
            name="📧 Email",
            value=f"`{email_address}`",
            inline=False
        )

        await interaction.channel.send(
            embed=embed,
            allowed_mentions=(
                discord.AllowedMentions.none()
            )
        )

        logging.info(
            "Inbox created successfully: %s",
            email_address
        )

    except Exception as error:

        logging.exception(
            "Email creation failed"
        )

        try:

            await interaction.followup.send(
                f"❌ Email creation failed: {error}",
                ephemeral=True
            )

        except discord.HTTPException:

            logging.warning(
                "Could not deliver error response."
            )


# ==========================================
# AUTOMATIC INBOX MONITORING
# ==========================================

@tasks.loop(seconds=10)
async def check_inboxes():

    for inbox_uuid, inbox in list(
        active_inboxes.items()
    ):

        try:

            messages = await api_request(
                "GET",
                f"{API}/api/email-box/"
                f"{inbox_uuid}/emails"
            )

            if not isinstance(messages, list):

                logging.warning(
                    "Unexpected inbox API response."
                )

                continue

            for mail in messages:

                mail_uuid = mail.get("uuid")

                if not mail_uuid:
                    continue

                if mail_uuid in inbox["seen"]:
                    continue

                try:

                    message = await api_request(
                        "GET",
                        f"{API}/api/email-box/"
                        f"{inbox_uuid}/email/{mail_uuid}"
                    )

                    otp = extract_otp(message)

                    verification_link = (
                        extract_verification_link(
                            message
                        )
                    )

                    channel = bot.get_channel(
                        inbox["channel_id"]
                    )

                    if channel is None:

                        channel = await bot.fetch_channel(
                            inbox["channel_id"]
                        )

                    # OTP RECEIVED
                    if otp:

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

                    # VERIFICATION LINK RECEIVED
                    elif verification_link:

                        embed = discord.Embed(
                            title=(
                                "🔗 Verification Email "
                                "Received!"
                            ),
                            color=discord.Color.blue()
                        )

                        embed.add_field(
                            name="📧 Email",
                            value=f"`{inbox['email']}`",
                            inline=False
                        )

                        embed.add_field(
                            name="🌐 Website",
                            value=urlparse(
                                verification_link
                            ).hostname or "Unknown",
                            inline=False
                        )

                        embed.add_field(
                            name="📋 Status",
                            value="Verification required",
                            inline=False
                        )

                    # NORMAL EMAIL RECEIVED
                    else:

                        embed = discord.Embed(
                            title="📨 New Email Received!",
                            color=discord.Color.orange()
                        )

                        embed.add_field(
                            name="📧 Email",
                            value=f"`{inbox['email']}`",
                            inline=False
                        )

                        embed.add_field(
                            name="📋 Status",
                            value=(
                                "No OTP or verification "
                                "link detected"
                            ),
                            inline=False
                        )

                    # USER PROFILE PHOTO
                    embed.set_author(
                        name=inbox["username"],
                        icon_url=inbox["avatar_url"]
                    )

                    embed.set_thumbnail(
                        url=inbox["avatar_url"]
                    )

                    embed.add_field(
                        name="From",
                        value=str(
                            message.get("from")
                            or "Unknown"
                        )[:1024],
                        inline=False
                    )

                    embed.add_field(
                        name="Subject",
                        value=str(
                            message.get("subject")
                            or "No subject"
                        )[:1024],
                        inline=False
                    )

                    # SEND WITH BUTTONS
                    if otp or verification_link:

                        view = EmailView(
                            owner_id=inbox["user_id"],
                            otp=otp,
                            verification_link=(
                                verification_link
                            )
                        )

                        await channel.send(
                            embed=embed,
                            view=view,
                            allowed_mentions=(
                                discord.AllowedMentions.none()
                            )
                        )

                    else:

                        await channel.send(
                            embed=embed,
                            allowed_mentions=(
                                discord.AllowedMentions.none()
                            )
                        )

                    # Mark seen after successful delivery
                    inbox["seen"].add(mail_uuid)

                    logging.info(
                        "Email notification posted for %s",
                        inbox["email"]
                    )

                except Exception:

                    logging.exception(
                        "Individual email processing failed"
                    )

        except Exception:

            logging.exception(
                "Inbox check failed for %s",
                inbox.get("email")
            )


# ==========================================
# WAIT UNTIL BOT IS READY
# ==========================================

@check_inboxes.before_loop
async def before_check():

    await bot.wait_until_ready()


# ==========================================
# BOT READY EVENT
# ==========================================

@bot.event
async def on_ready():

    logging.info(
        "Logged in as %s",
        bot.user
    )

    if not check_inboxes.is_running():

        check_inboxes.start()

        logging.info(
            "Inbox monitoring started"
        )

    if not getattr(
        bot,
        "commands_synced",
        False
    ):

        try:

            await bot.tree.sync()

            bot.commands_synced = True

            logging.info(
                "Slash commands synced"
            )

        except Exception:

            logging.exception(
                "Slash command sync failed"
            )

    await bot.change_presence(
        activity=discord.Activity(
            type=discord.ActivityType.watching,
            name="Temporary Emails | /create"
        )
    )

    logging.info(
        "Bot is ready!"
    )


# ==========================================
# START BOT
# ==========================================

if not TOKEN:

    raise RuntimeError(
        "DISCORD_TOKEN is missing in Railway Variables"
    )

bot.run(TOKEN)
