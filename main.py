import os
import re
import html
import logging
import aiohttp
import discord

from discord.ext import commands, tasks

# ==========================================
# TEMPMAIL BOT - NEON CYBER EDITION
# ==========================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

TOKEN = os.getenv("DISCORD_TOKEN")
API = "https://tempfastmail.com"

POLL_SECONDS = 10
MAX_PREVIEW = 300

intents = discord.Intents.default()


# ==========================================
# BOT CLASS
# ==========================================

class TempMailBot(commands.Bot):

    async def setup_hook(self):
        timeout = aiohttp.ClientTimeout(total=20)

        self.http_session = aiohttp.ClientSession(
            timeout=timeout
        )

        await self.tree.sync()

        check_inboxes.start()

    async def close(self):
        if hasattr(self, "http_session"):
            if not self.http_session.closed:
                await self.http_session.close()

        await super().close()


bot = TempMailBot(
    command_prefix="!",
    intents=intents
)

# Temporary in-memory inbox storage
active_inboxes = {}


# ==========================================
# API REQUEST
# ==========================================

async def api_request(method, url):

    async with bot.http_session.request(
        method,
        url
    ) as response:

        response.raise_for_status()

        return await response.json()


# ==========================================
# EMAIL TEXT PROCESSING
# ==========================================

def get_email_content(message):

    parts = []

    for key in (
        "subject",
        "text",
        "body",
        "html",
        "content"
    ):

        value = message.get(key) or ""

        if isinstance(value, str):
            parts.append(value)

    content = " ".join(parts)

    content = html.unescape(content)

    content = re.sub(
        r"<(script|style)[^>]*>.*?</\1>",
        " ",
        content,
        flags=re.IGNORECASE | re.DOTALL
    )

    content = re.sub(
        r"<[^>]*>",
        " ",
        content
    )

    content = re.sub(
        r"\s+",
        " ",
        content
    )

    return content.strip()


def extract_otp(message):

    content = get_email_content(message)

    # Prefer OTP codes near verification wording
    patterns = [
        r"(?:otp|verification code|security code|"
        r"one.time password|login code)"
        r"\D{0,30}(\d{4,8})",

        r"(\d{4,8})\D{0,20}"
        r"(?:otp|verification code|security code)"
    ]

    for pattern in patterns:

        match = re.search(
            pattern,
            content,
            re.IGNORECASE
        )

        if match:
            return match.group(1)

    # Fallback: standalone 4-8 digit number
    match = re.search(
        r"(?<!\d)\d{4,8}(?!\d)",
        content
    )

    return match.group(0) if match else None


def extract_verify_link(message):

    raw_content = " ".join(
        str(message.get(key) or "")
        for key in (
            "html",
            "text",
            "body",
            "content"
        )
    )

    raw_content = html.unescape(raw_content)

    links = re.findall(
        r'''href=["'](https?://[^"']+)["']''',
        raw_content,
        re.IGNORECASE
    )

    # Only consider clearly labelled verification links
    for link in links:

        if re.search(
            r"verify|confirm|activate|validation",
            link,
            re.IGNORECASE
        ):
            return link

    plain = re.sub(
        r"<[^>]*>",
        " ",
        raw_content
    )

    urls = re.findall(
        r"https?://[^\s<>\"']+",
        plain
    )

    for url in urls:

        if re.search(
            r"verify|confirm|activate|validation",
            url,
            re.IGNORECASE
        ):
            return url

    return None


# ==========================================
# USER PROFILE
# ==========================================

async def get_owner(user_id):

    user = bot.get_user(user_id)

    if user is None:

        try:
            user = await bot.fetch_user(user_id)

        except discord.HTTPException:
            return None

    return user


def make_embed(title, description, color, user):

    embed = discord.Embed(
        title=title,
        description=description,
        color=color
    )

    if user:

        embed.set_author(
            name=f"{user.display_name}  |  @{user.name}",
            icon_url=user.display_avatar.url
        )

        embed.set_thumbnail(
            url=user.display_avatar.url
        )

    embed.set_footer(
        text="TEMPMAIL • NEON CYBER SYSTEM"
    )

    return embed


# ==========================================
# COPY BUTTON
# ==========================================

class CopyView(discord.ui.View):

    def __init__(self, label, value):

        super().__init__(timeout=3600)

        self.value = value

        button = discord.ui.Button(
            label=label,
            emoji="📋",
            style=discord.ButtonStyle.primary
        )

        button.callback = self.copy_value

        self.add_item(button)

    async def copy_value(self, interaction):

        await interaction.response.send_message(
            f"📋 **Copy your value:**\n"
            f"```{self.value}```",
            ephemeral=True
        )


# ==========================================
# VERIFICATION BUTTON
# ==========================================

class VerifyView(discord.ui.View):

    def __init__(self, link):

        super().__init__(timeout=3600)

        self.add_item(
            discord.ui.Button(
                label="Verify Email",
                emoji="🛡️",
                style=discord.ButtonStyle.link,
                url=link
            )
        )


# ==========================================
# EXPIRED EMAIL NOTIFICATION
# ==========================================

async def post_expired(channel, inbox, user):

    embed = make_embed(
        "⏳ EMAIL EXPIRED",
        (
            "This temporary email has already been used.\n\n"
            "Create a fresh email to continue."
        ),
        discord.Color.red(),
        user
    )

    embed.add_field(
        name="📧 EXPIRED EMAIL",
        value=f"`{inbox['email']}`",
        inline=False
    )

    embed.add_field(
        name="⚡ NEXT STEP",
        value="Run **/create** to generate a new email.",
        inline=False
    )

    await channel.send(
        embed=embed,
        allowed_mentions=discord.AllowedMentions.none()
    )


# ==========================================
# CREATE EMAIL COMMAND
# ==========================================

@bot.tree.command(
    name="create",
    description="Create a new one-time temporary email"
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
            "user_id": interaction.user.id,
            "seen": set(),
            "used": False
        }

        # Private response
        await interaction.followup.send(
            f"📧 Your new temporary email:\n"
            f"```{email_address}```",
            ephemeral=True
        )

        # Public neon announcement
        embed = make_embed(
            "📩 NEW TEMP EMAIL CREATED",
            (
                "A fresh temporary inbox is ready!\n"
                "Use it for your email verification."
            ),
            discord.Color.blue(),
            interaction.user
        )

        embed.add_field(
            name="📧 EMAIL ADDRESS",
            value=f"```{email_address}```",
            inline=False
        )

        embed.add_field(
            name="♻️ USAGE",
            value="`ONE-TIME USE`",
            inline=True
        )

        embed.add_field(
            name="⚡ STATUS",
            value="`ACTIVE`",
            inline=True
        )

        await interaction.channel.send(
            embed=embed,
            view=CopyView(
                "Copy Email",
                email_address
            ),
            allowed_mentions=discord.AllowedMentions.none()
        )

    except Exception:

        logging.exception("Email creation failed")

        await interaction.followup.send(
            "❌ Email creation failed. Please try again.",
            ephemeral=True
        )


# ==========================================
# CHECK EMAIL INBOXES
# ==========================================

@tasks.loop(seconds=POLL_SECONDS)
async def check_inboxes():

    for inbox_uuid, inbox in list(active_inboxes.items()):

        try:

            messages = await api_request(
                "GET",
                f"{API}/api/email-box/{inbox_uuid}/emails"
            )

            # Support common API response wrappers
            if isinstance(messages, dict):
                messages = (
                    messages.get("emails")
                    or messages.get("data")
                    or []
                )

            if not isinstance(messages, list):
                continue

            channel = bot.get_channel(
                inbox["channel_id"]
            )

            if channel is None:

                channel = await bot.fetch_channel(
                    inbox["channel_id"]
                )

            user = await get_owner(
                inbox["user_id"]
            )

            for mail in messages:

                mail_uuid = mail.get("uuid")

                if not mail_uuid:
                    continue

                if mail_uuid in inbox["seen"]:
                    continue

                # Fetch full email
                message = await api_request(
                    "GET",
                    (
                        f"{API}/api/email-box/"
                        f"{inbox_uuid}/email/{mail_uuid}"
                    )
                )

                if isinstance(message, dict):
                    message = (
                        message.get("email")
                        or message.get("data")
                        or message
                    )

                if not isinstance(message, dict):
                    continue

                # First received email consumes the inbox.
                if inbox["used"]:

                    await post_expired(
                        channel,
                        inbox,
                        user
                    )

                    inbox["seen"].add(mail_uuid)

                    continue

                inbox["used"] = True

                # OTP has priority
                otp = extract_otp(message)

                if otp:

                    embed = make_embed(
                        "🔐 OTP RECEIVED",
                        (
                            "Your verification code has arrived!\n"
                            "Use the code on the website."
                        ),
                        discord.Color.green(),
                        user
                    )

                    embed.add_field(
                        name="🔢 YOUR OTP CODE",
                        value=f"```{otp}```",
                        inline=False
                    )

                    view = CopyView(
                        "Copy OTP",
                        otp
                    )

                    notification_type = "OTP"

                else:

                    link = extract_verify_link(message)

                    if link:

                        embed = make_embed(
                            "🛡️ EMAIL VERIFICATION",
                            (
                                "A verification link was detected.\n"
                                "Review the destination before opening it."
                            ),
                            discord.Color.blue(),
                            user
                        )

                        view = VerifyView(link)

                        notification_type = "VERIFY LINK"

                    else:

                        embed = make_embed(
                            "📨 NEW EMAIL RECEIVED",
                            (
                                "A new message has arrived "
                                "in your temporary inbox."
                            ),
                            discord.Color.blurple(),
                            user
                        )

                        sender = str(
                            message.get("from", "Unknown")
                        )[:200]

                        subject = str(
                            message.get("subject", "No subject")
                        )[:200]

                        preview = get_email_content(
                            message
                        )[:MAX_PREVIEW]

                        embed.add_field(
                            name="👤 SENDER",
                            value=sender or "Unknown",
                            inline=False
                        )

                        embed.add_field(
                            name="📝 SUBJECT",
                            value=subject or "No subject",
                            inline=False
                        )

                        embed.add_field(
                            name="💬 MESSAGE PREVIEW",
                            value=(
                                preview
                                or "No text preview available."
                            ),
                            inline=False
                        )

                        view = None

                        notification_type = "NORMAL EMAIL"

                # Email address included in every notification
                embed.add_field(
                    name="📧 RECEIVING EMAIL",
                    value=f"`{inbox['email']}`",
                    inline=False
                )

                await channel.send(
                    embed=embed,
                    view=view,
                    allowed_mentions=discord.AllowedMentions.none()
                )

                inbox["seen"].add(mail_uuid)

                logging.info(
                    "%s notification sent for %s",
                    notification_type,
                    inbox["email"]
                )

        except Exception:

            logging.exception(
                "Inbox check failed for %s",
                inbox.get("email")
            )


# ==========================================
# BOT EVENTS
# ==========================================

@check_inboxes.before_loop
async def before_check():

    await bot.wait_until_ready()


@bot.event
async def on_ready():

    logging.info(
        "Logged in as %s",
        bot.user
    )

    if not check_inboxes.is_running():
        check_inboxes.start()


# ==========================================
# START BOT
# ==========================================

if not TOKEN:

    raise RuntimeError(
        "DISCORD_TOKEN is missing in Railway Variables"
    )


bot.run(TOKEN)
