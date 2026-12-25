
import os
import re
import html
import asyncio
import logging
import aiohttp
import discord

from urllib.parse import urlparse
from discord.ext import commands, tasks

# ==========================================
# CONFIGURATION
# ==========================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

TOKEN = os.getenv("DISCORD_TOKEN")
API = "https://tempfastmail.com"

CHECK_INTERVAL = 10
MAX_CREATE_ATTEMPTS = 3
RETRY_DELAY = 5

intents = discord.Intents.default()

bot = commands.Bot(
    command_prefix="!",
    intents=intents
)

active_inboxes = {}
creating_users = set()

NO_MENTIONS = discord.AllowedMentions.none()


# ==========================================
# PRIVACY
# ==========================================

def mask_email(email_address):

    email_address = str(email_address).strip()

    if len(email_address) <= 6:
        return "*" * len(email_address)

    return (
        email_address[:3]
        + "*" * (len(email_address) - 6)
        + email_address[-3:]
    )


def mask_otp(otp):

    otp = str(otp)

    if len(otp) <= 2:
        return "*" * len(otp)

    return (
        otp[0]
        + "*" * (len(otp) - 2)
        + otp[-1]
    )


def is_com_email(email_address):

    return bool(
        re.fullmatch(
            r"[^@\s]+@[^@\s]+\.com",
            str(email_address).strip(),
            re.IGNORECASE
        )
    )


# ==========================================
# API REQUEST
# ==========================================

async def api_request(method, url):

    timeout = aiohttp.ClientTimeout(total=20)

    async with aiohttp.ClientSession(
        timeout=timeout
    ) as session:

        async with session.request(
            method,
            url
        ) as response:

            response.raise_for_status()

            return await response.json()


# ==========================================
# SAFE INTERACTION
# ==========================================

async def safe_defer(interaction):

    try:

        if not interaction.response.is_done():

            await interaction.response.defer(
                ephemeral=True,
                thinking=True
            )

        return True

    except discord.HTTPException as error:

        logging.warning(
            "Interaction failed: %s",
            error.code
        )

        return False


# ==========================================
# CREATE .COM EMAIL
# ==========================================

async def find_com_email():

    for attempt in range(
        1,
        MAX_CREATE_ATTEMPTS + 1
    ):

        logging.info(
            "Email creation attempt %s/%s",
            attempt,
            MAX_CREATE_ATTEMPTS
        )

        data = await api_request(
            "POST",
            f"{API}/api/email-box"
        )

        if isinstance(data, dict):

            if isinstance(data.get("data"), dict):
                data = data["data"]

            email_address = str(
                data.get("email") or ""
            ).strip()

            inbox_uuid = data.get("uuid")

            if (
                email_address
                and inbox_uuid
                and is_com_email(email_address)
            ):

                return email_address, str(inbox_uuid)

        if attempt < MAX_CREATE_ATTEMPTS:

            await asyncio.sleep(RETRY_DELAY)

    return None, None


# ==========================================
# OTP DETECTION
# ==========================================

def extract_otp(message):

    fields = (
        "subject",
        "html",
        "text",
        "body",
        "textPlain",
        "textHtml",
        "content"
    )

    content = " ".join(
        str(message.get(field) or "")
        for field in fields
    )

    content = html.unescape(content)

    content = re.sub(
        r"<[^>]*>",
        " ",
        content
    )

    content = re.sub(
        r"[\u200b\u200c\u200d\ufeff]",
        "",
        content
    )

    content = re.sub(
        r"\s+",
        " ",
        content
    )

    keywords = (
        r"OTP|verification code|security code|"
        r"confirmation code|login code|passcode|"
        r"authentication code|one.time password"
    )

    patterns = [
        (
            rf"(?:{keywords})"
            r"\s*(?:is)?\s*[:\-]?\s*"
            r"(\d{4,8})(?!\d)"
        ),
        (
            r"(?<!\d)(\d{4,8})(?!\d)"
            r"\s*(?:is your|is the)"
            rf"\s*(?:{keywords})"
        )
    ]

    for pattern in patterns:

        match = re.search(
            pattern,
            content,
            re.IGNORECASE
        )

        if match:
            return match.group(1)

    match = re.search(
        r"(?<!\d)\d{6}(?!\d)",
        content
    )

    return match.group(0) if match else None


# ==========================================
# VERIFICATION LINKS
# ==========================================

def valid_https_url(url):

    try:

        parsed = urlparse(url)

        return (
            parsed.scheme == "https"
            and bool(parsed.hostname)
            and not parsed.username
            and not parsed.password
            and len(url) <= 512
        )

    except ValueError:
        return False


def extract_verification_link(message):

    content = html.unescape(
        " ".join(
            str(message.get(field) or "")
            for field in (
                "html",
                "text",
                "body",
                "textHtml",
                "textPlain"
            )
        )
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

        if valid_https_url(url):

            if any(
                word in (url + " " + label).lower()
                for word in keywords
            ):

                return url

    links = re.findall(
        r'https://[^\s<>"\']+',
        content
    )

    for url in links:

        if valid_https_url(url):

            if any(
                word in url.lower()
                for word in keywords
            ):

                return url

    return None


# ==========================================
# PRIVATE VERIFICATION VIEW
# ==========================================

class PrivateVerificationView(discord.ui.View):

    def __init__(self, verification_link):

        super().__init__(timeout=900)

        self.add_item(
            discord.ui.Button(
                label="Open Verification Link",
                emoji="🔗",
                style=discord.ButtonStyle.link,
                url=verification_link
            )
        )


# ==========================================
# OWNER-ONLY BUTTONS
# ==========================================

class EmailView(discord.ui.View):

    def __init__(
        self,
        owner_id,
        email_address,
        otp=None,
        verification_link=None
    ):

        super().__init__(timeout=3600)

        self.owner_id = owner_id
        self.email_address = email_address
        self.otp = otp
        self.verification_link = verification_link

        email_button = discord.ui.Button(
            label="Copy Email",
            emoji="📧",
            style=discord.ButtonStyle.secondary
        )

        email_button.callback = self.copy_email

        self.add_item(email_button)

        if otp:

            otp_button = discord.ui.Button(
                label="Copy OTP",
                emoji="📋",
                style=discord.ButtonStyle.success
            )

            otp_button.callback = self.copy_otp

            self.add_item(otp_button)

        if verification_link:

            verify_button = discord.ui.Button(
                label="Verify Email",
                emoji="🔗",
                style=discord.ButtonStyle.primary
            )

            verify_button.callback = self.verify_email

            self.add_item(verify_button)


    async def interaction_check(self, interaction):

        if interaction.user.id != self.owner_id:

            await interaction.response.send_message(
                "🔒 Access denied!\n"
                "This email belongs to another user.",
                ephemeral=True
            )

            return False

        return True


    async def copy_email(self, interaction):

        await interaction.response.send_message(
            f"📧 Your private email:\n"
            f"```{self.email_address}```",
            ephemeral=True,
            allowed_mentions=NO_MENTIONS
        )


    async def copy_otp(self, interaction):

        if not self.otp:

            await interaction.response.send_message(
                "OTP unavailable.",
                ephemeral=True
            )

            return

        await interaction.response.send_message(
            f"🔐 Your private OTP:\n"
            f"```{self.otp}```",
            ephemeral=True,
            allowed_mentions=NO_MENTIONS
        )


    async def verify_email(self, interaction):

        if not self.verification_link:

            await interaction.response.send_message(
                "Verification link unavailable.",
                ephemeral=True
            )

            return

        hostname = urlparse(
            self.verification_link
        ).hostname

        await interaction.response.send_message(
            f"🔗 Private verification link\n"
            f"Website: `{hostname}`\n"
            f"Open only if you trust this website.",
            view=PrivateVerificationView(
                self.verification_link
            ),
            ephemeral=True,
            allowed_mentions=NO_MENTIONS
        )


    async def on_error(
        self,
        interaction,
        error,
        item
    ):

        logging.warning(
            "Button failed: %s",
            type(error).__name__
        )

        if not interaction.response.is_done():

            try:

                await interaction.response.send_message(
                    "Button unavailable. Please retry.",
                    ephemeral=True
                )

            except discord.HTTPException:
                pass


# ==========================================
# PUBLIC EMBED
# ==========================================

def create_embed(title, color, inbox):

    embed = discord.Embed(
        title=title,
        color=color,
        timestamp=discord.utils.utcnow()
    )

    embed.set_author(
        name=inbox["username"],
        icon_url=inbox["avatar_url"]
    )

    embed.set_thumbnail(
        url=inbox["avatar_url"]
    )

    embed.add_field(
        name="👤 User",
        value=f"<@{inbox['user_id']}>",
        inline=False
    )

    embed.add_field(
        name="📧 Email",
        value=f"`{mask_email(inbox['email'])}`",
        inline=False
    )

    embed.set_footer(
        text="Team Emails • Private Access"
    )

    return embed


# ==========================================
# CREATE COMMAND
# ==========================================

@bot.tree.command(
    name="create",
    description="Create a private .com email"
)
async def create_email(
    interaction: discord.Interaction
):

    if not await safe_defer(interaction):
        return

    user_id = interaction.user.id

    if user_id in creating_users:

        await interaction.edit_original_response(
            content="⏳ Your email request is already processing."
        )

        return

    creating_users.add(user_id)

    try:

        # Single private progress message

        progress_embed = discord.Embed(
            title="⏳ Creating Your Email",
            description=(
                "Searching for an available .com email.\n"
                "Please wait..."
            ),
            color=discord.Color.blue()
        )

        await interaction.edit_original_response(
            embed=progress_embed
        )

        # Search for .com without rejection messages

        email_address, inbox_uuid = (
            await find_com_email()
        )

        if not email_address or not inbox_uuid:

            unavailable_embed = discord.Embed(
                title="Email Currently Unavailable",
                description=(
                    "No .com email is available right now.\n"
                    "Please try again later."
                ),
                color=discord.Color.orange()
            )

            await interaction.edit_original_response(
                embed=unavailable_embed
            )

            return

        inbox = {
            "email": email_address,
            "channel_id": interaction.channel_id,
            "seen": set(),
            "user_id": user_id,
            "username": interaction.user.display_name,
            "avatar_url": str(
                interaction.user.display_avatar.url
            )
        }

        active_inboxes[inbox_uuid] = inbox

        # Full email: owner only

        private_embed = discord.Embed(
            title="✅ Your Temporary Email",
            description=f"```{email_address}```",
            color=discord.Color.green()
        )

        private_embed.set_thumbnail(
            url=inbox["avatar_url"]
        )

        private_embed.set_footer(
            text="Only you can see the full email"
        )

        await interaction.edit_original_response(
            embed=private_embed,
            view=EmailView(
                owner_id=user_id,
                email_address=email_address
            )
        )

        # Masked email: public channel

        public_embed = create_embed(
            "📩 New Email Created",
            discord.Color.blue(),
            inbox
        )

        public_embed.add_field(
            name="📋 Status",
            value="🟢 Waiting for emails",
            inline=False
        )

        if interaction.channel is not None:

            await interaction.channel.send(
                embed=public_embed,
                view=EmailView(
                    owner_id=user_id,
                    email_address=email_address
                ),
                allowed_mentions=NO_MENTIONS
            )

        logging.info(
            "Inbox created: %s",
            mask_email(email_address)
        )

    except aiohttp.ClientResponseError as error:

        logging.warning(
            "Email API HTTP status: %s",
            error.status
        )

        message = (
            "Email service temporarily unavailable."
        )

        if error.status == 429:

            message = (
                "Email service is busy. "
                "Please try again later."
            )

        try:

            await interaction.edit_original_response(
                embed=discord.Embed(
                    title="⚠️ Email Service",
                    description=message,
                    color=discord.Color.orange()
                )
            )

        except discord.HTTPException:
            pass

    except Exception as error:

        logging.warning(
            "Creation failed: %s",
            type(error).__name__
        )

        try:

            await interaction.edit_original_response(
                embed=discord.Embed(
                    title="⚠️ Service Unavailable",
                    description="Please try again later.",
                    color=discord.Color.orange()
                )
            )

        except discord.HTTPException:
            pass

    finally:

        creating_users.discard(user_id)


# ==========================================
# NORMALIZE API RESPONSES
# ==========================================

def normalize_messages(messages):

    for _ in range(4):

        if isinstance(messages, list):
            return messages

        if not isinstance(messages, dict):
            break

        found = False

        for key in ("emails", "messages", "data"):

            value = messages.get(key)

            if isinstance(value, (list, dict)):

                messages = value
                found = True
                break

        if not found:
            break

    return None


def normalize_message(message):

    for _ in range(4):

        if not isinstance(message, dict):
            return None

        if isinstance(message.get("data"), dict):

            message = message["data"]

        elif isinstance(message.get("email"), dict):

            message = message["email"]

        else:

            return message

    return message if isinstance(message, dict) else None


# ==========================================
# AUTOMATIC EMAIL MONITOR
# ==========================================

@tasks.loop(seconds=CHECK_INTERVAL)
async def check_inboxes():

    if not active_inboxes:
        return

    logging.info(
        "Checking %s inboxes",
        len(active_inboxes)
    )

    for inbox_uuid, inbox in list(
        active_inboxes.items()
    ):

        try:

            if not is_com_email(inbox["email"]):
                continue

            response = await api_request(
                "GET",
                f"{API}/api/email-box/"
                f"{inbox_uuid}/emails"
            )

            messages = normalize_messages(response)

            if messages is None:

                logging.warning(
                    "Unexpected inbox response"
                )

                continue

            logging.info(
                "Received emails count: %s",
                len(messages)
            )

            for mail in messages:

                if not isinstance(mail, dict):
                    continue

                mail_uuid = mail.get("uuid")

                if not mail_uuid:
                    continue

                mail_uuid = str(mail_uuid)

                if mail_uuid in inbox["seen"]:
                    continue

                try:

                    response = await api_request(
                        "GET",
                        f"{API}/api/email-box/"
                        f"{inbox_uuid}/email/{mail_uuid}"
                    )

                    message = normalize_message(
                        response
                    )

                    if message is None:
                        continue

                    otp = extract_otp(message)

                    verification_link = (
                        extract_verification_link(message)
                    )

                    logging.info(
                        "OTP detected: %s",
                        bool(otp)
                    )

                    logging.info(
                        "Verification detected: %s",
                        bool(verification_link)
                    )

                    channel = bot.get_channel(
                        inbox["channel_id"]
                    )

                    if channel is None:

                        channel = await bot.fetch_channel(
                            inbox["channel_id"]
                        )

                    # OTP NOTIFICATION

                    if otp:

                        embed = create_embed(
                            "🔐 New OTP Received!",
                            discord.Color.green(),
                            inbox
                        )

                        embed.add_field(
                            name="🔢 OTP Code",
                            value=f"```{mask_otp(otp)}```",
                            inline=False
                        )

                        embed.add_field(
                            name="📋 Status",
                            value=(
                                "🟢 OTP received successfully\n"
                                "🔒 Full OTP is private"
                            ),
                            inline=False
                        )

                    # VERIFICATION NOTIFICATION

                    elif verification_link:

                        embed = create_embed(
                            "🔗 Verification Email Received!",
                            discord.Color.blue(),
                            inbox
                        )

                        embed.add_field(
                            name="📋 Status",
                            value=(
                                "🟢 Verification link received\n"
                                "🔒 Link visible to owner only"
                            ),
                            inline=False
                        )

                    # NORMAL EMAIL NOTIFICATION

                    else:

                        embed = create_embed(
                            "📨 New Email Received!",
                            discord.Color.orange(),
                            inbox
                        )

                        embed.add_field(
                            name="📋 Status",
                            value=(
                                "🟢 Email received\n"
                                "No OTP or verification link detected"
                            ),
                            inline=False
                        )

                    await channel.send(
                        embed=embed,
                        view=EmailView(
                            owner_id=inbox["user_id"],
                            email_address=inbox["email"],
                            otp=otp,
                            verification_link=verification_link
                        ),
                        allowed_mentions=NO_MENTIONS
                    )

                    inbox["seen"].add(mail_uuid)

                    logging.info(
                        "Notification delivered: %s",
                        mask_email(inbox["email"])
                    )

                except Exception as error:

                    logging.warning(
                        "Email processing failed: %s",
                        type(error).__name__
                    )

        except aiohttp.ClientResponseError as error:

            logging.warning(
                "Inbox API HTTP status: %s",
                error.status
            )

            if error.status == 429:
                return

        except Exception as error:

            logging.warning(
                "Inbox check failed: %s",
                type(error).__name__
            )


# ==========================================
# WAIT FOR BOT
# ==========================================

@check_inboxes.before_loop
async def before_check():

    await bot.wait_until_ready()


# ==========================================
# BOT READY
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

        except discord.HTTPException:

            logging.warning(
                "Slash command sync failed"
            )

    await bot.change_presence(
        status=discord.Status.online,
        activity=discord.Activity(
            type=discord.ActivityType.watching,
            name="Private .com Emails | /create"
        )
    )

    logging.info("Bot is ready!")


# ==========================================
# START BOT
# ==========================================

if not TOKEN:

    raise RuntimeError(
        "DISCORD_TOKEN missing in Railway Variables"
    )

bot.run(TOKEN)
