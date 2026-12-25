
import os
import re
import html
import logging
import asyncio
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
BUTTON_TIMEOUT = 3600

intents = discord.Intents.default()

bot = commands.Bot(
    command_prefix="!",
    intents=intents,
    allowed_mentions=discord.AllowedMentions.none()
)

active_inboxes = {}


# ==========================================
# PRIVACY MASKING
# ==========================================

def mask_email(email):

    email = str(email)

    if len(email) <= 6:
        return "*" * len(email)

    return (
        email[:3]
        + "*" * (len(email) - 6)
        + email[-3:]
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
            "Discord interaction expired."
        )

        return False

    except discord.HTTPException:

        logging.warning(
            "Discord interaction response failed."
        )

        return False


# ==========================================
# EMAIL CONTENT EXTRACTION
# ==========================================

def get_email_content(message):

    fields = (
        "subject",
        "html",
        "text",
        "body",
        "textPlain",
        "textHtml",
        "text_plain",
        "text_html",
        "content",
        "bodyHtml",
        "bodyText",
        "plain"
    )

    parts = []

    for field in fields:

        value = message.get(field)

        if isinstance(value, str):
            parts.append(value)

        elif isinstance(value, dict):

            for item in value.values():

                if isinstance(item, str):
                    parts.append(item)

    return "\n".join(parts)


# ==========================================
# IMPROVED OTP DETECTION
# ==========================================

def extract_otp(message):

    content = get_email_content(message)

    content = html.unescape(content)

    content = re.sub(
        r"<(?:script|style)\b[^>]*>.*?"
        r"</(?:script|style)>",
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
        r"[\u200b\u200c\u200d\ufeff]",
        "",
        content
    )

    content = re.sub(
        r"\s+",
        " ",
        content
    )

    patterns = [

        (
            r"(?:OTP|verification code|security code|"
            r"confirmation code|login code|passcode|"
            r"authentication code|one.time password)"
            r"\s*(?:is)?\s*[:\-]?\s*"
            r"(\d{4,8})(?!\d)"
        ),

        (
            r"(?<!\d)(\d{4,8})(?!\d)"
            r"\s*(?:is your|is the)"
            r"\s*(?:OTP|verification code|"
            r"security code|login code)"
        ),

        (
            r"(?:OTP|verification code|security code)"
            r"\s*(?:is)?\s*[:\-]?\s*"
            r"(\d(?:[ -]\d){3,7})(?!\d)"
        )
    ]

    for pattern in patterns:

        match = re.search(
            pattern,
            content,
            re.IGNORECASE
        )

        if match:

            code = re.sub(
                r"\D",
                "",
                match.group(1)
            )

            if 4 <= len(code) <= 8:
                return code

    # Six-digit fallback
    matches = re.findall(
        r"(?<!\d)\d{6}(?!\d)",
        content
    )

    return matches[0] if matches else None


# ==========================================
# VERIFICATION LINK DETECTION
# ==========================================

def extract_verification_link(message):

    content = html.unescape(
        get_email_content(message)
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

        try:

            parsed = urlparse(url)

            if parsed.scheme != "https":
                continue

            if not parsed.hostname:
                continue

            if parsed.username or parsed.password:
                continue

            if any(
                word in (url + " " + label).lower()
                for word in keywords
            ):
                return url

        except ValueError:
            continue

    links = re.findall(
        r'https://[^\s<>"\']+',
        content
    )

    for link in links:

        try:

            parsed = urlparse(link)

            if not parsed.hostname:
                continue

            if parsed.username or parsed.password:
                continue

            if any(
                word in link.lower()
                for word in keywords
            ):
                return link

        except ValueError:
            continue

    return None


# ==========================================
# OWNER-ONLY PRIVACY BUTTONS
# ==========================================

class EmailView(discord.ui.View):

    def __init__(
        self,
        owner_id,
        email,
        otp=None,
        verification_link=None
    ):

        super().__init__(
            timeout=BUTTON_TIMEOUT
        )

        self.owner_id = owner_id
        self.email = email
        self.otp = otp
        self.verification_link = verification_link

        # SHOW EMAIL BUTTON

        email_button = discord.ui.Button(
            label="Show Email",
            emoji="📧",
            style=discord.ButtonStyle.primary
        )

        email_button.callback = self.show_email

        self.add_item(email_button)

        # SHOW OTP BUTTON

        if otp:

            otp_button = discord.ui.Button(
                label="Show OTP",
                emoji="🔐",
                style=discord.ButtonStyle.success
            )

            otp_button.callback = self.show_otp

            self.add_item(otp_button)

        # VERIFICATION BUTTON

        if verification_link:

            verify_button = discord.ui.Button(
                label="Verify Email",
                emoji="✅",
                style=discord.ButtonStyle.secondary
            )

            verify_button.callback = self.show_link

            self.add_item(verify_button)

    # ======================================
    # OWNER SECURITY CHECK
    # ======================================

    async def interaction_check(
        self,
        interaction: discord.Interaction
    ):

        if interaction.user.id != self.owner_id:

            await interaction.response.send_message(
                "🔒 **Access Denied!**\n"
                "Only the email owner can view "
                "the complete information.",
                ephemeral=True
            )

            return False

        return True

    # ======================================
    # PRIVATE EMAIL RESPONSE
    # ======================================

    async def show_email(self, interaction):

        embed = discord.Embed(
            title="📧 Your Private Email",
            color=discord.Color.blue()
        )

        embed.description = (
            f"```{self.email}```"
        )

        embed.set_thumbnail(
            url=interaction.user.display_avatar.url
        )

        embed.set_footer(
            text="Only you can see this message"
        )

        await interaction.response.send_message(
            embed=embed,
            ephemeral=True
        )

    # ======================================
    # PRIVATE OTP RESPONSE
    # ======================================

    async def show_otp(self, interaction):

        embed = discord.Embed(
            title="🔐 Your Private OTP",
            color=discord.Color.green()
        )

        embed.add_field(
            name="📧 Email",
            value=f"`{self.email}`",
            inline=False
        )

        embed.add_field(
            name="📋 Copy OTP",
            value=f"```{self.otp}```",
            inline=False
        )

        embed.set_thumbnail(
            url=interaction.user.display_avatar.url
        )

        embed.set_footer(
            text="Only you can see this message"
        )

        await interaction.response.send_message(
            embed=embed,
            ephemeral=True
        )

    # ======================================
    # PRIVATE VERIFICATION LINK
    # ======================================

    async def show_link(self, interaction):

        await interaction.response.send_message(
            "🔗 **Your private verification link**\n\n"
            f"{self.verification_link}\n\n"
            "Check the website before opening.",
            ephemeral=True,
            suppress_embeds=True
        )

    # ======================================
    # BUTTON ERROR HANDLING
    # ======================================

    async def on_error(
        self,
        interaction,
        error,
        item
    ):

        logging.warning(
            "Button error: %s",
            type(error).__name__
        )

        try:

            if not interaction.response.is_done():

                await interaction.response.send_message(
                    "❌ Button response failed. "
                    "Please try again.",
                    ephemeral=True
                )

        except discord.HTTPException:
            pass


# ==========================================
# PUBLIC EMBED PROFILE
# ==========================================

def add_profile(embed, inbox):

    embed.set_author(
        name=inbox["username"],
        icon_url=inbox["avatar_url"]
    )

    embed.set_thumbnail(
        url=inbox["avatar_url"]
    )

    embed.set_footer(
        text="🔒 Owner-only privacy protection"
    )

    embed.timestamp = discord.utils.utcnow()

    return embed


# ==========================================
# CREATE EMAIL COMMAND
# ==========================================

@bot.tree.command(
    name="create",
    description="Create your private temporary email"
)
async def create_email(
    interaction: discord.Interaction
):

    if not await safe_defer(interaction):
        return

    try:

        data = await api_request(
            "POST",
            f"{API}/api/email-box"
        )

        if not isinstance(data, dict):
            raise ValueError("Invalid API response")

        if isinstance(data.get("data"), dict):
            data = data["data"]

        email_address = data.get("email")
        inbox_uuid = data.get("uuid")

        if not email_address or not inbox_uuid:

            raise ValueError(
                "Email or inbox UUID missing"
            )

        inbox = {
            "email": str(email_address),
            "channel_id": interaction.channel_id,
            "seen": set(),
            "user_id": interaction.user.id,
            "username": interaction.user.display_name,
            "avatar_url": str(
                interaction.user.display_avatar.url
            )
        }

        active_inboxes[inbox_uuid] = inbox

        # ==================================
        # PRIVATE EMAIL FOR OWNER
        # ==================================

        private_embed = discord.Embed(
            title="✅ Your Email Is Ready!",
            color=discord.Color.green()
        )

        private_embed.add_field(
            name="📧 Your Full Email",
            value=f"```{email_address}```",
            inline=False
        )

        private_embed.add_field(
            name="📡 Status",
            value="Waiting for incoming emails",
            inline=False
        )

        private_embed.set_thumbnail(
            url=interaction.user.display_avatar.url
        )

        private_embed.set_footer(
            text="Only you can see this message"
        )

        await interaction.followup.send(
            embed=private_embed,
            ephemeral=True
        )

        # ==================================
        # PUBLIC MASKED EMAIL
        # ==================================

        public_embed = discord.Embed(
            title="📩 New Email Created",
            color=discord.Color.blue()
        )

        public_embed.add_field(
            name="👤 Owner",
            value=interaction.user.mention,
            inline=False
        )

        public_embed.add_field(
            name="📧 Protected Email",
            value=f"`{mask_email(email_address)}`",
            inline=False
        )

        public_embed.add_field(
            name="📡 Status",
            value="🟢 Waiting for incoming emails",
            inline=False
        )

        public_embed.add_field(
            name="🔒 Privacy",
            value=(
                "Only the owner can reveal "
                "the full email address."
            ),
            inline=False
        )

        add_profile(public_embed, inbox)

        view = EmailView(
            owner_id=interaction.user.id,
            email=email_address
        )

        channel = interaction.channel

        if channel is None:

            channel = await bot.fetch_channel(
                interaction.channel_id
            )

        await channel.send(
            embed=public_embed,
            view=view
        )

        logging.info(
            "Inbox created successfully for user %s",
            interaction.user.id
        )

    except Exception as error:

        logging.error(
            "Email creation failed: %s",
            type(error).__name__
        )

        try:

            await interaction.followup.send(
                "❌ Email creation failed. "
                "Please try again.",
                ephemeral=True
            )

        except discord.HTTPException:
            pass


# ==========================================
# API RESPONSE NORMALIZATION
# ==========================================

def normalize_messages(data):

    if isinstance(data, list):
        return data

    if isinstance(data, dict):

        for key in (
            "emails",
            "messages",
            "data",
            "items",
            "results"
        ):

            value = data.get(key)

            if isinstance(value, list):
                return value

            if isinstance(value, dict):

                result = normalize_messages(value)

                if result is not None:
                    return result

    return None


def normalize_email(message):

    if not isinstance(message, dict):
        return None

    for key in ("data", "email", "message"):

        if isinstance(message.get(key), dict):

            message = {
                **message,
                **message[key]
            }

    return message


# ==========================================
# CHECK INDIVIDUAL INBOX
# ==========================================

async def check_single_inbox(inbox_uuid, inbox):

    try:

        response = await api_request(
            "GET",
            f"{API}/api/email-box/"
            f"{inbox_uuid}/emails"
        )

        logging.info(
            "Inbox response type: %s",
            type(response).__name__
        )

        messages = normalize_messages(response)

        if messages is None:

            logging.warning(
                "Unexpected inbox API response"
            )

            return

        logging.info(
            "Received emails count: %s",
            len(messages)
        )

        for mail in messages:

            if not isinstance(mail, dict):
                continue

            mail_uuid = (
                mail.get("uuid")
                or mail.get("id")
                or mail.get("email_uuid")
            )

            if not mail_uuid:

                logging.warning(
                    "Email UUID missing"
                )

                continue

            if mail_uuid in inbox["seen"]:
                continue

            try:

                message = await api_request(
                    "GET",
                    f"{API}/api/email-box/"
                    f"{inbox_uuid}/email/{mail_uuid}"
                )

                message = normalize_email(message)

                if message is None:

                    logging.warning(
                        "Invalid email response"
                    )

                    continue

                # Preserve metadata from email list
                message = {
                    **mail,
                    **message
                }

                logging.info(
                    "Email received successfully"
                )

                logging.info(
                    "Email fields: %s",
                    list(message.keys())
                )

                otp = extract_otp(message)

                verification_link = (
                    extract_verification_link(
                        message
                    )
                )

                logging.info(
                    "OTP detected: %s",
                    bool(otp)
                )

                logging.info(
                    "Verification link detected: %s",
                    bool(verification_link)
                )

                channel = bot.get_channel(
                    inbox["channel_id"]
                )

                if channel is None:

                    channel = await bot.fetch_channel(
                        inbox["channel_id"]
                    )

                # ==========================
                # OTP NOTIFICATION
                # ==========================

                if otp:

                    embed = discord.Embed(
                        title="🔐 New OTP Received!",
                        color=discord.Color.green()
                    )

                    embed.add_field(
                        name="📧 Protected Email",
                        value=(
                            f"`{mask_email(inbox['email'])}`"
                        ),
                        inline=False
                    )

                    embed.add_field(
                        name="🔢 Protected OTP",
                        value=f"```{mask_otp(otp)}```",
                        inline=False
                    )

                    embed.add_field(
                        name="📡 Status",
                        value="🟢 OTP received successfully",
                        inline=False
                    )

                    embed.add_field(
                        name="🔒 Privacy",
                        value=(
                            "Press **Show OTP** to reveal "
                            "your complete code privately."
                        ),
                        inline=False
                    )

                # ==========================
                # VERIFICATION NOTIFICATION
                # ==========================

                elif verification_link:

                    embed = discord.Embed(
                        title="🔗 Verification Email Received!",
                        color=discord.Color.blue()
                    )

                    embed.add_field(
                        name="📧 Protected Email",
                        value=(
                            f"`{mask_email(inbox['email'])}`"
                        ),
                        inline=False
                    )

                    embed.add_field(
                        name="📡 Status",
                        value="🟢 Verification link received",
                        inline=False
                    )

                    embed.add_field(
                        name="🔒 Privacy",
                        value=(
                            "Only the owner can reveal "
                            "the verification link."
                        ),
                        inline=False
                    )

                # ==========================
                # NORMAL EMAIL NOTIFICATION
                # ==========================

                else:

                    embed = discord.Embed(
                        title="📨 New Email Received!",
                        color=discord.Color.orange()
                    )

                    embed.add_field(
                        name="📧 Protected Email",
                        value=(
                            f"`{mask_email(inbox['email'])}`"
                        ),
                        inline=False
                    )

                    embed.add_field(
                        name="📡 Status",
                        value=(
                            "No OTP or verification "
                            "link detected"
                        ),
                        inline=False
                    )

                # ==========================
                # PUBLIC OWNER INFORMATION
                # ==========================

                embed.add_field(
                    name="👤 Owner",
                    value=f"<@{inbox['user_id']}>",
                    inline=False
                )

                add_profile(embed, inbox)

                # Do not publish raw email subjects,
                # senders, bodies or verification URLs.

                view = EmailView(
                    owner_id=inbox["user_id"],
                    email=inbox["email"],
                    otp=otp,
                    verification_link=verification_link
                )

                await channel.send(
                    embed=embed,
                    view=view
                )

                # Mark as seen only after sending
                inbox["seen"].add(mail_uuid)

                logging.info(
                    "Email notification posted successfully"
                )

            except Exception as error:

                logging.error(
                    "Email processing failed: %s",
                    type(error).__name__
                )

    except aiohttp.ClientResponseError as error:

        logging.warning(
            "Inbox API HTTP error: %s",
            error.status
        )

    except asyncio.TimeoutError:

        logging.warning(
            "Inbox API request timed out"
        )

    except Exception as error:

        logging.error(
            "Inbox check failed: %s",
            type(error).__name__
        )


# ==========================================
# AUTOMATIC INBOX MONITORING
# ==========================================

@tasks.loop(seconds=CHECK_INTERVAL)
async def check_inboxes():

    if not active_inboxes:
        return

    logging.info(
        "Checking %s active inboxes",
        len(active_inboxes)
    )

    # Check multiple inboxes concurrently,
    # with a maximum of five at a time.

    semaphore = asyncio.Semaphore(5)

    async def limited_check(uuid, inbox):

        async with semaphore:

            await check_single_inbox(
                uuid,
                inbox
            )

    await asyncio.gather(
        *[
            limited_check(uuid, inbox)
            for uuid, inbox
            in list(active_inboxes.items())
        ],
        return_exceptions=True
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

        except discord.HTTPException:

            logging.warning(
                "Slash command sync failed"
            )

    await bot.change_presence(
        status=discord.Status.online,
        activity=discord.Activity(
            type=discord.ActivityType.watching,
            name="🔒 Private Emails | /create"
        )
    )

    logging.info(
        "======================================"
    )

    logging.info(
        "BOT IS READY!"
    )

    logging.info(
        "Privacy protection enabled"
    )

    logging.info(
        "======================================"
    )


# ==========================================
# START BOT
# ==========================================

if not TOKEN:

    raise RuntimeError(
        "DISCORD_TOKEN is missing "
        "in Railway Variables"
    )

bot.run(TOKEN)
