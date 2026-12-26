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
BUTTON_TIMEOUT = 3600
REQUEST_TIMEOUT = 20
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

        except discord.HTTPException:
            logger.exception("Command sync failed")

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


# ================= PRIVACY =================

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


# ================= API =================

async def api_request(method, path):

    async with bot.http_session.request(
        method,
        API + path
    ) as response:

        response.raise_for_status()

        return await response.json()


# ================= HTML PARSER =================

class EmailParser(HTMLParser):

    def __init__(self):

        super().__init__(convert_charrefs=True)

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

        attrs = dict(attrs)

        # Verification buttons usually use <a href="...">
        if tag == "a":

            url = attrs.get("href")

            if url:
                self.links.append(url)

        if tag in (
            "br", "p", "div", "li",
            "tr", "h1", "h2", "h3"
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

        if tag in ("p", "div", "li", "tr"):
            self.text_parts.append("\n")

    def handle_data(self, data):

        if not self.hidden_depth:
            self.text_parts.append(data)

    def get_text(self):

        return "".join(self.text_parts).strip()


# ================= CONTENT FIELDS =================

BODY_FIELDS = (
    "text",
    "html",
    "body",
    "content",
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
    "plain",
    "message"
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


def get_body_parts(message):

    parts = []

    for field in BODY_FIELDS:

        parts.extend(
            collect_strings(message.get(field))
        )

    return list(dict.fromkeys(parts))


# ================= EXTRACT TEXT =================

def extract_text(message):

    parts = []

    for body in get_body_parts(message):

        parser = EmailParser()

        try:

            parser.feed(body)
            parser.close()

            text = parser.get_text()

        except Exception:

            text = body

        text = html.unescape(text)

        text = re.sub(
            r"[\u200b\u200c\u200d\ufeff]",
            "",
            text
        )

        text = re.sub(
            r"[ \t]+",
            " ",
            text
        )

        text = re.sub(
            r"\n{3,}",
            "\n\n",
            text
        ).strip()

        if text and text not in parts:
            parts.append(text)

    return "\n\n".join(parts)


# ================= EXTRACT HTTPS LINKS =================

def extract_https_links(message):

    candidates = []

    parts = get_body_parts(message)

    # Also support explicit API link fields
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

    subject = message.get("subject")

    if isinstance(subject, str):
        parts.append(subject)

    for body in parts:

        parser = EmailParser()

        try:

            parser.feed(body)
            parser.close()

            candidates.extend(parser.links)

        except Exception:
            pass

        # Plain text URLs
        candidates.extend(
            re.findall(
                r'https://[^\s<>"\']+',
                html.unescape(body),
                flags=re.IGNORECASE
            )
        )

    links = []

    for candidate in candidates:

        url = html.unescape(
            str(candidate)
        ).strip()

        try:

            parsed = urlparse(url)

            if parsed.scheme.lower() != "https":
                continue

            if not parsed.hostname:
                continue

            if parsed.username or parsed.password:
                continue

            if any(char.isspace() for char in url):
                continue

            if url not in links:
                links.append(url)

        except ValueError:
            continue

    return links


# ================= VERIFICATION LINK =================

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

def extract_otp(message):

    subject = str(
        message.get("subject") or ""
    )

    text = extract_text(message)

    content = subject + "\n" + text

    # Avoid matching digits inside URLs
    content = re.sub(
        r'https?://\S+',
        " ",
        content
    )

    content = html.unescape(content)

    pattern = (
        r"(?:OTP|verification code|security code|"
        r"confirmation code|login code|passcode|"
        r"authentication code|one.time password)"
        r"\s*(?:is)?\s*[:\-]?\s*"
        r"(\d{4,8})(?!\d)"
    )

    match = re.search(
        pattern,
        content,
        re.IGNORECASE
    )

    if match:
        return match.group(1)

    # Six-digit fallback
    match = re.search(
        r"(?<!\d)\d{6}(?!\d)",
        content
    )

    if match:
        return match.group(0)

    return None


# ================= PRIVATE RESPONSE =================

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

    # Long messages are attached as TXT
    if len(content) > 1700:

        file = discord.File(
            io.BytesIO(
                content.encode("utf-8")
            ),
            filename=filename
        )

        await interaction.response.send_message(
            f"**{title}**\n"
            "Full content is attached.",
            file=file,
            ephemeral=True
        )

        return

    # Prevent broken Markdown code blocks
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

        if self.text or self.subject or self.links:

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

    # Owner verification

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

    # Show email

    async def show_email(self, interaction):

        await send_private_text(
            interaction,
            "📧 Your Email",
            self.email,
            "email.txt"
        )

    # Show OTP

    async def show_otp(self, interaction):

        await send_private_text(
            interaction,
            "🔐 Your OTP",
            self.otp,
            "otp.txt"
        )

    # Show links

    async def show_links(self, interaction):

        parts = []

        for index, url in enumerate(
            self.links,
            start=1
        ):

            if is_verification_link(url):

                label = "Possible Verification Link"

            else:

                label = "HTTPS Link"

            parts.append(
                f"Link {index} - {label}\n{url}"
            )

        await send_private_text(
            interaction,
            "🔗 Your Email Links",
            "\n\n".join(parts),
            "email_links.txt"
        )

    # Show complete text + links

    async def show_text(self, interaction):

        parts = [
            f"From: {self.sender or 'Unknown'}",
            f"Subject: {self.subject or 'No subject'}",
            "",
            "Message:",
            self.text or "No text content"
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

            for index, url in enumerate(
                self.links,
                start=1
            ):

                parts.extend([
                    "",
                    f"Link {index}:",
                    url
                ])

        await send_private_text(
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


# ================= PROFILE =================

def add_profile(embed, inbox):

    embed.set_author(
        name=inbox["username"],
        icon_url=inbox["avatar_url"]
    )

    embed.set_thumbnail(
        url=inbox["avatar_url"]
    )

    embed.timestamp = discord.utils.utcnow()


# ================= CREATE EMAIL =================

@bot.tree.command(
    name="create",
    description="Create a private temporary email"
)
async def create_email(
    interaction: discord.Interaction
):

    try:

        await interaction.response.defer(
            ephemeral=True,
            thinking=True
        )

    except discord.NotFound:

        logger.warning("Interaction expired")
        return

    except discord.HTTPException:

        logger.warning("Interaction defer failed")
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

        email_address = data.get("email")
        inbox_uuid = data.get("uuid")

        if not email_address or not inbox_uuid:
            raise ValueError("Missing email or UUID")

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

        await interaction.followup.send(
            f"✅ Your temporary email:\n"
            f"```{email_address}```",
            ephemeral=True
        )

        # Public masked notification

        embed = discord.Embed(
            title="📩 New Email Created",
            color=discord.Color.blue()
        )

        embed.add_field(
            name="👤 Owner",
            value=interaction.user.mention,
            inline=False
        )

        embed.add_field(
            name="📧 Protected Email",
            value=f"`{mask_email(email_address)}`",
            inline=False
        )

        embed.add_field(
            name="📡 Status",
            value="🟢 Waiting for emails",
            inline=False
        )

        add_profile(embed, inbox)

        view = EmailView(
            owner_id=interaction.user.id,
            email=email_address
        )

        if interaction.channel:

            await interaction.channel.send(
                embed=embed,
                view=view
            )

        logger.info("Inbox created successfully")

    except Exception as error:

        logger.error(
            "Create failed: %s",
            type(error).__name__
        )

        try:

            await interaction.followup.send(
                "❌ Could not complete email creation. "
                "Check Railway logs.",
                ephemeral=True
            )

        except discord.HTTPException:
            pass


# ================= NORMALIZE API RESPONSE =================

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


def normalize_email(data):

    if not isinstance(data, dict):
        return None

    message = dict(data)

    for _ in range(6):

        nested = None

        for key in ("data", "email", "message"):

            if isinstance(
                message.get(key),
                dict
            ):

                nested = key
                break

        if nested is None:
            break

        value = message.pop(nested)

        message.update(value)

    return message


# ================= CHECK INBOX =================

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

        messages = normalize_messages(response)

        if messages is None:

            logger.warning(
                "Unexpected inbox response"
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
                continue

            mail_uuid = str(mail_uuid)

            if mail_uuid in inbox["seen"]:
                continue

            try:

                safe_mail_uuid = quote(
                    mail_uuid,
                    safe=""
                )

                # Fetch full message

                response = await api_request(
                    "GET",
                    f"/api/email-box/{safe_uuid}/"
                    f"email/{safe_mail_uuid}"
                )

                message = normalize_email(response)

                if message is None:
                    continue

                message = {
                    **mail,
                    **message
                }

                # Extract all available content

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

                logger.info(
                    "Email received | OTP: %s | "
                    "Links: %s | Text: %s",
                    bool(otp),
                    len(links),
                    bool(text)
                )

                channel = bot.get_channel(
                    inbox["channel_id"]
                )

                if channel is None:

                    channel = await bot.fetch_channel(
                        inbox["channel_id"]
                    )

                # Select notification title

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
                    value=(
                        f"`{mask_email(inbox['email'])}`"
                    ),
                    inline=False
                )

                # Public masked OTP

                if otp:

                    embed.add_field(
                        name="🔐 Protected OTP",
                        value=f"`{mask_otp(otp)}`",
                        inline=False
                    )

                # Link information

                if links:

                    verification_count = sum(
                        is_verification_link(url)
                        for url in links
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

                # Text information

                if text or subject or links:

                    embed.add_field(
                        name="📝 Message",
                        value=(
                            "Press **Show Text** to view "
                            "the message and links."
                        ),
                        inline=False
                    )

                add_profile(embed, inbox)

                # Pass complete message to buttons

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

                # Mark seen after successful delivery

                inbox["seen"].add(mail_uuid)

                logger.info(
                    "Discord notification sent"
                )

            except Exception as error:

                logger.error(
                    "Message processing failed: %s",
                    type(error).__name__
                )

    except aiohttp.ClientResponseError as error:

        logger.warning(
            "Inbox API HTTP error: %s",
            error.status
        )

    except asyncio.TimeoutError:

        logger.warning(
            "Inbox API timeout"
        )

    except Exception as error:

        logger.error(
            "Inbox check failed: %s",
            type(error).__name__
        )


# ================= AUTO MONITORING =================

@tasks.loop(seconds=CHECK_INTERVAL)
async def check_inboxes():

    if not active_inboxes:
        return

    semaphore = asyncio.Semaphore(
        MAX_CONCURRENT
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


@check_inboxes.before_loop
async def before_check():

    await bot.wait_until_ready()


# ================= READY =================

@bot.event
async def on_ready():

    logger.info(
        "Logged in as %s",
        bot.user
    )

    logger.info("BOT IS READY!")
    logger.info("OTP detection enabled")
    logger.info("HTTPS link detection enabled")
    logger.info("Show Text enabled")
    logger.info("Owner-only access enabled")


# ================= START =================

if __name__ == "__main__":

    if not TOKEN:

        raise RuntimeError(
            "DISCORD_TOKEN missing in Railway Variables"
        )

    bot.run(TOKEN)
