import os
import re
import io
import html
import time
import secrets
import asyncio
import logging

import aiohttp
import discord

from html.parser import HTMLParser
from urllib.parse import urlparse, quote
from discord.ext import commands, tasks


# ================= CONFIGURATION =================

TOKEN = os.getenv("DISCORD_TOKEN")

TEMPFAST_API = "https://tempfastmail.com"
MAILTM_API = "https://api.mail.tm"

CHECK_INTERVAL = 30
BUTTON_TIMEOUT = 3600
REQUEST_TIMEOUT = 25

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

logger = logging.getLogger("EmailBot")

active_inboxes = {}

mailtm_lock = asyncio.Lock()


# ================= DISCORD BOT =================

class MailBot(commands.Bot):

    async def setup_hook(self):

        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(
                total=REQUEST_TIMEOUT
            )
        )

        try:
            await self.tree.sync()
            logger.info("Slash commands synced")

        except discord.HTTPException as error:
            logger.warning(
                "Command sync failed: %s",
                error.status
            )

        check_inboxes.start()

    async def close(self):

        if check_inboxes.is_running():
            check_inboxes.cancel()

        session = getattr(self, "session", None)

        if session and not session.closed:
            await session.close()

        await super().close()


bot = MailBot(
    command_prefix="!",
    intents=discord.Intents.default(),
    allowed_mentions=discord.AllowedMentions.none()
)


# ================= PRIVACY MASKING =================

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


# ================= API REQUESTS =================

async def api_request(
    provider,
    method,
    path,
    token=None,
    data=None
):

    base_url = (
        MAILTM_API
        if provider == "mailtm"
        else TEMPFAST_API
    )

    headers = {
        "Accept": "application/json"
    }

    if token:
        headers["Authorization"] = f"Bearer {token}"

    async def request():

        async with bot.session.request(
            method,
            base_url + path,
            headers=headers,
            json=data,
            allow_redirects=False
        ) as response:

            if response.status == 429:
                raise RuntimeError("Provider rate limit")

            response.raise_for_status()

            if not 200 <= response.status < 300:
                raise RuntimeError("Unexpected API response")

            return await response.json(
                content_type=None
            )

    # Pace Mail.tm requests.
    if provider == "mailtm":

        async with mailtm_lock:
            await asyncio.sleep(0.16)
            return await request()

    return await request()


# ================= API RESPONSE HELPERS =================

def collection(data):

    if isinstance(data, list):
        return data

    if isinstance(data, dict):

        for key in (
            "hydra:member",
            "member",
            "emails",
            "messages",
            "data",
            "items"
        ):

            value = data.get(key)

            if isinstance(value, list):
                return value

    return []


def unwrap_message(data):

    if not isinstance(data, dict):
        return {}

    message = dict(data)

    for _ in range(5):

        nested_key = next(
            (
                key
                for key in ("data", "email", "message")
                if isinstance(message.get(key), dict)
            ),
            None
        )

        if nested_key is None:
            break

        nested = message.pop(nested_key)
        message.update(nested)

    return message


def format_sender(value):

    if isinstance(value, dict):

        name = value.get("name") or ""
        address = value.get("address") or value.get("email") or ""

        if name and address:
            return f"{name} <{address}>"

        return str(address or name or "Unknown")

    return str(value or "Unknown")


# ================= HTML PARSER =================

class EmailParser(HTMLParser):

    def __init__(self):

        super().__init__(
            convert_charrefs=True
        )

        self.text_parts = []
        self.links = []
        self.hidden = set()

    def handle_starttag(self, tag, attrs):

        tag = tag.lower()

        if tag in ("script", "style", "head"):
            self.hidden.add(tag)
            return

        if self.hidden:
            return

        attrs = dict(attrs)

        # Extract actual verification button URLs.
        if tag == "a":

            href = attrs.get("href")

            if href:
                self.links.append(href)

        if tag in (
            "br", "p", "div", "li",
            "tr", "h1", "h2", "h3", "section"
        ):
            self.text_parts.append("\n")

    def handle_endtag(self, tag):

        tag = tag.lower()

        if tag in self.hidden:
            self.hidden.discard(tag)
            return

        if not self.hidden and tag in (
            "p", "div", "li", "tr", "section"
        ):
            self.text_parts.append("\n")

    def handle_data(self, data):

        if not self.hidden:
            self.text_parts.append(data)

    def get_text(self):

        text = "".join(self.text_parts)

        text = re.sub(
            r"[ \t]+",
            " ",
            text
        )

        text = re.sub(
            r"\n{3,}",
            "\n\n",
            text
        )

        return text.strip()


# ================= MESSAGE EXTRACTION =================

def string_parts(value):

    if isinstance(value, str):

        return [value] if value.strip() else []

    if isinstance(value, list):

        parts = []

        for item in value:
            parts.extend(string_parts(item))

        return parts

    if isinstance(value, dict):

        parts = []

        for item in value.values():
            parts.extend(string_parts(item))

        return parts

    return []


def extract_message(message):

    plain_parts = []

    for field in (
        "text",
        "textPlain",
        "text_plain",
        "bodyText",
        "body_text",
        "plainText",
        "plain"
    ):

        plain_parts.extend(
            string_parts(message.get(field))
        )

    html_parts = []

    for field in (
        "html",
        "textHtml",
        "text_html",
        "bodyHtml",
        "body_html",
        "htmlBody"
    ):

        html_parts.extend(
            string_parts(message.get(field))
        )

    # Some providers use a generic body field.
    for field in ("body", "content", "message"):

        for part in string_parts(message.get(field)):

            if re.search(
                r"<[a-zA-Z][^>]*>",
                part
            ):
                html_parts.append(part)
            else:
                plain_parts.append(part)

    links = []
    html_texts = []

    # Parse HTML and capture href links.
    for body in dict.fromkeys(html_parts):

        parser = EmailParser()

        try:
            parser.feed(body)
            parser.close()

            links.extend(parser.links)

            text = parser.get_text()

            if text:
                html_texts.append(text)

        except Exception:
            logger.warning("HTML parsing failed")

    # Prefer plain text when available.
    text = "\n\n".join(
        dict.fromkeys(plain_parts)
    ).strip()

    if not text:
        text = "\n\n".join(
            dict.fromkeys(html_texts)
        ).strip()

    # Explicit link fields.
    for field in (
        "verification_link",
        "verificationLink",
        "links",
        "link",
        "url"
    ):

        links.extend(
            string_parts(message.get(field))
        )

    # URLs present directly in text or HTML.
    combined = "\n".join(
        [text]
        + html_parts
        + [str(message.get("subject") or "")]
    )

    links.extend(
        re.findall(
            r'https://[^\s<>"\']+',
            html.unescape(combined),
            flags=re.IGNORECASE
        )
    )

    valid_links = []

    for candidate in links:

        link = html.unescape(
            str(candidate)
        ).strip()

        try:

            parsed = urlparse(link)

            if parsed.scheme.lower() != "https":
                continue

            if not parsed.hostname:
                continue

            if parsed.username or parsed.password:
                continue

            if any(c.isspace() for c in link):
                continue

            if link not in valid_links:
                valid_links.append(link)

        except ValueError:
            continue

    return text, valid_links


# ================= OTP DETECTION =================

def extract_otp(subject, text):

    content = f"{subject}\n{text}"

    # Ignore numbers inside links.
    content = re.sub(
        r"https?://\S+",
        " ",
        content,
        flags=re.IGNORECASE
    )

    patterns = (

        r"(?:OTP|verification code|security code|"
        r"confirmation code|login code|passcode|"
        r"authentication code)"
        r"\s*(?:is)?\s*[:\-]?\s*"
        r"(\d{4,8})(?!\d)",

        r"(?<!\d)(\d{4,8})(?!\d)"
        r"\s*(?:is your|is the)\s*"
        r"(?:OTP|verification code|security code)"
    )

    for pattern in patterns:

        match = re.search(
            pattern,
            content,
            re.IGNORECASE
        )

        if match:
            return match.group(1)

    return None


# ================= LINK CLASSIFICATION =================

def is_verification_link(link):

    keywords = (
        "verify",
        "verification",
        "confirm",
        "activate",
        "activation",
        "validate"
    )

    return any(
        word in link.lower()
        for word in keywords
    )


# ================= PRIVATE DISCORD RESPONSE =================

async def private_response(
    interaction,
    title,
    content,
    filename="message.txt"
):

    content = str(content or "")

    if not content.strip():

        await interaction.response.send_message(
            "No content available.",
            ephemeral=True
        )

        return

    # Long messages are attached as text files.
    if len(content) > 1750:

        attachment = discord.File(
            io.BytesIO(
                content.encode("utf-8")
            ),
            filename=filename
        )

        await interaction.response.send_message(
            f"**{title}**\nFull content attached.",
            file=attachment,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none()
        )

        return

    await interaction.response.send_message(
        f"**{title}**\n\n{content}",
        ephemeral=True,
        suppress_embeds=True,
        allowed_mentions=discord.AllowedMentions.none()
    )


# ================= DISCORD BUTTONS =================

class EmailView(discord.ui.View):

    def __init__(
        self,
        owner_id,
        email,
        message=None
    ):

        super().__init__(
            timeout=BUTTON_TIMEOUT
        )

        self.owner_id = owner_id
        self.email = email
        self.message = message

        self.text = ""
        self.links = []
        self.otp = None
        self.subject = ""
        self.sender = "Unknown"

        if message is not None:

            self.subject = str(
                message.get("subject") or ""
            )

            self.sender = format_sender(
                message.get("from")
                or message.get("sender")
            )

            self.text, self.links = extract_message(
                message
            )

            self.otp = extract_otp(
                self.subject,
                self.text
            )

        self.add_button(
            "Show Email",
            "📧",
            discord.ButtonStyle.primary,
            self.show_email
        )

        if self.otp:

            self.add_button(
                "Show OTP",
                "🔐",
                discord.ButtonStyle.success,
                self.show_otp
            )

        if self.links:

            self.add_button(
                "Show Links",
                "🔗",
                discord.ButtonStyle.secondary,
                self.show_links
            )

        if message is not None:

            self.add_button(
                "Show Text",
                "📝",
                discord.ButtonStyle.secondary,
                self.show_text
            )

    def add_button(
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

    # Only the inbox owner can reveal private data.
    async def interaction_check(self, interaction):

        if interaction.user.id != self.owner_id:

            await interaction.response.send_message(
                "🔒 Only the inbox owner can view this.",
                ephemeral=True
            )

            return False

        return True

    async def show_email(self, interaction):

        await private_response(
            interaction,
            "📧 Your Email",
            self.email,
            "email.txt"
        )

    async def show_otp(self, interaction):

        await interaction.response.send_message(
            f"🔐 Your OTP\n```{self.otp}```",
            ephemeral=True
        )

    async def show_links(self, interaction):

        parts = []

        for index, link in enumerate(self.links, 1):

            label = (
                "Possible verification link"
                if is_verification_link(link)
                else "HTTPS link"
            )

            parts.append(
                f"Link {index} — {label}\n{link}"
            )

        await private_response(
            interaction,
            "🔗 Your Email Links",
            "\n\n".join(parts),
            "email_links.txt"
        )

    async def show_text(self, interaction):

        parts = [
            f"From: {self.sender}",
            f"To: {self.email}",
            f"Subject: {self.subject or 'No subject'}",
            "",
            "Message:",
            self.text or "Email body unavailable."
        ]

        if self.otp:

            parts.extend([
                "",
                f"OTP: {self.otp}"
            ])

        if self.links:

            parts.extend([
                "",
                "Verification / HTTPS Links:"
            ])

            for index, link in enumerate(self.links, 1):

                parts.extend([
                    "",
                    f"Link {index}:",
                    link
                ])

        await private_response(
            interaction,
            "📝 Your Private Email Message",
            "\n".join(parts),
            "email_message.txt"
        )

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

        if not interaction.response.is_done():

            try:

                await interaction.response.send_message(
                    "Button failed. Please try again.",
                    ephemeral=True
                )

            except discord.HTTPException:
                pass


# ================= PROFILE PHOTO =================

def add_profile(embed, inbox):

    embed.set_author(
        name=inbox["username"],
        icon_url=inbox["avatar"]
    )

    embed.set_thumbnail(
        url=inbox["avatar"]
    )

    if inbox["provider"] == "mailtm":

        embed.set_footer(
            text="Mail.tm • Private inbox"
        )

    else:

        embed.set_footer(
            text="TempFastMail • Private inbox"
        )

    embed.timestamp = discord.utils.utcnow()


# ================= PUBLIC CREATE NOTIFICATION =================

async def announce_inbox(interaction, inbox):

    if interaction.channel is None:
        return

    provider_name = (
        "Mail.tm"
        if inbox["provider"] == "mailtm"
        else "TempFastMail"
    )

    embed = discord.Embed(
        title="📩 New Email Created",
        color=discord.Color.blue()
    )

    embed.add_field(
        name="👤 Owner",
        value=f"<@{inbox['owner_id']}>",
        inline=False
    )

    embed.add_field(
        name="📧 Protected Email",
        value=f"`{mask_email(inbox['email'])}`",
        inline=False
    )

    embed.add_field(
        name="🌐 Provider",
        value=provider_name,
        inline=False
    )

    embed.add_field(
        name="📡 Status",
        value="🟢 Waiting for emails",
        inline=False
    )

    add_profile(embed, inbox)

    try:

        await interaction.channel.send(
            embed=embed,
            view=EmailView(
                owner_id=inbox["owner_id"],
                email=inbox["email"]
            )
        )

    except discord.HTTPException as error:

        logger.warning(
            "Public announcement failed: HTTP %s",
            error.status
        )


# ================= /create =================
# TempFastMail

@bot.tree.command(
    name="create",
    description="Create a TempFastMail inbox"
)
async def create_email(interaction: discord.Interaction):

    try:

        await interaction.response.defer(
            ephemeral=True,
            thinking=True
        )

    except discord.HTTPException as error:

        logger.warning(
            "Interaction failed: HTTP %s Code %s",
            error.status,
            error.code
        )

        return

    try:

        data = await api_request(
            "tempfast",
            "POST",
            "/api/email-box"
        )

        if isinstance(data, dict):

            if isinstance(data.get("data"), dict):
                data = data["data"]

        email = data["email"]
        inbox_uuid = str(data["uuid"])

        inbox = {
            "provider": "tempfast",
            "email": email,
            "uuid": inbox_uuid,
            "owner_id": interaction.user.id,
            "channel_id": interaction.channel_id,
            "username": interaction.user.display_name,
            "avatar": str(
                interaction.user.display_avatar.url
            ),
            "seen": set()
        }

        active_inboxes[
            ("tempfast", inbox_uuid)
        ] = inbox

    except Exception as error:

        logger.warning(
            "TempFastMail create failed: %s",
            type(error).__name__
        )

        await interaction.edit_original_response(
            content="❌ TempFastMail inbox creation failed."
        )

        return

    await interaction.edit_original_response(
        content=(
            "✅ Your TempFastMail email:\n"
            f"```{email}```"
        )
    )

    await announce_inbox(interaction, inbox)

    logger.info("TempFastMail inbox created")


# ================= /createlink =================
# Mail.tm

@bot.tree.command(
    name="createlink",
    description="Create a Mail.tm inbox for HTML emails"
)
async def create_link_email(
    interaction: discord.Interaction
):

    try:

        await interaction.response.defer(
            ephemeral=True,
            thinking=True
        )

    except discord.HTTPException as error:

        logger.warning(
            "Interaction failed: HTTP %s Code %s",
            error.status,
            error.code
        )

        return

    try:

        response = await api_request(
            "mailtm",
            "GET",
            "/domains"
        )

        domains = collection(response)

        available = [
            item["domain"]
            for item in domains
            if isinstance(item, dict)
            and item.get("domain")
            and item.get("isActive", True)
            and not item.get("isPrivate", False)
        ]

        if not available:
            raise RuntimeError("No available domains")

        email = (
            "mail"
            + secrets.token_hex(6)
            + "@"
            + secrets.choice(available)
        )

        password = secrets.token_urlsafe(24)

        credentials = {
            "address": email,
            "password": password
        }

        await api_request(
            "mailtm",
            "POST",
            "/accounts",
            data=credentials
        )

        login = await api_request(
            "mailtm",
            "POST",
            "/token",
            data=credentials
        )

        inbox = {
            "provider": "mailtm",
            "email": email,
            "token": login["token"],
            "password": password,
            "owner_id": interaction.user.id,
            "channel_id": interaction.channel_id,
            "username": interaction.user.display_name,
            "avatar": str(
                interaction.user.display_avatar.url
            ),
            "seen": set()
        }

        active_inboxes[
            ("mailtm", email)
        ] = inbox

    except Exception as error:

        logger.warning(
            "Mail.tm create failed: %s",
            type(error).__name__
        )

        await interaction.edit_original_response(
            content="❌ Mail.tm inbox creation failed."
        )

        return

    await interaction.edit_original_response(
        content=(
            "✅ Your Mail.tm email:\n"
            f"```{email}```\n"
            "Provider: https://mail.tm/"
        ),
        suppress_embeds=True
    )

    await announce_inbox(interaction, inbox)

    logger.info("Mail.tm inbox created")


# ================= MAIL.TM TOKEN REFRESH =================

async def mailtm_get(inbox, path):

    try:

        return await api_request(
            "mailtm",
            "GET",
            path,
            token=inbox["token"]
        )

    except aiohttp.ClientResponseError as error:

        if error.status != 401:
            raise

    # Refresh an expired token.
    login = await api_request(
        "mailtm",
        "POST",
        "/token",
        data={
            "address": inbox["email"],
            "password": inbox["password"]
        }
    )

    inbox["token"] = login["token"]

    return await api_request(
        "mailtm",
        "GET",
        path,
        token=inbox["token"]
    )


# ================= TEMPFASTMAIL MESSAGES =================

async def tempfast_messages(inbox):

    inbox_id = quote(
        inbox["uuid"],
        safe=""
    )

    response = await api_request(
        "tempfast",
        "GET",
        f"/api/email-box/{inbox_id}/emails"
    )

    return collection(response)


async def tempfast_message(inbox, message_id):

    inbox_id = quote(
        inbox["uuid"],
        safe=""
    )

    mail_id = quote(
        str(message_id),
        safe=""
    )

    response = await api_request(
        "tempfast",
        "GET",
        f"/api/email-box/{inbox_id}/email/{mail_id}"
    )

    return unwrap_message(response)


# ================= MAIL.TM MESSAGES =================

async def mailtm_messages(inbox):

    results = []
    page = 1

    while True:

        response = await mailtm_get(
            inbox,
            f"/messages?page={page}"
        )

        results.extend(
            collection(response)
        )

        if not isinstance(response, dict):
            break

        view = (
            response.get("hydra:view")
            or response.get("view")
            or {}
        )

        if not isinstance(view, dict):
            break

        next_page = (
            view.get("hydra:next")
            or view.get("next")
        )

        if not next_page:
            break

        page += 1

    return results


async def mailtm_message(inbox, message_id):

    mail_id = quote(
        str(message_id),
        safe=""
    )

    # Full message contains text and HTML.
    return await mailtm_get(
        inbox,
        f"/messages/{mail_id}"
    )


# ================= SEND DISCORD NOTIFICATION =================

async def notify_discord(inbox, message):

    view = EmailView(
        owner_id=inbox["owner_id"],
        email=inbox["email"],
        message=message
    )

    otp = view.otp
    links = view.links

    if otp and links:

        title = "🔐 OTP & Links Received"
        color = discord.Color.green()

    elif otp:

        title = "🔐 New OTP Received"
        color = discord.Color.green()

    elif links:

        title = "🔗 Email Links Received"
        color = discord.Color.blue()

    else:

        title = "📨 New Email Received"
        color = discord.Color.orange()

    embed = discord.Embed(
        title=title,
        color=color
    )

    embed.add_field(
        name="👤 Owner",
        value=f"<@{inbox['owner_id']}>",
        inline=False
    )

    embed.add_field(
        name="📧 Protected Email",
        value=f"`{mask_email(inbox['email'])}`",
        inline=False
    )

    embed.add_field(
        name="🌐 Provider",
        value=(
            "Mail.tm"
            if inbox["provider"] == "mailtm"
            else "TempFastMail"
        ),
        inline=False
    )

    if otp:

        embed.add_field(
            name="🔐 Protected OTP",
            value=f"`{mask_otp(otp)}`",
            inline=False
        )

    if links:

        verification_count = sum(
            is_verification_link(link)
            for link in links
        )

        embed.add_field(
            name="🔗 Links Detected",
            value=(
                f"{len(links)} HTTPS link(s)\n"
                f"{verification_count} possible "
                "verification link(s)"
            ),
            inline=False
        )

    embed.add_field(
        name="📝 Message",
        value="Press **Show Text** to read your email.",
        inline=False
    )

    add_profile(embed, inbox)

    channel = bot.get_channel(
        inbox["channel_id"]
    )

    if channel is None:

        channel = await bot.fetch_channel(
            inbox["channel_id"]
        )

    await channel.send(
        embed=embed,
        view=view,
        allowed_mentions=discord.AllowedMentions.none()
    )

    logger.info(
        "Notification sent | Provider: %s | "
        "Text: %s | Links: %s | OTP: %s",
        inbox["provider"],
        bool(view.text),
        len(links),
        bool(otp)
    )


# ================= CHECK SINGLE INBOX =================

async def check_single_inbox(inbox):

    provider = inbox["provider"]

    if provider == "mailtm":

        messages = await mailtm_messages(inbox)

    else:

        messages = await tempfast_messages(inbox)

    for summary in messages:

        if not isinstance(summary, dict):
            continue

        message_id = (
            summary.get("id")
            if provider == "mailtm"
            else summary.get("uuid")
            or summary.get("id")
        )

        if not message_id:
            continue

        message_id = str(message_id)

        if message_id in inbox["seen"]:
            continue

        try:

            # Always fetch the full message.
            if provider == "mailtm":

                message = await mailtm_message(
                    inbox,
                    message_id
                )

            else:

                message = await tempfast_message(
                    inbox,
                    message_id
                )

            if not isinstance(message, dict):
                continue

            message = {
                **summary,
                **message
            }

            await notify_discord(
                inbox,
                message
            )

            # Mark seen only after Discord delivery.
            inbox["seen"].add(message_id)

        except Exception as error:

            logger.warning(
                "Message processing failed | "
                "Provider: %s | Error: %s",
                provider,
                type(error).__name__
            )


# ================= AUTOMATIC POLLING =================

@tasks.loop(seconds=CHECK_INTERVAL)
async def check_inboxes():

    for inbox in list(
        active_inboxes.values()
    ):

        try:

            await check_single_inbox(inbox)

        except aiohttp.ClientResponseError as error:

            logger.warning(
                "Inbox API error | Provider: %s | HTTP: %s",
                inbox["provider"],
                error.status
            )

        except asyncio.TimeoutError:

            logger.warning("Inbox API timeout")

        except Exception as error:

            logger.warning(
                "Inbox check failed | Provider: %s | Error: %s",
                inbox["provider"],
                type(error).__name__
            )


@check_inboxes.before_loop
async def before_check():

    await bot.wait_until_ready()


# ================= /ping =================

@bot.tree.command(
    name="ping",
    description="Test Discord bot connection"
)
async def ping(interaction: discord.Interaction):

    try:

        await interaction.response.send_message(
            f"🏓 Gateway latency: "
            f"{bot.latency * 1000:.0f} ms",
            ephemeral=True
        )

    except discord.HTTPException as error:

        logger.warning(
            "Ping failed: HTTP %s Code %s",
            error.status,
            error.code
        )


# ================= BOT READY =================

@bot.event
async def on_ready():

    logger.info(
        "Logged in as %s",
        bot.user
    )

    logger.info("BOT IS READY")
    logger.info("TempFastMail enabled")
    logger.info("Mail.tm enabled")
    logger.info("OTP detection enabled")
    logger.info("HTML link detection enabled")
    logger.info("Owner-only buttons enabled")


# ================= START =================

if __name__ == "__main__":

    if not TOKEN:

        raise RuntimeError(
            "DISCORD_TOKEN missing in Railway Variables"
        )

    bot.run(TOKEN)
