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


# ================= CONFIGURATION =================

TOKEN = os.getenv("DISCORD_TOKEN")
API = "https://tempfastmail.com"

CHECK_INTERVAL = 10
REQUEST_TIMEOUT = 20
BUTTON_TIMEOUT = 3600
MAX_CONCURRENT = 5

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

logger = logging.getLogger("EmailBot")
active_inboxes = {}


# ================= BOT =================

class MailBot(commands.Bot):

    async def setup_hook(self):
        self.http_session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(
                total=REQUEST_TIMEOUT
            )
        )

        try:
            await self.tree.sync()
            logger.info("Slash commands synced")
        except discord.HTTPException as error:
            logger.warning(
                "Command sync failed: HTTP %s",
                error.status
            )

        check_inboxes.start()

    async def close(self):
        if check_inboxes.is_running():
            check_inboxes.cancel()

        session = getattr(self, "http_session", None)

        if session and not session.closed:
            await session.close()

        await super().close()


bot = MailBot(
    command_prefix="!",
    intents=discord.Intents.default(),
    allowed_mentions=discord.AllowedMentions.none()
)


@bot.event
async def on_ready():
    logger.info("Logged in as %s", bot.user)
    logger.info("BOT IS READY")


# ================= PRIVACY =================

def mask_email(email):
    email = str(email)

    if len(email) <= 6:
        return "*" * len(email)

    return email[:3] + "*" * (len(email) - 6) + email[-3:]


def mask_otp(otp):
    otp = str(otp)

    if len(otp) <= 2:
        return "*" * len(otp)

    return otp[0] + "*" * (len(otp) - 2) + otp[-1]


# ================= API =================

async def api_request(method, path):
    async with bot.http_session.request(
        method,
        API + path
    ) as response:
        response.raise_for_status()
        return await response.json()


# ================= SAFE DEBUGGING =================

def debug_structure(data, path="response", depth=0):
    """Log field types and lengths without email contents."""

    if depth > 5:
        return

    if isinstance(data, dict):
        for key, value in data.items():
            # Avoid logging arbitrary keys containing user data.
            safe_key = (
                key if isinstance(key, str)
                and re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,60}", key)
                else "unknown"
            )

            debug_structure(
                value,
                f"{path}.{safe_key}",
                depth + 1
            )

    elif isinstance(data, list):
        logger.info(
            "FIELD: %s | Items: %s",
            path,
            len(data)
        )

        for item in data[:3]:
            debug_structure(
                item,
                f"{path}[]",
                depth + 1
            )

    elif isinstance(data, str):
        logger.info(
            "FIELD: %s | Length: %s | HTTPS: %s",
            path,
            len(data),
            "https://" in data.lower()
        )

    else:
        logger.info(
            "FIELD: %s | Type: %s",
            path,
            type(data).__name__
        )


# ================= NORMALIZE API =================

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
            result = normalize_messages(
                data.get(key),
                depth + 1
            )

            if result is not None:
                return result

    return None


def normalize_email(data):
    if not isinstance(data, dict):
        return None

    message = dict(data)

    for _ in range(6):
        nested_key = next(
            (
                key for key in ("data", "email", "message")
                if isinstance(message.get(key), dict)
            ),
            None
        )

        if nested_key is None:
            break

        nested = message.pop(nested_key)
        message.update(nested)

    return message


# ================= HTML PARSER =================

class EmailParser(HTMLParser):

    def __init__(self):
        super().__init__(convert_charrefs=True)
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

        if tag == "a":
            href = attrs.get("href")

            if href:
                self.links.append(href)

        if tag in (
            "br", "p", "div", "li", "tr",
            "h1", "h2", "h3", "h4", "section"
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


# ================= EMAIL BODY =================

BODY_FIELDS = (
    "text",
    "html",
    "body",
    "content",
    "textPlain",
    "textHtml",
    "text_plain",
    "text_html",
    "bodyText",
    "bodyHtml",
    "body_text",
    "body_html",
    "plainText",
    "htmlBody",
    "textBody",
    "plain",
    "message"
)


def collect_strings(value, depth=0):
    if depth > 6:
        return []

    if isinstance(value, str):
        return [value] if value.strip() else []

    if isinstance(value, dict):
        result = []

        for item in value.values():
            result.extend(
                collect_strings(item, depth + 1)
            )

        return result

    if isinstance(value, list):
        result = []

        for item in value:
            result.extend(
                collect_strings(item, depth + 1)
            )

        return result

    return []


def get_body_parts(message):
    parts = []

    for field in BODY_FIELDS:
        parts.extend(
            collect_strings(message.get(field))
        )

    return list(dict.fromkeys(parts))


def extract_text(message):
    texts = []

    for body in get_body_parts(message):
        parser = EmailParser()

        try:
            parser.feed(body)
            parser.close()
            text = parser.get_text()
        except Exception:
            text = body

        text = re.sub(
            r"[\u200b\u200c\u200d\ufeff]",
            "",
            text
        ).strip()

        if text and text not in texts:
            texts.append(text)

    return "\n\n".join(texts)


# ================= HTTPS LINKS =================

def extract_https_links(message):
    candidates = []
    parts = get_body_parts(message)

    subject = message.get("subject")

    if isinstance(subject, str):
        parts.append(subject)

    for field in (
        "verification_link",
        "verificationLink",
        "links",
        "link",
        "url"
    ):
        candidates.extend(
            collect_strings(message.get(field))
        )

    for body in parts:
        parser = EmailParser()

        try:
            parser.feed(body)
            parser.close()
            candidates.extend(parser.links)
        except Exception:
            pass

        candidates.extend(
            re.findall(
                r'https://[^\s<>"\']+',
                html.unescape(body),
                flags=re.IGNORECASE
            )
        )

    links = []

    for candidate in candidates:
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

            if any(char.isspace() for char in link):
                continue

            if link not in links:
                links.append(link)

        except ValueError:
            continue

    return links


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
        word in url.lower()
        for word in keywords
    )


# ================= OTP DETECTION =================

def extract_otp(message, text):
    subject = str(message.get("subject") or "")
    content = subject + "\n" + text

    # Avoid treating URL tokens as OTP codes.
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
        r"\s*(?:is)?\s*[:\-]?\s*(\d{4,8})(?!\d)",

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


# ================= SENDER =================

def format_sender(value):
    if isinstance(value, dict):
        name = value.get("name") or ""
        address = (
            value.get("address")
            or value.get("email")
            or ""
        )

        if name and address:
            return f"{name} <{address}>"

        return str(address or name or "Unknown")

    return str(value or "Unknown")


# ================= PRIVATE RESPONSE =================

async def send_private_text(
    interaction,
    title,
    content,
    filename,
    clickable=False
):
    content = str(content or "")

    if not content.strip():
        await interaction.response.send_message(
            "No content available.",
            ephemeral=True
        )
        return

    if len(content) > 1700:
        attachment = discord.File(
            io.BytesIO(content.encode("utf-8")),
            filename=filename
        )

        await interaction.response.send_message(
            f"**{title}**\nFull content is attached.",
            file=attachment,
            ephemeral=True
        )
        return

    if clickable:
        await interaction.response.send_message(
            f"**{title}**\n\n{content}",
            ephemeral=True,
            suppress_embeds=True,
            allowed_mentions=discord.AllowedMentions.none()
        )
        return

    safe_content = content.replace(
        "```",
        "`\u200b``"
    )

    await interaction.response.send_message(
        f"**{title}**\n```{safe_content}```",
        ephemeral=True,
        suppress_embeds=True
    )


# ================= DISCORD BUTTONS =================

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
        super().__init__(timeout=BUTTON_TIMEOUT)

        self.owner_id = owner_id
        self.email = email
        self.otp = otp
        self.links = links or []
        self.text = text or ""
        self.subject = subject or ""
        self.sender = sender or "Unknown"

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

        self.add_button(
            "Show Text",
            "📝",
            discord.ButtonStyle.secondary,
            self.show_text
        )

    def add_button(self, label, emoji, style, callback):
        button = discord.ui.Button(
            label=label,
            emoji=emoji,
            style=style
        )

        button.callback = callback
        self.add_item(button)

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "🔒 Only the inbox owner can view this.",
                ephemeral=True
            )
            return False

        return True

    async def show_email(self, interaction):
        await send_private_text(
            interaction,
            "📧 Your Email",
            self.email,
            "email.txt"
        )

    async def show_otp(self, interaction):
        await send_private_text(
            interaction,
            "🔐 Your OTP",
            self.otp,
            "otp.txt"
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

        await send_private_text(
            interaction,
            "🔗 Your Email Links",
            "\n\n".join(parts),
            "email_links.txt",
            clickable=True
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

        elif not self.text:
            parts.extend([
                "",
                "The API returned no detectable body or link."
            ])

        await send_private_text(
            interaction,
            "📝 Your Private Email Message",
            "\n".join(parts),
            "email_message.txt",
            clickable=True
        )

    async def on_error(self, interaction, error, item):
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


# ================= USER PROFILE =================

def add_profile(embed, inbox):
    embed.set_author(
        name=inbox["username"],
        icon_url=inbox["avatar_url"]
    )

    embed.set_thumbnail(
        url=inbox["avatar_url"]
    )

    embed.timestamp = discord.utils.utcnow()


# ================= CREATE COMMAND =================

@bot.tree.command(
    name="create",
    description="Create a temporary email inbox"
)
async def create_email(interaction: discord.Interaction):
    try:
        await interaction.response.defer(
            ephemeral=True,
            thinking=True
        )
    except discord.HTTPException as error:
        logger.warning(
            "Interaction failed: HTTP %s | Code %s",
            error.status,
            error.code
        )
        return

    try:
        data = await api_request(
            "POST",
            "/api/email-box"
        )

        if isinstance(data, dict):
            if isinstance(data.get("data"), dict):
                data = data["data"]

        if not isinstance(data, dict):
            raise ValueError("Invalid API response")

        email = data.get("email")
        inbox_uuid = data.get("uuid")

        if not email or not inbox_uuid:
            raise ValueError("Missing email or UUID")

        inbox = {
            "email": str(email),
            "channel_id": interaction.channel_id,
            "user_id": interaction.user.id,
            "username": interaction.user.display_name,
            "avatar_url": str(
                interaction.user.display_avatar.url
            ),
            "seen": set()
        }

        active_inboxes[str(inbox_uuid)] = inbox

        await interaction.edit_original_response(
            content=f"✅ Your temporary email:\n```{email}```"
        )

    except Exception as error:
        logger.warning(
            "Create failed: %s",
            type(error).__name__
        )

        try:
            await interaction.edit_original_response(
                content="❌ Email creation failed. Check Railway logs."
            )
        except discord.HTTPException:
            pass

        return

    if interaction.channel:
        embed = discord.Embed(
            title="📩 New Email Created",
            color=discord.Color.blue()
        )

        embed.add_field(
            name="👤 Owner",
            value=f"<@{inbox['user_id']}>",
            inline=False
        )

        embed.add_field(
            name="📧 Protected Email",
            value=f"`{mask_email(email)}`",
            inline=False
        )

        embed.add_field(
            name="📡 Status",
            value="Waiting for messages",
            inline=False
        )

        add_profile(embed, inbox)

        try:
            await interaction.channel.send(
                embed=embed,
                view=EmailView(
                    owner_id=inbox["user_id"],
                    email=inbox["email"]
                )
            )
        except discord.HTTPException as error:
            logger.warning(
                "Public notification failed: HTTP %s",
                error.status
            )

    logger.info("Inbox created successfully")


# ================= PING COMMAND =================

@bot.tree.command(
    name="ping",
    description="Check bot connection"
)
async def ping(interaction: discord.Interaction):
    try:
        await interaction.response.send_message(
            f"🏓 Gateway latency: {bot.latency * 1000:.0f} ms",
            ephemeral=True
        )
    except discord.HTTPException as error:
        logger.warning(
            "Ping failed: HTTP %s | Code %s",
            error.status,
            error.code
        )


# ================= CHECK SINGLE INBOX =================

async def check_single_inbox(inbox_uuid, inbox):
    try:
        safe_uuid = quote(
            str(inbox_uuid),
            safe=""
        )

        response = await api_request(
            "GET",
            f"/api/email-box/{safe_uuid}/emails"
        )

        messages = normalize_messages(response)

        if messages is None:
            logger.warning("Unexpected inbox response")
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
                continue

            mail_uuid = str(mail_uuid)

            if mail_uuid in inbox["seen"]:
                continue

            try:
                safe_mail_uuid = quote(
                    mail_uuid,
                    safe=""
                )

                # IMPORTANT: Fetch the full email.
                response = await api_request(
                    "GET",
                    f"/api/email-box/{safe_uuid}/"
                    f"email/{safe_mail_uuid}"
                )

                # Debug only structure, never body or tokens.
                debug_structure(response)

                message = normalize_email(response)

                if message is None:
                    logger.warning("Invalid email response")
                    continue

                message = {
                    **mail,
                    **message
                }

                text = extract_text(message)
                links = extract_https_links(message)
                otp = extract_otp(message, text)

                subject = str(
                    message.get("subject") or ""
                )

                sender = format_sender(
                    message.get("from")
                    or message.get("sender")
                )

                logger.info(
                    "Email received | HTML: %s | "
                    "Text: %s | Links: %s | OTP: %s",
                    bool(message.get("html")),
                    bool(text),
                    len(links),
                    bool(otp)
                )

                if not text and not links:
                    logger.warning(
                        "No body or links returned by API. "
                        "Check FIELD logs."
                    )

                channel = bot.get_channel(
                    inbox["channel_id"]
                )

                if channel is None:
                    channel = await bot.fetch_channel(
                        inbox["channel_id"]
                    )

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
                    value=f"<@{inbox['user_id']}>",
                    inline=False
                )

                embed.add_field(
                    name="📧 Protected Email",
                    value=f"`{mask_email(inbox['email'])}`",
                    inline=False
                )

                if otp:
                    embed.add_field(
                        name="🔐 Protected OTP",
                        value=f"`{mask_otp(otp)}`",
                        inline=False
                    )

                if links:
                    embed.add_field(
                        name="🔗 Links",
                        value=f"{len(links)} link(s) detected",
                        inline=False
                    )

                embed.add_field(
                    name="📝 Message",
                    value="Press **Show Text** to view the private message.",
                    inline=False
                )

                add_profile(embed, inbox)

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
                    view=view,
                    allowed_mentions=discord.AllowedMentions.none()
                )

                inbox["seen"].add(mail_uuid)
                logger.info("Discord notification sent")

            except Exception as error:
                logger.warning(
                    "Message processing failed: %s",
                    type(error).__name__
                )

    except aiohttp.ClientResponseError as error:
        logger.warning(
            "Inbox API HTTP error: %s",
            error.status
        )

    except asyncio.TimeoutError:
        logger.warning("Inbox API timeout")

    except Exception as error:
        logger.warning(
            "Inbox check failed: %s",
            type(error).__name__
        )


# ================= POLLING =================

@tasks.loop(seconds=CHECK_INTERVAL)
async def check_inboxes():
    if not active_inboxes:
        return

    semaphore = asyncio.Semaphore(MAX_CONCURRENT)

    async def limited_check(uuid, inbox):
        async with semaphore:
            await check_single_inbox(uuid, inbox)

    await asyncio.gather(
        *[
            limited_check(uuid, inbox)
            for uuid, inbox in list(active_inboxes.items())
        ]
    )


@check_inboxes.before_loop
async def before_check():
    await bot.wait_until_ready()


# ================= START =================

if __name__ == "__main__":
    if not TOKEN:
        raise RuntimeError(
            "DISCORD_TOKEN missing in Railway Variables"
        )

    bot.run(TOKEN)
