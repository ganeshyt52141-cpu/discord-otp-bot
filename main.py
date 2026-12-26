import os
import re
import html
import io
import asyncio
import logging
import aiohttp
import discord

from html.parser import HTMLParser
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
            "Discord interaction failed."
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
# OTP DETECTION
# ==========================================

def extract_otp(message):

    content = get_email_content(message)

    content = html.unescape(content)

    # Remove scripts and styles

    content = re.sub(
        r"<(?:script|style)\b[^>]*>.*?"
        r"</(?:script|style)>",
        " ",
        content,
        flags=re.IGNORECASE | re.DOTALL
    )

    # Remove HTML tags

    content = re.sub(
        r"<[^>]*>",
        " ",
        content
    )

    # Remove invisible characters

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

    # Original 6-digit fallback

    matches = re.findall(
        r"(?<!\d)\d{6}(?!\d)",
        content
    )

    return matches[0] if matches else None


# ==========================================
# HTTPS LINK PARSER
# ==========================================

class EmailLinkParser(HTMLParser):

    def __init__(self):

        super().__init__(
            convert_charrefs=True
        )

        self.links = []

    def handle_starttag(self, tag, attrs):

        attributes = dict(attrs)

        # Extract actual button and anchor links

        if tag.lower() == "a":

            url = attributes.get("href")

            if url:

                self.links.append(url)

        # Some emails use image links

        if tag.lower() == "img":

            url = attributes.get("src")

            if url:

                self.links.append(url)


# ==========================================
# EXTRACT ALL HTTPS LINKS
# ==========================================

def extract_https_links(message):

    content = get_email_content(message)

    parser = EmailLinkParser()

    try:

        parser.feed(content)

    except Exception:

        logging.warning(
            "HTML parsing failed."
        )

    candidates = list(parser.links)

    # Detect URLs in plain text

    decoded = html.unescape(content)

    text_links = re.findall(
        r'https://[^\s<>"\']+',
        decoded,
        flags=re.IGNORECASE
    )

    candidates.extend(text_links)

    links = []

    for candidate in candidates:

        link = html.unescape(
            candidate
        ).strip()

        # Remove common text punctuation

        link = link.rstrip(".,;!")

        try:

            parsed = urlparse(link)

            if parsed.scheme.lower() != "https":

                continue

            if not parsed.hostname:

                continue

            if parsed.username or parsed.password:

                continue

            if any(
                char.isspace()
                for char in link
            ):

                continue

            if link not in links:

                links.append(link)

        except ValueError:

            continue

    return links


# ==========================================
# IDENTIFY VERIFICATION LINKS
# ==========================================

def extract_verification_links(message):

    links = extract_https_links(message)

    keywords = (
        "verify",
        "verification",
        "confirm",
        "activate",
        "activation",
        "validate"
    )

    verification_links = []

    for link in links:

        if any(
            word in link.lower()
            for word in keywords
        ):

            verification_links.append(link)

    return verification_links


# ==========================================
# OWNER-ONLY DISCORD BUTTONS
# ==========================================

class EmailView(discord.ui.View):

    def __init__(
        self,
        owner_id,
        email,
        otp=None,
        https_links=None
    ):

        super().__init__(
            timeout=BUTTON_TIMEOUT
        )

        self.owner_id = owner_id
        self.email = email
        self.otp = otp
        self.https_links = https_links or []

        # ==================================
        # SHOW EMAIL BUTTON
        # ==================================

        email_button = discord.ui.Button(
            label="Show Email",
            emoji="📧",
            style=discord.ButtonStyle.primary
        )

        email_button.callback = self.show_email

        self.add_item(email_button)

        # ==================================
        # SHOW OTP BUTTON
        # ==================================

        if self.otp:

            otp_button = discord.ui.Button(
                label="Show OTP",
                emoji="🔐",
                style=discord.ButtonStyle.success
            )

            otp_button.callback = self.show_otp

            self.add_item(otp_button)

        # ==================================
        # SHOW LINKS BUTTON
        # ==================================

        if self.https_links:

            link_button = discord.ui.Button(
                label="Show Links",
                emoji="🔗",
                style=discord.ButtonStyle.secondary
            )

            link_button.callback = self.show_links

            self.add_item(link_button)

    # ======================================
    # OWNER SECURITY CHECK
    # ======================================

    async def interaction_check(
        self,
        interaction
    ):

        if interaction.user.id != self.owner_id:

            await interaction.response.send_message(
                "🔒 Access denied. "
                "Only the inbox owner can view this.",
                ephemeral=True
            )

            return False

        return True

    # ======================================
    # PRIVATE EMAIL
    # ======================================

    async def show_email(
        self,
        interaction
    ):

        embed = discord.Embed(
            title="📧 Your Private Email",
            description=f"```{self.email}```",
            color=discord.Color.blue()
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
    # PRIVATE OTP
    # ======================================

    async def show_otp(
        self,
        interaction
    ):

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
            name="📋 OTP Code",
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
    # PRIVATE HTTPS LINKS
    # ======================================

    async def show_links(
        self,
        interaction
    ):

        if not self.https_links:

            await interaction.response.send_message(
                "No HTTPS links found.",
                ephemeral=True
            )

            return

        content = "\n\n".join(
            f"Link {index}\n{url}"
            for index, url in enumerate(
                self.https_links,
                start=1
            )
        )

        # Long messages are sent as a file

        if len(content) > 1800:

            file = discord.File(
                io.BytesIO(
                    content.encode("utf-8")
                ),
                filename="email_links.txt"
            )

            await interaction.response.send_message(
                f"🔗 Found {len(self.https_links)} links.\n"
                "Your links are in the attached file.",
                file=file,
                ephemeral=True
            )

            return

        await interaction.response.send_message(
            f"🔗 **Your Private Links**\n\n"
            f"{content}",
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
                    "❌ Please try again.",
                    ephemeral=True
                )

        except discord.HTTPException:

            pass


# ==========================================
# USER PROFILE EMBED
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


# ==========================================
# CREATE TEMPORARY EMAIL
# ==========================================

@bot.tree.command(
    name="create",
    description="Create a private temporary email"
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

            raise ValueError(
                "Invalid API response"
            )

        if isinstance(data.get("data"), dict):

            data = data["data"]

        email_address = data.get("email")

        inbox_uuid = data.get("uuid")

        if not email_address or not inbox_uuid:

            raise ValueError(
                "Email or UUID missing"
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
        # PRIVATE EMAIL RESPONSE
        # ==================================

        private_embed = discord.Embed(
            title="✅ Your Email Is Ready!",
            color=discord.Color.green()
        )

        private_embed.add_field(
            name="📧 Your Email",
            value=f"```{email_address}```",
            inline=False
        )

        private_embed.add_field(
            name="📡 Status",
            value="Waiting for emails",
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

        add_profile(
            public_embed,
            inbox
        )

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
            "Inbox created for user %s",
            interaction.user.id
        )

    except Exception as error:

        logging.error(
            "Email creation failed: %s",
            type(error).__name__
        )

        try:

            await interaction.followup.send(
                "❌ Email creation or notification failed. "
                "Check the bot permissions and logs.",
                ephemeral=True
            )

        except discord.HTTPException:

            pass


# ==========================================
# NORMALIZE API RESPONSES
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

                result = normalize_messages(
                    value
                )

                if result is not None:

                    return result

    return None


def normalize_email(message):

    if not isinstance(message, dict):

        return None

    for key in (
        "data",
        "email",
        "message"
    ):

        if isinstance(
            message.get(key),
            dict
        ):

            message = {
                **message,
                **message[key]
            }

    return message


# ==========================================
# CHECK INDIVIDUAL INBOX
# ==========================================

async def check_single_inbox(
    inbox_uuid,
    inbox
):

    try:

        response = await api_request(
            "GET",
            f"{API}/api/email-box/"
            f"{inbox_uuid}/emails"
        )

        messages = normalize_messages(
            response
        )

        if messages is None:

            logging.warning(
                "Unexpected inbox API response."
            )

            return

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
                    "Email UUID missing."
                )

                continue

            if mail_uuid in inbox["seen"]:

                continue

            try:

                # ==========================
                # GET FULL EMAIL
                # ==========================

                message = await api_request(
                    "GET",
                    f"{API}/api/email-box/"
                    f"{inbox_uuid}/email/{mail_uuid}"
                )

                message = normalize_email(
                    message
                )

                if message is None:

                    continue

                message = {
                    **mail,
                    **message
                }

                # ==========================
                # DETECT OTP
                # ==========================

                otp = extract_otp(
                    message
                )

                # ==========================
                # DETECT ALL HTTPS LINKS
                # ==========================

                https_links = extract_https_links(
                    message
                )

                # ==========================
                # DETECT VERIFICATION LINKS
                # ==========================

                verification_links = (
                    extract_verification_links(
                        message
                    )
                )

                logging.info(
                    "Email received | OTP: %s | "
                    "HTTPS links: %s | "
                    "Verification links: %s",
                    bool(otp),
                    len(https_links),
                    len(verification_links)
                )

                # ==========================
                # GET DISCORD CHANNEL
                # ==========================

                channel = bot.get_channel(
                    inbox["channel_id"]
                )

                if channel is None:

                    channel = await bot.fetch_channel(
                        inbox["channel_id"]
                    )

                # ==========================
                # EMBED TITLE AND COLOR
                # ==========================

                if otp and https_links:

                    title = (
                        "🔐 OTP and Links Received!"
                    )

                    color = discord.Color.green()

                elif otp:

                    title = (
                        "🔐 New OTP Received!"
                    )

                    color = discord.Color.green()

                elif verification_links:

                    title = (
                        "✅ Verification Email Received!"
                    )

                    color = discord.Color.blue()

                elif https_links:

                    title = (
                        "🔗 Email Links Received!"
                    )

                    color = discord.Color.blue()

                else:

                    title = (
                        "📨 New Email Received!"
                    )

                    color = discord.Color.orange()

                embed = discord.Embed(
                    title=title,
                    color=color
                )

                # ==========================
                # PUBLIC MASKED EMAIL
                # ==========================

                embed.add_field(
                    name="📧 Protected Email",
                    value=(
                        f"`{mask_email(inbox['email'])}`"
                    ),
                    inline=False
                )

                # ==========================
                # PUBLIC MASKED OTP
                # ==========================

                if otp:

                    embed.add_field(
                        name="🔢 Protected OTP",
                        value=(
                            f"`{mask_otp(otp)}`"
                        ),
                        inline=False
                    )

                # ==========================
                # LINK INFORMATION
                # ==========================

                if https_links:

                    embed.add_field(
                        name="🔗 HTTPS Links",
                        value=(
                            f"{len(https_links)} link(s) received"
                        ),
                        inline=False
                    )

                    embed.add_field(
                        name="✅ Verification Links",
                        value=str(
                            len(verification_links)
                        ),
                        inline=False
                    )

                    embed.add_field(
                        name="🔒 Link Access",
                        value=(
                            "Press **Show Links** to view "
                            "all links privately."
                        ),
                        inline=False
                    )

                # ==========================
                # NORMAL EMAIL STATUS
                # ==========================

                if not otp and not https_links:

                    embed.add_field(
                        name="📡 Status",
                        value=(
                            "Email received. "
                            "No OTP or HTTPS links detected."
                        ),
                        inline=False
                    )

                # ==========================
                # USER INFORMATION
                # ==========================

                embed.add_field(
                    name="👤 Owner",
                    value=(
                        f"<@{inbox['user_id']}>"
                    ),
                    inline=False
                )

                add_profile(
                    embed,
                    inbox
                )

                # ==========================
                # PRIVATE ACCESS BUTTONS
                # ==========================

                view = EmailView(
                    owner_id=inbox["user_id"],
                    email=inbox["email"],
                    otp=otp,
                    https_links=https_links
                )

                # ==========================
                # SEND PUBLIC NOTIFICATION
                # ==========================

                await channel.send(
                    embed=embed,
                    view=view,
                    allowed_mentions=(
                        discord.AllowedMentions.none()
                    )
                )

                # Mark seen only after sending

                inbox["seen"].add(
                    mail_uuid
                )

                logging.info(
                    "Email notification posted successfully."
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
            "Inbox API request timed out."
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

    semaphore = asyncio.Semaphore(5)

    async def limited_check(
        inbox_uuid,
        inbox
    ):

        async with semaphore:

            await check_single_inbox(
                inbox_uuid,
                inbox
            )

    await asyncio.gather(
        *[
            limited_check(
                inbox_uuid,
                inbox
            )
            for inbox_uuid, inbox
            in list(active_inboxes.items())
        ],
        return_exceptions=True
    )


# ==========================================
# WAIT FOR DISCORD READY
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
            "Inbox monitoring started."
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
                "Slash commands synced."
            )

        except discord.HTTPException:

            logging.warning(
                "Slash command sync failed."
            )

    await bot.change_presence(
        activity=discord.Activity(
            type=discord.ActivityType.watching,
            name="Private Emails | /create"
        )
    )

    logging.info(
        "BOT IS READY!"
    )

    logging.info(
        "OTP detection enabled."
    )

    logging.info(
        "HTTPS link detection enabled."
    )

    logging.info(
        "Owner-only privacy enabled."
    )


# ==========================================
# START BOT
# ==========================================

if not TOKEN:

    raise RuntimeError(
        "DISCORD_TOKEN is missing "
        "in Railway Variables."
    )

bot.run(TOKEN)
