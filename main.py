
import os
import re
import io
import html
import asyncio
import logging

import aiohttp
import discord

from html.parser import HTMLParser
from urllib.parse import urlparse, quote
from discord.ext import commands, tasks


# ==========================================
# CONFIGURATION
# ==========================================

TOKEN = os.getenv("DISCORD_TOKEN")
API = "https://tempfastmail.com"

CHECK_INTERVAL = 10
BUTTON_TIMEOUT = 3600
REQUEST_TIMEOUT = 20
MAX_CONCURRENT_REQUESTS = 5

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

logger = logging.getLogger("EmailBot")

active_inboxes = {}


# ==========================================
# DISCORD BOT
# ==========================================

class MailBot(commands.Bot):

    async def setup_hook(self):

        self.http_session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(
                total=REQUEST_TIMEOUT
            )
        )

        await self.tree.sync()

        logger.info("Slash commands synced")

        check_inboxes.start()

    async def close(self):

        check_inboxes.cancel()

        if hasattr(self, "http_session"):

            if not self.http_session.closed:

                await self.http_session.close()

        await super().close()


bot = MailBot(
    command_prefix="!",
    intents=discord.Intents.default(),
    allowed_mentions=discord.AllowedMentions.none()
)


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

async def api_request(method, path):

    url = f"{API}{path}"

    async with bot.http_session.request(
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

    except discord.NotFound:

        logger.warning(
            "Interaction expired. Please retry."
        )

        return False

    except discord.HTTPException:

        logger.warning(
            "Interaction response failed"
        )

        return False


# ==========================================
# HTML EMAIL PARSER
# ==========================================

class EmailHTMLParser(HTMLParser):

    def __init__(self):

        super().__init__(
            convert_charrefs=True
        )

        self.text_parts = []
        self.links = []
        self.hidden_depth = 0

    def handle_starttag(self, tag, attrs):

        tag = tag.lower()

        if tag in ("script", "style", "head"):

            self.hidden_depth += 1
            return

        if self.hidden_depth:
            return

        attributes = dict(attrs)

        if tag == "a":

            href = attributes.get("href")

            if href:
                self.links.append(href)

        if tag in (
            "br", "p", "div", "tr",
            "li", "table", "section",
            "h1", "h2", "h3", "h4"
        ):

            self.text_parts.append("\n")

    def handle_endtag(self, tag):

        tag = tag.lower()

        if tag in ("script", "style", "head"):

            self.hidden_depth = max(
                0,
                self.hidden_depth - 1
            )

            return

        if self.hidden_depth:
            return

        if tag in (
            "p", "div", "tr",
            "li", "section"
        ):

            self.text_parts.append("\n")

    def handle_data(self, data):

        if not self.hidden_depth:

            self.text_parts.append(data)

    def get_text(self):

        return "".join(self.text_parts)


# ==========================================
# EMAIL CONTENT EXTRACTION
# ==========================================

CONTENT_FIELDS = (
    "subject",
    "html",
    "text",
    "body",
    "content",
    "plain",
    "textPlain",
    "textHtml",
    "text_plain",
    "text_html",
    "bodyHtml",
    "bodyText",
    "body_html",
    "body_text",
    "plainText",
    "htmlBody",
    "textBody",
    "message",
    "verification_link",
    "verificationLink",
    "links"
)


def collect_strings(value, depth=0):

    if depth > 6:
        return []

    if isinstance(value, str):

        return [value] if value.strip() else []

    if isinstance(value, dict):

        results = []

        for item in value.values():

            results.extend(
                collect_strings(item, depth + 1)
            )

        return results

    if isinstance(value, list):

        results = []

        for item in value:

            results.extend(
                collect_strings(item, depth + 1)
            )

        return results

    return []


def get_email_content(message):

    parts = []

    for field in CONTENT_FIELDS:

        value = message.get(field)

        parts.extend(
            collect_strings(value)
        )

    # Remove identical duplicate content
    parts = list(dict.fromkeys(parts))

    return "\n".join(parts)


# ==========================================
# CLEAN TEXT MESSAGE
# ==========================================

def extract_text(message):

    fields = (
        "text",
        "textPlain",
        "text_plain",
        "plainText",
        "plain",
        "bodyText",
        "body_text",
        "textBody",
        "body",
        "content",
        "html",
        "textHtml",
        "text_html",
        "bodyHtml",
        "body_html",
        "htmlBody",
        "message"
    )

    parts = []

    for field in fields:

        for value in collect_strings(
            message.get(field)
        ):

            parser = EmailHTMLParser()

            try:

                parser.feed(value)
                parser.close()

                cleaned = parser.get_text()

            except Exception:

                cleaned = value

            cleaned = html.unescape(cleaned)

            cleaned = re.sub(
                r"[\u200b\u200c\u200d\ufeff]",
                "",
                cleaned
            )

            cleaned = re.sub(
                r"[ \t]+",
                " ",
                cleaned
            )

            cleaned = re.sub(
                r"\n{3,}",
                "\n\n",
                cleaned
            ).strip()

            if cleaned and cleaned not in parts:

                parts.append(cleaned)

    return "\n\n".join(parts)


# ==========================================
# OTP DETECTION
# ==========================================

def extract_otp(message):

    subject = str(
        message.get("subject") or ""
    )

    text = extract_text(message)

    content = html.unescape(
        subject + "\n" + text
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
            r"(?:OTP|verification code|"
            r"security code|confirmation code|"
            r"login code|passcode|"
            r"authentication code|"
            r"one.time password)"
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
            r"(?:OTP|verification code|"
            r"security code)"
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

    # Fallback for six-digit codes
    matches = re.findall(
        r"(?<!\d)\d{6}(?!\d)",
        content
    )

    return matches[0] if matches else None


# ==========================================
# ALL HTTPS LINKS DETECTION
# ==========================================

def extract_https_links(message):

    content = get_email_content(message)

    candidates = []

    parser = EmailHTMLParser()

    try:

        parser.feed(content)
        parser.close()

        candidates.extend(parser.links)

    except Exception:

        pass

    # Detect ordinary HTTPS links
    candidates.extend(

        re.findall(
            r'https://[^\s<>"\']+',
            html.unescape(content),
            flags=re.IGNORECASE
        )

    )

    # Detect links inside cleaned text
    candidates.extend(

        re.findall(
            r'https://[^\s<>"\']+',
            extract_text(message),
            flags=re.IGNORECASE
        )

    )

    links = []
    seen = set()

    for candidate in candidates:

        url = html.unescape(
            str(candidate)
        ).strip()

        url = url.rstrip(".,;!?")

        try:

            parsed = urlparse(url)

            if parsed.scheme.lower() != "https":
                continue

            if not parsed.hostname:
                continue

            if parsed.username or parsed.password:
                continue

            if url in seen:
                continue

            seen.add(url)
            links.append(url)

        except ValueError:

            continue

    return links


# ==========================================
# VERIFICATION LINK CLASSIFICATION
# ==========================================

def is_verification_link(url):

    keywords = (
        "verify",
        "verification",
        "confirm",
        "activate",
        "activation",
        "validate"
    )

    return any(
        keyword in url.lower()
        for keyword in keywords
    )


# ==========================================
# PRIVATE TEXT RESPONSE
# ==========================================

async def send_private_text(
    interaction,
    title,
    content,
    filename
):

    content = str(content or "")

    if not content.strip():

        await interaction.response.send_message(
            "No content available.",
            ephemeral=True
        )

        return

    # Short content: show directly in Discord
    if len(content) <= 1750:

        safe_content = content.replace(
            "```",
            "`\u200b``"
        )

        await interaction.response.send_message(
            f"**{title}**\n"
            f"```{safe_content}```",
            ephemeral=True,
            suppress_embeds=True
        )

        return

    # Long content: send text file
    file = discord.File(
        io.BytesIO(
            content.encode("utf-8")
        ),
        filename=filename
    )

    await interaction.response.send_message(
        f"**{title}**\n"
        "The complete content is attached below.",
        file=file,
        ephemeral=True,
        suppress_embeds=True
    )


# ==========================================
# OWNER-ONLY BUTTONS
# ==========================================

class EmailView(discord.ui.View):

    def __init__(
        self,
        owner_id,
        email,
        otp=None,
        links=None,
        text=None,
        subject=None,
        sender=None
    ):

        super().__init__(
            timeout=BUTTON_TIMEOUT
        )

        self.owner_id = owner_id
        self.email = email
        self.otp = otp
        self.links = links or []
        self.text = text or ""
        self.subject = subject or ""
        self.sender = sender or ""

        # Always show email button
        self.create_button(
            label="Show Email",
            emoji="📧",
            style=discord.ButtonStyle.primary,
            callback=self.show_email
        )

        # OTP button only if OTP exists
        if self.otp:

            self.create_button(
                label="Show OTP",
                emoji="🔐",
                style=discord.ButtonStyle.success,
                callback=self.show_otp
            )

        # Links button only if links exist
        if self.links:

            self.create_button(
                label=f"Show Links ({len(self.links)})",
                emoji="🔗",
                style=discord.ButtonStyle.secondary,
                callback=self.show_links
            )

        # Text button if message content exists
        if self.text or self.subject:

            self.create_button(
                label="Show Text",
                emoji="📝",
                style=discord.ButtonStyle.secondary,
                callback=self.show_text
            )

    def create_button(
        self,
        label,
        emoji,
        style,
        callback
    ):

        button = discord.ui.Button(
            label=label,
            emoji=emoji,
            style=style
        )

        button.callback = callback

        self.add_item(button)

    # ======================================
    # SECURITY CHECK
    # ======================================

    async def interaction_check(
        self,
        interaction
    ):

        if interaction.user.id != self.owner_id:

            await interaction.response.send_message(
                "🔒 **Access Denied!**\n"
                "Only the email owner can view "
                "this private information.",
                ephemeral=True
            )

            return False

        return True

    # ======================================
    # SHOW FULL EMAIL
    # ======================================

    async def show_email(self, interaction):

        await send_private_text(
            interaction,
            "📧 Your Private Email",
            self.email,
            "email.txt"
        )

    # ======================================
    # SHOW FULL OTP
    # ======================================

    async def show_otp(self, interaction):

        await send_private_text(
            interaction,
            "🔐 Your Private OTP",
            self.otp,
            "otp.txt"
        )

    # ======================================
    # SHOW ALL LINKS
    # ======================================

    async def show_links(self, interaction):

        if not self.links:

            await interaction.response.send_message(
                "No links detected.",
                ephemeral=True
            )

            return

        parts = []

        for index, url in enumerate(
            self.links,
            start=1
        ):

            link_type = (
                "Possible Verification Link"
                if is_verification_link(url)
                else "HTTPS Link"
            )

            parts.append(
                f"{index}. {link_type}\n{url}"
            )

        content = "\n\n".join(parts)

        await send_private_text(
            interaction,
            f"🔗 Your Email Links ({len(self.links)})",
            content,
            "email_links.txt"
        )

    # ======================================
    # SHOW FULL TEXT MESSAGE
    # ======================================

    async def show_text(self, interaction):

        content = (
            f"From: {self.sender or 'Unknown'}\n"
            f"Subject: {self.subject or 'No subject'}\n"
            f"\nMessage:\n"
            f"{self.text or 'No text content'}"
        )

        await send_private_text(
            interaction,
            "📝 Your Private Email Message",
            content,
            "email_message.txt"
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

        logger.warning(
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
# PROFILE PHOTO AND USERNAME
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
            "/api/email-box"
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
                "Email or inbox UUID missing"
            )

        inbox = {
            "email": str(email_address),
            "channel_id": interaction.channel_id,
            "user_id": interaction.user.id,
            "username": interaction.user.display_name,
            "avatar_url": str(
                interaction.user.display_avatar.url
            ),
            "seen": set()
        }

        active_inboxes[str(inbox_uuid)] = inbox

        # Private full email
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
            value="Waiting for incoming messages",
            inline=False
        )

        private_embed.set_thumbnail(
            url=inbox["avatar_url"]
        )

        private_embed.set_footer(
            text="Only you can see this message"
        )

        await interaction.followup.send(
            embed=private_embed,
            ephemeral=True
        )

        # Public masked email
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
            value="🟢 Waiting for messages",
            inline=False
        )

        add_profile(public_embed, inbox)

        view = EmailView(
            owner_id=inbox["user_id"],
            email=inbox["email"]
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

        logger.info(
            "Inbox created successfully"
        )

    except Exception as error:

        logger.error(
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
# NORMALIZE API RESPONSES
# ==========================================

def normalize_messages(data, depth=0):

    if depth > 6:

        return None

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
                    value,
                    depth + 1
                )

                if result is not None:

                    return result

    return None


def normalize_email(message):

    if not isinstance(message, dict):

        return None

    for _ in range(5):

        changed = False

        for key in (
            "data",
            "email",
            "message"
        ):

            value = message.get(key)

            if isinstance(value, dict):

                message = {
                    **message,
                    **value
                }

                message.pop(key, None)

                changed = True

        if not changed:

            break

    return message


# ==========================================
# BUILD PUBLIC EMAIL NOTIFICATION
# ==========================================

def build_notification(
    inbox,
    otp,
    links,
    text,
    subject
):

    # Select title based on detected content
    if otp and links:

        title = "🔐 OTP & Links Received!"
        color = discord.Color.green()

    elif otp:

        title = "🔐 New OTP Received!"
        color = discord.Color.green()

    elif links:

        title = "🔗 Email Links Received!"
        color = discord.Color.blue()

    else:

        title = "📨 New Email Received!"
        color = discord.Color.orange()

    embed = discord.Embed(
        title=title,
        color=color
    )

    embed.add_field(
        name="👤 Owner",
        value=f"<@{inbox['user_id']}>",
        inline=False
    )

    embed.add_field(
        name="📧 Protected Email",
        value=f"`{mask_email(inbox['email'])}`",
        inline=False
    )

    # Display masked OTP
    if otp:

        embed.add_field(
            name="🔐 Protected OTP",
            value=f"```{mask_otp(otp)}```",
            inline=False
        )

    # Display number of detected links
    if links:

        verification_count = sum(
            is_verification_link(url)
            for url in links
        )

        embed.add_field(
            name="🔗 Links Detected",
            value=(
                f"**{len(links)}** HTTPS link(s)\n"
                f"**{verification_count}** possible "
                "verification link(s)"
            ),
            inline=False
        )

    # Display text availability
    if text or subject:

        embed.add_field(
            name="📝 Message",
            value="Text message available",
            inline=False
        )

    embed.add_field(
        name="📡 Status",
        value="🟢 Email received successfully",
        inline=False
    )

    embed.add_field(
        name="🔒 Privacy",
        value=(
            "Use the buttons below to view "
            "your private information."
        ),
        inline=False
    )

    return add_profile(embed, inbox)


# ==========================================
# CHECK INDIVIDUAL INBOX
# ==========================================

async def check_single_inbox(
    inbox_uuid,
    inbox
):

    try:

        safe_uuid = quote(
            str(inbox_uuid),
            safe=""
        )

        response = await api_request(
            "GET",
            f"/api/email-box/{safe_uuid}/emails"
        )

        messages = normalize_messages(
            response
        )

        if messages is None:

            logger.warning(
                "Unexpected inbox API response"
            )

            return

        logger.info(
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

                logger.warning(
                    "Email UUID missing"
                )

                continue

            mail_uuid = str(mail_uuid)

            if mail_uuid in inbox["seen"]:

                continue

            try:

                safe_mail_uuid = quote(
                    mail_uuid,
                    safe=""
                )

                response = await api_request(
                    "GET",
                    f"/api/email-box/{safe_uuid}/"
                    f"email/{safe_mail_uuid}"
                )

                message = normalize_email(
                    response
                )

                if message is None:

                    logger.warning(
                        "Invalid email response"
                    )

                    continue

                # Combine metadata and full message
                message = {
                    **mail,
                    **message
                }

                # Detect every content type
                otp = extract_otp(message)

                links = extract_https_links(
                    message
                )

                text = extract_text(message)

                subject = str(
                    message.get("subject") or ""
                )

                sender = str(
                    message.get("from")
                    or message.get("sender")
                    or "Unknown"
                )

                # Safe debugging logs
                logger.info(
                    "Email received successfully"
                )

                logger.info(
                    "Email fields: %s",
                    list(message.keys())
                )

                logger.info(
                    "OTP detected: %s",
                    bool(otp)
                )

                logger.info(
                    "HTTPS links detected: %s",
                    len(links)
                )

                logger.info(
                    "Text detected: %s",
                    bool(text)
                )

                # Find Discord channel
                channel = bot.get_channel(
                    inbox["channel_id"]
                )

                if channel is None:

                    channel = await bot.fetch_channel(
                        inbox["channel_id"]
                    )

                # Create public notification
                embed = build_notification(
                    inbox=inbox,
                    otp=otp,
                    links=links,
                    text=text,
                    subject=subject
                )

                # Automatically add relevant buttons
                view = EmailView(
                    owner_id=inbox["user_id"],
                    email=inbox["email"],
                    otp=otp,
                    links=links,
                    text=text,
                    subject=subject,
                    sender=sender
                )

                await channel.send(
                    embed=embed,
                    view=view
                )

                # Mark seen only after successful send
                inbox["seen"].add(mail_uuid)

                logger.info(
                    "Discord notification sent"
                )

            except Exception as error:

                logger.error(
                    "Email processing failed: %s",
                    type(error).__name__
                )

    except aiohttp.ClientResponseError as error:

        logger.warning(
            "Inbox API HTTP error: %s",
            error.status
        )

    except asyncio.TimeoutError:

        logger.warning(
            "Inbox API request timed out"
        )

    except Exception as error:

        logger.error(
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

    logger.info(
        "Checking %s active inboxes",
        len(active_inboxes)
    )

    semaphore = asyncio.Semaphore(
        MAX_CONCURRENT_REQUESTS
    )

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
# WAIT UNTIL DISCORD IS READY
# ==========================================

@check_inboxes.before_loop
async def before_check():

    await bot.wait_until_ready()


# ==========================================
# BOT READY EVENT
# ==========================================

@bot.event
async def on_ready():

    logger.info(
        "Logged in as %s",
        bot.user
    )

    await bot.change_presence(
        status=discord.Status.online,
        activity=discord.Activity(
            type=discord.ActivityType.watching,
            name="Private Emails | /create"
        )
    )

    logger.info(
        "===================================="
    )

    logger.info("BOT IS READY!")

    logger.info("OTP detection: ENABLED")
    logger.info("HTTPS link detection: ENABLED")
    logger.info("Text detection: ENABLED")
    logger.info("Privacy protection: ENABLED")

    logger.info(
        "===================================="
    )


# ==========================================
# START BOT
# ==========================================

if __name__ == "__main__":

    if not TOKEN:

        raise RuntimeError(
            "DISCORD_TOKEN is missing "
            "in Railway Variables"
        )

    bot.run(TOKEN)
