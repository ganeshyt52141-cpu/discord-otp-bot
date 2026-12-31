import os
import re
import io
import html
import time
import json
import hashlib
import quopri
import asyncio
import logging
import sqlite3
from html.parser import HTMLParser
from urllib.parse import quote, urlsplit

import aiohttp
import discord
from discord.ext import commands, tasks

TOKEN = os.getenv("DISCORD_TOKEN")
TEMPMAIL_API_KEY = os.getenv("TEMPMAIL_API_KEY")
TEMPFAST_API = "https://tempfastmail.com"
TEMPMAIL_API = "https://api.tempmail.lol/v3"
CHECK_INTERVAL = 10
BUTTON_TIMEOUT = None
REQUEST_TIMEOUT = 25
TRIAL_SECONDS = 10 * 60
QUICK_MAILS_ID = int(os.getenv("QUICK_MAILS_ID") or 0)
TICKET_GUILD_ID = int(os.getenv("TICKET_GUILD_ID") or 1587747988954943595)
TICKET_PANEL_CHANNEL_ID = int(os.getenv("TICKET_PANEL_CHANNEL_ID") or 1587759599321354281)
TICKET_STAFF_ROLE_ID = int(os.getenv("TICKET_STAFF_ROLE_ID") or 0)
DATA_DIR = os.getenv("RAILWAY_VOLUME_MOUNT_PATH", "/data")
ACCESS_DB = os.path.join(DATA_DIR, "access.sqlite3")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
logger = logging.getLogger("TeamEmails")

active_inboxes = {}
create_lock = asyncio.Lock()
ticket_lock = asyncio.Lock()


def access_db():
    # The Railway volume keeps trial and manual access across deployments.
    os.makedirs(DATA_DIR, exist_ok=True)
    db = sqlite3.connect(ACCESS_DB, timeout=10)
    db.execute("""CREATE TABLE IF NOT EXISTS mail_access (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        trial_started REAL, access_until REAL, unlimited INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id)
    )""")
    return db


def access_row(guild_id, user_id):
    with access_db() as db:
        return db.execute(
            "SELECT trial_started, access_until, unlimited FROM mail_access WHERE guild_id=? AND user_id=?",
            (guild_id, user_id)
        ).fetchone()


def access_status(guild_id, user_id, now=None):
    now = time.time() if now is None else now
    row = access_row(guild_id, user_id)
    if row and row[2]:
        return "unlimited", None
    if row and row[1] and row[1] > now:
        return "granted", row[1]
    if not row or row[0] is None:
        return "new", None
    if row[0] + TRIAL_SECONDS > now:
        return "trial", row[0] + TRIAL_SECONDS
    return "locked", None


def start_trial(guild_id, user_id, now=None):
    now = time.time() if now is None else now
    with access_db() as db:
        db.execute("""INSERT INTO mail_access (guild_id, user_id, trial_started)
            VALUES (?, ?, ?) ON CONFLICT(guild_id, user_id) DO UPDATE SET
            trial_started=COALESCE(mail_access.trial_started, excluded.trial_started)""",
                   (guild_id, user_id, now))


def grant_access(guild_id, user_id, *, until=None, unlimited=False):
    with access_db() as db:
        db.execute("""INSERT INTO mail_access (guild_id, user_id, access_until, unlimited)
            VALUES (?, ?, ?, ?) ON CONFLICT(guild_id, user_id) DO UPDATE SET
            access_until=excluded.access_until, unlimited=excluded.unlimited""",
                   (guild_id, user_id, until, int(unlimited)))


def owner_command(interaction):
    return (interaction.guild is not None and interaction.guild_id == QUICK_MAILS_ID
            and interaction.guild.owner_id == interaction.user.id)



def ticket_db():
    db = access_db()
    db.execute("""CREATE TABLE IF NOT EXISTS ticket_panels (
        guild_id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS open_tickets (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        channel_id INTEGER NOT NULL, PRIMARY KEY (guild_id, user_id)
    )""")
    return db


def ticket_panel(guild_id):
    with ticket_db() as db:
        return db.execute("SELECT channel_id, message_id FROM ticket_panels WHERE guild_id=?",
                          (guild_id,)).fetchone()


def save_ticket_panel(guild_id, channel_id, message_id):
    with ticket_db() as db:
        db.execute("""INSERT INTO ticket_panels VALUES (?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
            channel_id=excluded.channel_id, message_id=excluded.message_id""",
                   (guild_id, channel_id, message_id))


def open_ticket_row(guild_id, user_id):
    with ticket_db() as db:
        return db.execute("SELECT channel_id FROM open_tickets WHERE guild_id=? AND user_id=?",
                          (guild_id, user_id)).fetchone()


def save_open_ticket(guild_id, user_id, channel_id):
    with ticket_db() as db:
        db.execute("""INSERT INTO open_tickets VALUES (?, ?, ?)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET channel_id=excluded.channel_id""",
                   (guild_id, user_id, channel_id))


def support_category(guild):
    panel = ticket_panel_channel(guild)
    return panel.category if panel else None


def ticket_panel_channel(guild):
    channel = guild.get_channel(TICKET_PANEL_CHANNEL_ID)
    return channel if isinstance(channel, discord.TextChannel) else None


class TicketPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Open Ticket", style=discord.ButtonStyle.primary,
                       custom_id="quick-mails:open-ticket")
    async def open_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild = interaction.guild
        panel = ticket_panel(interaction.guild_id) if guild else None
        if (guild is None or guild.id != TICKET_GUILD_ID or panel is None
                or (interaction.channel_id, interaction.message.id) != tuple(panel)
                or interaction.channel_id != getattr(ticket_panel_channel(guild), "id", None)):
            await interaction.response.send_message(
                "Use the Open Ticket button in Support > Open Ticket.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            async with ticket_lock:
                category = support_category(guild)
                row = open_ticket_row(guild.id, interaction.user.id)
                channel = guild.get_channel(row[0]) if row else None
                if channel is not None and channel.topic != f"ticket-owner:{interaction.user.id}":
                    channel = None
                if channel is None and category is not None:
                    channel = next((c for c in category.text_channels
                                    if c.topic == f"ticket-owner:{interaction.user.id}"), None)
                if channel is not None:
                    save_open_ticket(guild.id, interaction.user.id, channel.id)
                    await interaction.edit_original_response(
                        content=f"Your ticket is already open: {channel.mention}")
                    return
                if category is None or len(category.channels) >= 50:
                    await interaction.edit_original_response(
                        content="Support tickets are unavailable. Please contact an admin.")
                    return
                member = interaction.user
                me = guild.me or await guild.fetch_member(bot.user.id)
                overwrites = {
                    guild.default_role: discord.PermissionOverwrite(view_channel=False),
                    member: discord.PermissionOverwrite(
                        view_channel=True, send_messages=True, read_message_history=True),
                    me: discord.PermissionOverwrite(
                        view_channel=True, send_messages=True, manage_channels=True,
                        read_message_history=True),
                }
                staff = guild.get_role(TICKET_STAFF_ROLE_ID) if TICKET_STAFF_ROLE_ID else None
                if staff is not None:
                    overwrites[staff] = discord.PermissionOverwrite(
                        view_channel=True, send_messages=True, read_message_history=True)
                channel = await category.create_text_channel(
                    f"ticket-{member.id}", topic=f"ticket-owner:{member.id}",
                    overwrites=overwrites, reason="Private support ticket")
                save_open_ticket(guild.id, member.id, channel.id)
                await channel.send(
                    f"{member.mention} Describe your issue here. Use /closeticket when finished.",
                    allowed_mentions=discord.AllowedMentions(users=[member]))
                await interaction.edit_original_response(
                    content=f"Your private ticket is ready: {channel.mention}")
        except (discord.HTTPException, sqlite3.Error) as error:
            log_failure("Open ticket", error)
            await interaction.edit_original_response(
                content="Could not open your ticket. Please try again or contact an admin.")


async def ensure_ticket_panel():
    guild = bot.get_guild(TICKET_GUILD_ID)
    channel = ticket_panel_channel(guild) if guild else None
    if channel is None:
        logger.warning("Ticket panel skipped: bot cannot see the configured server/channel")
        return
    panel = ticket_panel(guild.id)
    if panel and panel[0] == channel.id:
        try:
            await channel.fetch_message(panel[1])
            return
        except discord.NotFound:
            pass
    # Recover a sent panel if the process restarted before its ID was saved.
    async for message in channel.history(limit=200):
        if message.author.id == bot.user.id and any(
                child.custom_id == "quick-mails:open-ticket"
                for row in message.components for child in row.children):
            save_ticket_panel(guild.id, channel.id, message.id)
            return
    message = await channel.send(
        "Need help? Open a private support ticket below.", view=TicketPanelView())
    save_ticket_panel(guild.id, channel.id, message.id)
    logger.info("Ticket panel posted in Support > Open Ticket")


class MailBot(commands.Bot):
    async def setup_hook(self):
        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)
        )
        self.add_view(TicketPanelView())
        await self.tree.sync()
        logger.info("Slash commands synced")
        check_inboxes.start()

    async def close(self):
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


class ProviderError(Exception):
    pass


async def request(method, base, path, *, payload=None, params=None, key=None):
    headers = {"Accept": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    kwargs = {"headers": headers, "params": params, "allow_redirects": False}
    if payload is not None:
        kwargs["json"] = payload
    async with bot.session.request(method, base + path, **kwargs) as response:
        # Avoid printing response bodies and URLs that may contain inbox secrets.
        if not 200 <= response.status < 300:
            code = ""
            try:
                data = await response.json(content_type=None)
                if isinstance(data, dict) and isinstance(data.get("error"), dict):
                    value = str(data["error"].get("code", ""))
                    if re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", value):
                        code = " (" + value + ")"
            except (ValueError, aiohttp.ClientError):
                pass
            raise ProviderError(f"HTTP {response.status}{code}")
        if response.status == 204:
            return {}
        try:
            return await response.json(content_type=None)
        except ValueError:
            raise ProviderError("Provider returned invalid JSON") from None


def collection(data):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for field in ("emails", "messages", "data", "items", "results"):
            if isinstance(data.get(field), list):
                return data[field]
            if isinstance(data.get(field), dict):
                result = collection(data[field])
                if result is not None:
                    return result
    return None


def unwrap(data):
    if not isinstance(data, dict):
        return {}
    result = dict(data)
    for _ in range(5):
        nested = next((k for k in ("data", "email", "message")
                       if isinstance(result.get(k), dict)), None)
        if nested is None:
            break
        result.update(result.pop(nested))
    return result


def mask_email(address):
    return address[:3] + "*" * (len(address) - 6) + address[-3:] if len(address) > 6 else "*" * len(address)


def mask_otp(code):
    return code[0] + "*" * (len(code) - 2) + code[-1] if len(code) > 2 else "*" * len(code)


class TempFastMail:
    @staticmethod
    async def create():
        data = unwrap(await request("POST", TEMPFAST_API, "/api/email-box"))
        if not data.get("email") or not data.get("uuid"):
            raise ProviderError("TempFastMail did not return email and UUID")
        return {"provider": "TempFastMail", "email": str(data["email"]),
                "uuid": str(data["uuid"])}

    @staticmethod
    async def fetch(inbox):
        uid = quote(inbox["uuid"], safe="")
        summaries = collection(await request(
            "GET", TEMPFAST_API, f"/api/email-box/{uid}/emails"
        ))
        if summaries is None:
            raise ProviderError("Unexpected TempFastMail inbox response")
        results = []
        for summary in summaries:
            if not isinstance(summary, dict):
                continue
            mid = summary.get("uuid") or summary.get("id")
            if not mid:
                continue
            mid = str(mid)
            if mid in inbox["seen"] or mid in inbox["pending"]:
                continue
            try:
                detail = unwrap(await request(
                    "GET", TEMPFAST_API,
                    f"/api/email-box/{uid}/email/{quote(mid, safe='')}"
                ))
                if not detail:
                    logger.warning("TempFastMail returned an empty message detail")
                    continue
                results.append((mid, {**summary, **detail}))
            except (ProviderError, aiohttp.ClientError, asyncio.TimeoutError) as error:
                log_failure("TempFastMail message fetch", error)
        return results


class TempMailLOL:
    @staticmethod
    async def create():
        if not TEMPMAIL_API_KEY:
            raise ProviderError("TEMPMAIL_API_KEY missing from Railway Variables")
        logger.info("TempMail.lol: creating inbox")
        data = unwrap(await request(
            "POST", TEMPMAIL_API, "/inboxes",
            payload={}, key=TEMPMAIL_API_KEY
        ))
        address, token = data.get("address"), data.get("token")
        if not address or not token:
            raise ProviderError("TempMail.lol did not return address and token")
        expires = data.get("expires_at")
        # v3 supplies expiry in Unix milliseconds. Use a conservative
        # one-hour default for the free tier if expiry is unavailable.
        expires_at = float(expires) / 1000 if isinstance(expires, (int, float)) and not isinstance(expires, bool) else time.time() + 3600
        return {"provider": "TempMail.lol", "email": str(address),
                "uuid": str(address), "token": str(token),
                "expires_at": expires_at}

    @staticmethod
    async def fetch(inbox):
        # v3 returns full email content in this response and consumes it.
        # Never fetch it a second time using a per-message GET.
        token = quote(inbox["token"], safe="")
        data = await request("GET", TEMPMAIL_API,
                             f"/inboxes/{token}/emails",
                             params={"limit": 100})
        if isinstance(data, dict) and data.get("expired") is True:
            inbox["expired"] = True
        messages = collection(data)
        if messages is None:
            raise ProviderError("Unexpected TempMail.lol message response")
        results = []
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            mid = msg.get("id")
            if not mid:
                mid = hashlib.sha256(json.dumps(
                    msg, sort_keys=True, ensure_ascii=False, default=str
                ).encode()).hexdigest()
            results.append((str(mid), msg))
        return results


PROVIDERS = {"TempFastMail": TempFastMail, "TempMail.lol": TempMailLOL}


class EmailParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.links = []
        self.hidden = set()

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head"):
            self.hidden.add(tag)
            return
        if self.hidden:
            return
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.links.append(href)
        if tag in ("br", "p", "div", "li", "tr", "section", "h1", "h2", "h3"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.hidden:
            self.hidden.discard(tag)
        elif not self.hidden and tag in ("p", "div", "li", "tr", "section"):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)

    def get_text(self):
        return re.sub(r"\n{3,}", "\n\n", "".join(self.parts)).strip()


def strings(value, depth=0):
    if depth > 6:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, dict)):
        items = value.values() if isinstance(value, dict) else value
        return [part for item in items for part in strings(item, depth + 1)]
    return []


def decode_email_body(value, explicitly_qp=False):
    """Decode MIME quoted-printable before parsing URLs or visible text.

    Only decode when declared or when recognizable encoding is present.
    A normal URL may legitimately contain an equals sign or percent escapes.
    """
    soft_break = re.search(r"=\r?\n(?=\S)", value)
    encoded_equals = re.search(r"=3D", value, re.I)
    encoded_html_attr = re.search(r"\b(?:href|src|class|style)=3D[\"']", value, re.I)
    if not (explicitly_qp or encoded_html_attr or (soft_break and encoded_equals)):
        return value
    # A soft break joins the existing continuation; it cannot recover missing data.
    decoded = quopri.decodestring(value.encode("utf-8"))
    try:
        return decoded.decode("utf-8")
    except UnicodeDecodeError:
        return decoded.decode("latin-1")


def extract_message(message, zh=False):
    encoding = str(message.get("content_transfer_encoding") or
                   message.get("contentTransferEncoding") or
                   message.get("Content-Transfer-Encoding") or "").lower()
    headers = message.get("headers")
    if isinstance(headers, dict):
        encoding += " " + str(next((v for k, v in headers.items()
                                     if str(k).lower() == "content-transfer-encoding"), ""))
    explicitly_qp = "quoted-printable" in encoding.lower()

    def bodies(value):
        return [decode_email_body(part, explicitly_qp) for part in strings(value)]

    plain, markup, candidates = [], [], []
    for key in ("text", "textPlain", "text_plain", "plainText", "bodyText", "body_text", "plain"):
        plain.extend(bodies(message.get(key)))
    for key in ("html", "textHtml", "text_html", "htmlBody", "bodyHtml", "body_html"):
        markup.extend(bodies(message.get(key)))
    for key in ("body", "content", "message"):
        for part in bodies(message.get(key)):
            if re.search(r"</?[A-Za-z][^>]*>", part):
                markup.append(part)
            else:
                plain.append(part)
    rendered = []
    for part in dict.fromkeys(markup):
        parser = EmailParser()
        try:
            parser.feed(part)
            parser.close()
            candidates.extend(parser.links)
            if parser.get_text():
                rendered.append(parser.get_text())
        except Exception:
            logger.warning("HTML parser failed for one body")
    text = "\n\n".join(dict.fromkeys(plain)).strip()
    if not text:
        text = "\n\n".join(dict.fromkeys(rendered)).strip()
    body_text = text
    if not text and isinstance(message.get("intro"), str):
        text = ("\u50c5\u986f\u793a\u9810\u89bd\uff08\u7121\u6cd5\u53d6\u5f97\u5b8c\u6574\u5167\u6587\uff09\uff1a\n" if zh else "Preview only (full body unavailable):\n") + message["intro"].strip()
    text = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", text)
    for key in ("verification_link", "verificationLink", "links", "link", "url"):
        candidates.extend(bodies(message.get(key)))
    # Scan readable text too, including URLs rendered across HTML tags.
    url_pattern = r'https://[^\s<>"\x27]+'
    combined = "\n".join(plain + rendered + [body_text, str(message.get("subject") or "")])
    candidates.extend(re.findall(url_pattern, html.unescape(combined), re.I))
    links = []
    for candidate in candidates:
        url = html.unescape(str(candidate)).strip()
        try:
            parsed = urlsplit(url)
            if (parsed.scheme.lower() == "https" and parsed.hostname
                    and not parsed.username and not parsed.password
                    and not any(c.isspace() or ord(c) < 32 for c in url)
                    and url not in links):
                links.append(url)
        except ValueError:
            continue
    return text, links


def extract_otp(subject, text):
    content = re.sub(r"https?://\S+", " ", subject + "\n" + text, flags=re.I)
    keywords = r"OTP|verification code|security code|confirmation code|login code|passcode|authentication code|one.time password"
    patterns = [
        rf"(?:{keywords})\s*(?:is)?\s*[:\-]?\s*([0-9](?:[ -]?[0-9]){{3,7}})(?![0-9])",
        rf"(?<![0-9])([0-9]{{4,8}})\s*(?:is your|is the)\s*(?:{keywords})",
    ]
    for pattern in patterns:
        match = re.search(pattern, content, re.I)
        if match:
            code = re.sub(r"\D", "", match.group(1))
            if 4 <= len(code) <= 8:
                return code
    if re.search(r"\b(?:OTP|code|passcode|PIN)\b", content, re.I):
        match = re.search(r"(?<!\d)([0-9]{6})(?!\d)", content)
        if match:
            return match.group(1)
    return None


def is_verification_link(link):
    return any(word in link.lower() for word in (
        "verify", "verification", "confirm", "activate", "activation", "validate"
    ))


def format_sender(value, zh=False):
    unknown = "\u672a\u77e5\u5bc4\u4ef6\u8005" if zh else "Unknown"
    if isinstance(value, dict):
        name = value.get("name") or ""
        address = value.get("address") or value.get("email") or ""
        return f"{name} <{address}>" if name and address else str(address or name or unknown)
    return str(value or unknown)


def log_failure(stage, error):
    if isinstance(error, ProviderError):
        logger.warning("%s: %s", stage, error)
    elif isinstance(error, discord.HTTPException):
        logger.warning("%s: Discord HTTP %s code %s", stage, error.status, error.code)
    else:
        logger.warning("%s: %s", stage, type(error).__name__)


async def private_response(interaction, title, content, filename="message.txt", code=False, zh=False):
    content = str(content or ("\u6c92\u6709\u53ef\u986f\u793a\u7684\u5167\u5bb9\u3002" if zh else "No content available."))
    if len(content) > 1700:
        file = discord.File(io.BytesIO(content.encode()), filename=filename)
        await interaction.response.send_message(
            f"**{title}**\n" + ("\u5b8c\u6574\u5167\u5bb9\u8acb\u898b\u9644\u4ef6\u3002" if zh else "Full content attached."),
            file=file, ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none()
        )
    else:
        if code:
            content = "```\n" + content.replace("```", "`\u200b``") + "\n```"
        await interaction.response.send_message(
            f"**{title}**\n\n{content}", ephemeral=True,
            suppress_embeds=True, allowed_mentions=discord.AllowedMentions.none()
        )


class EmailView(discord.ui.View):
    def __init__(self, inbox, message=None):
        super().__init__(timeout=BUTTON_TIMEOUT)
        self.zh = inbox.get("language") == "zh-TW"
        self.owner = inbox["user_id"]
        self.email = inbox["email"]
        self.text, self.links, self.otp = "", [], None
        self.subject, self.sender = "", self.t("Unknown", "\u672a\u77e5\u5bc4\u4ef6\u8005")
        if message is not None:
            self.text, self.links = extract_message(message, zh=self.zh)
            self.subject = str(message.get("subject") or "")
            self.sender = format_sender(message.get("from") or message.get("sender"), zh=self.zh)
            self.otp = extract_otp(self.subject, self.text)
        self.add_button(self.t("Show Email", "\u986f\u793a\u96fb\u5b50\u90f5\u4ef6"), "\U0001f4e7", discord.ButtonStyle.primary, self.show_email)
        if self.otp:
            self.add_button(self.t("Show OTP", "\u986f\u793a\u9a57\u8b49\u78bc"), "\U0001f510", discord.ButtonStyle.success, self.show_otp)
        if self.links:
            self.add_button(self.t("Show Links", "\u986f\u793a\u9023\u7d50"), "\U0001f517", discord.ButtonStyle.secondary, self.show_links)
        if message is not None:
            self.add_button(self.t("Show Text", "\u986f\u793a\u5167\u6587"), "\U0001f4dd", discord.ButtonStyle.secondary, self.show_text)

    def t(self, en, zh):
        return zh if self.zh else en

    def add_button(self, label, emoji, style, callback):
        button = discord.ui.Button(label=label, emoji=emoji, style=style)
        button.callback = callback
        self.add_item(button)

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner:
            await interaction.response.send_message(
                self.t("\U0001f512 Only the inbox owner can view this.", "\U0001f512 \u50c5\u4fe1\u7bb1\u64c1\u6709\u8005\u53ef\u4ee5\u67e5\u770b\u3002"), ephemeral=True)
            return False
        return True

    async def show_email(self, interaction):
        await private_response(interaction, self.t("\U0001f4e7 Your Email", "\U0001f4e7 \u60a8\u7684\u96fb\u5b50\u90f5\u4ef6"), self.email, self.t("email.txt", "\u96fb\u5b50\u90f5\u4ef6.txt"), code=True, zh=self.zh)

    async def show_otp(self, interaction):
        await private_response(interaction, self.t("\U0001f510 Your OTP", "\U0001f510 \u60a8\u7684\u9a57\u8b49\u78bc"), self.otp, self.t("otp.txt", "\u9a57\u8b49\u78bc.txt"), code=True, zh=self.zh)

    async def show_links(self, interaction):
        parts = []
        for index, url in enumerate(self.links, 1):
            label = self.t("Possible verification link", "\u53ef\u80fd\u7684\u9a57\u8b49\u9023\u7d50") if is_verification_link(url) else self.t("HTTPS link", "\u5b89\u5168\u9023\u7d50")
            parts.append(self.t(f"Link {index}", f"\u9023\u7d50 {index}") + f" \u2014 {label}\n<{url}>")
        await private_response(interaction, self.t("\U0001f517 Your Links", "\U0001f517 \u60a8\u7684\u9023\u7d50"), "\n\n".join(parts), self.t("email_links.txt", "\u90f5\u4ef6\u9023\u7d50.txt"), zh=self.zh)

    async def show_text(self, interaction):
        parts = [self.t("From: ", "\u5bc4\u4ef6\u8005\uff1a") + self.sender,
                 self.t("To: ", "\u6536\u4ef6\u8005\uff1a") + self.email,
                 self.t("Subject: ", "\u4e3b\u65e8\uff1a") + (self.subject or self.t("No subject", "\u7121\u4e3b\u65e8")),
                 "", self.t("Message:", "\u90f5\u4ef6\u5167\u6587\uff1a"), self.text or self.t("Email body unavailable.", "\u7121\u6cd5\u53d6\u5f97\u90f5\u4ef6\u5167\u6587\u3002")]
        if self.otp:
            parts.extend(["", self.t("OTP: ", "\u9a57\u8b49\u78bc\uff1a") + self.otp])
        if self.links:
            parts.extend(["", self.t("Verification / HTTPS Links:", "\u9a57\u8b49\u8207\u5b89\u5168\u9023\u7d50\uff1a")])
            for index, url in enumerate(self.links, 1):
                parts.extend([self.t(f"Link {index}:", f"\u9023\u7d50 {index}\uff1a"), f"<{url}>"])
        if not self.text and not self.links:
            parts.extend(["", self.t("Provider returned no detectable body or links.", "\u90f5\u4ef6\u670d\u52d9\u672a\u63d0\u4f9b\u53ef\u8b80\u53d6\u7684\u5167\u6587\u6216\u9023\u7d50\u3002")])
        await private_response(interaction, self.t("\U0001f4dd Your Private Email", "\U0001f4dd \u60a8\u7684\u79c1\u4eba\u90f5\u4ef6"), "\n".join(parts), self.t("email_message.txt", "\u90f5\u4ef6\u5167\u6587.txt"), zh=self.zh)

    async def on_error(self, interaction, error, item):
        log_failure("Button", error)
        if not interaction.response.is_done():
            try:
                await interaction.response.send_message(self.t("Please try again.", "\u8acb\u518d\u8a66\u4e00\u6b21\u3002"), ephemeral=True)
            except discord.HTTPException:
                pass


def profile(embed, inbox):
    embed.set_author(name=inbox["username"], icon_url=inbox["avatar"])
    embed.set_thumbnail(url=inbox["avatar"])
    embed.set_footer(text="\u81e8\u6642\u96fb\u5b50\u90f5\u4ef6" if inbox.get("language") == "zh-TW" else "Team Emails")
    embed.timestamp = discord.utils.utcnow()


async def get_channel(channel_id):
    return bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)


async def create_inbox(interaction, provider_name, language="en"):
    zh = language == "zh-TW"
    def t(en, chinese):
        return chinese if zh else en
    try:
        await interaction.response.defer(ephemeral=True, thinking=True)
    except discord.HTTPException as error:
        log_failure("Interaction acknowledgement", error)
        return
    try:
        async with create_lock:
            if not QUICK_MAILS_ID or interaction.guild_id != QUICK_MAILS_ID:
                await interaction.edit_original_response(content="Use this command in Quick Mails.")
                return
            status = "owner" if owner_command(interaction) else access_status(
                interaction.guild_id, interaction.user.id)[0]
            if status == "locked":
                await interaction.edit_original_response(
                    content="Your 10-minute trial has ended. DM the server owner for access.")
                return
            inbox = await PROVIDERS[provider_name].create()
            if status == "new":
                start_trial(interaction.guild_id, interaction.user.id)
            inbox.update(user_id=interaction.user.id,
                         channel_id=interaction.channel_id,
                         username=interaction.user.display_name,
                         avatar=str(interaction.user.display_avatar.url),
                         seen=set(), pending={}, closed=False, expired=False, language=language)
            active_inboxes[(provider_name, inbox["uuid"])] = inbox
    except Exception as error:
        log_failure(f"Create {provider_name}", error)
        reason = str(error) if isinstance(error, ProviderError) else "Check Railway logs."
        try:
            await interaction.edit_original_response(content=t(f"\u274c {provider_name}: {reason}", "\u274c \u7121\u6cd5\u5efa\u7acb\u4fe1\u7bb1\uff0c\u8acb\u7a0d\u5f8c\u518d\u8a66\u3002"))
        except discord.HTTPException:
            pass
        return
    content = t("\u2705 Your temporary email:", "\u2705 \u60a8\u7684\u81e8\u6642\u96fb\u5b50\u90f5\u4ef6\uff1a") + f"\n```\n{inbox['email']}\n```"
    try:
        await interaction.edit_original_response(content=content)
        embed = discord.Embed(title=t("\U0001f4e9 New Email Created", "\U0001f4e9 \u5df2\u5efa\u7acb\u65b0\u4fe1\u7bb1"), color=discord.Color.blue())
        embed.add_field(name=t("\U0001f464 Owner", "\U0001f464 \u64c1\u6709\u8005"), value=f"<@{inbox['user_id']}>", inline=False)
        embed.add_field(name=t("\U0001f4e7 Protected Email", "\U0001f4e7 \u5df2\u96b1\u85cf\u7684\u96fb\u5b50\u90f5\u4ef6"), value=f"`{mask_email(inbox['email'])}`", inline=False)
        embed.add_field(name=t("\U0001f4e1 Status", "\U0001f4e1 \u72c0\u614b"), value=t("Waiting for emails", "\u7b49\u5f85\u63a5\u6536\u90f5\u4ef6"), inline=False)
        profile(embed, inbox)
        channel = await get_channel(inbox["channel_id"])
        await channel.send(embed=embed, view=EmailView(inbox))
        logger.info("Inbox created | Provider: %s", provider_name)
    except Exception as error:
        log_failure("Inbox notification", error)


@bot.tree.command(name="create", description="Create one temporary inbox")
async def create_email(interaction: discord.Interaction):
    await create_inbox(interaction, "TempFastMail")


@bot.tree.command(name="createlink", description="Create one temporary inbox for HTML and links")
async def create_link_email(interaction: discord.Interaction):
    await create_inbox(interaction, "TempMail.lol")


@bot.tree.command(name="\u5efa\u7acb\u4fe1\u7bb1", description="\u5efa\u7acb\u4e00\u500b\u81e8\u6642\u96fb\u5b50\u90f5\u4ef6\u4fe1\u7bb1")
async def create_chinese_email(interaction: discord.Interaction):
    await create_inbox(interaction, "TempFastMail", language="zh-TW")


@bot.tree.command(name="access", description="Check your mail command access")
async def access(interaction: discord.Interaction):
    if interaction.guild_id != QUICK_MAILS_ID:
        await interaction.response.send_message("Use this in Quick Mails.", ephemeral=True)
        return
    if owner_command(interaction):
        message = "Server owner access is active."
    else:
        status, expires = access_status(interaction.guild_id, interaction.user.id)
        if status == "new":
            message = "Your 10-minute trial starts when you create your first inbox."
        elif status == "unlimited":
            message = "Manual unlimited access is active."
        elif status == "locked":
            message = "Your trial has ended. DM the server owner for access."
        else:
            message = f"{status.title()} access: {max(0, int(expires - time.time()))} seconds remaining."
    await interaction.response.send_message(message, ephemeral=True)


@bot.tree.command(name="grantaccess", description="Owner: give mail access for a number of minutes")
async def grantaccess(interaction: discord.Interaction, member: discord.Member, minutes: int):
    if not owner_command(interaction):
        await interaction.response.send_message("Only the server owner can grant access.", ephemeral=True)
        return
    if minutes <= 0:
        await interaction.response.send_message("Minutes must be greater than zero.", ephemeral=True)
        return
    grant_access(interaction.guild_id, member.id, until=time.time() + minutes * 60)
    await interaction.response.send_message(
        f"Access granted to {member.mention} for {minutes} minute(s).", ephemeral=True)


@bot.tree.command(name="grantunlimited", description="Owner: give unlimited mail command access")
async def grantunlimited(interaction: discord.Interaction, member: discord.Member):
    if not owner_command(interaction):
        await interaction.response.send_message("Only the server owner can grant access.", ephemeral=True)
        return
    grant_access(interaction.guild_id, member.id, unlimited=True)
    await interaction.response.send_message(
        f"Unlimited access granted to {member.mention}.", ephemeral=True)


@bot.tree.command(name="revokeaccess", description="Owner: remove someone's manual mail access")
async def revokeaccess(interaction: discord.Interaction, member: discord.Member):
    if not owner_command(interaction):
        await interaction.response.send_message("Only the server owner can revoke access.", ephemeral=True)
        return
    grant_access(interaction.guild_id, member.id)
    await interaction.response.send_message(
        f"Manual access removed for {member.mention}.", ephemeral=True)


@bot.tree.command(name="myemails", description="See your active inboxes privately")
async def myemails(interaction: discord.Interaction):
    emails = [i["email"] for i in active_inboxes.values()
              if i["user_id"] == interaction.user.id]
    await private_response(interaction, "\U0001f4e7 Your Active Emails",
                           "\n".join(emails) or "No active inboxes.", "myemails.txt", code=True)


@bot.tree.command(name="close", description="Stop monitoring your inboxes")
async def close_inboxes(interaction: discord.Interaction):
    removed = 0
    for key, inbox in list(active_inboxes.items()):
        if inbox["user_id"] == interaction.user.id:
            inbox["closed"] = True
            active_inboxes.pop(key, None)
            removed += 1
    await interaction.response.send_message(
        f"\u2705 Stopped monitoring {removed} inbox(es).", ephemeral=True)


@bot.tree.command(name="closeticket", description="Close the current support ticket")
async def close_ticket(interaction: discord.Interaction):
    channel, guild = interaction.channel, interaction.guild
    if (guild is None or guild.id != TICKET_GUILD_ID
            or not isinstance(channel, discord.TextChannel)
            or channel.category_id != getattr(support_category(guild), "id", None)
            or not (channel.topic or "").startswith("ticket-owner:")):
        await interaction.response.send_message(
            "Use this command inside an open support ticket.", ephemeral=True)
        return
    try:
        owner_id = int(channel.topic.split(":", 1)[1])
    except (ValueError, IndexError):
        await interaction.response.send_message("Invalid ticket.", ephemeral=True)
        return
    staff = guild.get_role(TICKET_STAFF_ROLE_ID) if TICKET_STAFF_ROLE_ID else None
    is_staff = (interaction.user.id == guild.owner_id
                or interaction.user.guild_permissions.administrator
                or (staff is not None and staff in interaction.user.roles))
    if interaction.user.id != owner_id and not is_staff:
        await interaction.response.send_message(
            "Only the ticket owner or support staff can close this.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        member = guild.get_member(owner_id) or await guild.fetch_member(owner_id)
        await channel.set_permissions(
            member, view_channel=False, send_messages=False,
            reason=f"Ticket closed by {interaction.user.id}")
        with ticket_db() as db:
            db.execute("DELETE FROM open_tickets WHERE guild_id=? AND user_id=? AND channel_id=?",
                       (guild.id, owner_id, channel.id))
        await channel.edit(name=f"closed-{owner_id}",
                           topic=f"ticket-closed-owner:{owner_id}",
                           reason=f"Ticket closed by {interaction.user.id}")
        await interaction.edit_original_response(content="Ticket closed and archived.")
    except (discord.HTTPException, sqlite3.Error) as error:
        log_failure("Close ticket", error)
        await interaction.edit_original_response(
            content="Could not finish closing the ticket. Please contact an admin.")


@bot.tree.command(name="ping", description="Check bot connection")
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message(
        f"\U0001f3d3 Gateway latency: {bot.latency * 1000:.0f} ms", ephemeral=True)


async def notify(inbox, message):
    view = EmailView(inbox, message)
    t = view.t
    if view.otp and view.links:
        title, color = t("\U0001f510 OTP & Links Received", "\U0001f510 \u5df2\u6536\u5230\u9a57\u8b49\u78bc\u8207\u9023\u7d50"), discord.Color.green()
    elif view.otp:
        title, color = t("\U0001f510 New OTP Received", "\U0001f510 \u5df2\u6536\u5230\u65b0\u9a57\u8b49\u78bc"), discord.Color.green()
    elif view.links:
        title, color = t("\U0001f517 Email Links Received", "\U0001f517 \u5df2\u6536\u5230\u90f5\u4ef6\u9023\u7d50"), discord.Color.blue()
    else:
        title, color = t("\U0001f4e8 New Email Received", "\U0001f4e8 \u5df2\u6536\u5230\u65b0\u90f5\u4ef6"), discord.Color.orange()
    embed = discord.Embed(title=title, color=color)
    embed.add_field(name=t("\U0001f464 Owner", "\U0001f464 \u64c1\u6709\u8005"), value=f"<@{inbox['user_id']}>", inline=False)
    embed.add_field(name=t("\U0001f4e7 Protected Email", "\U0001f4e7 \u5df2\u96b1\u85cf\u7684\u96fb\u5b50\u90f5\u4ef6"), value=f"`{mask_email(inbox['email'])}`", inline=False)
    if view.otp:
        embed.add_field(name=t("\U0001f510 Protected OTP", "\U0001f510 \u5df2\u96b1\u85cf\u7684\u9a57\u8b49\u78bc"), value=f"`{mask_otp(view.otp)}`", inline=False)
    if view.links:
        count = sum(is_verification_link(url) for url in view.links)
        embed.add_field(name=t("\U0001f517 Links Detected", "\U0001f517 \u5075\u6e2c\u5230\u7684\u9023\u7d50"),
                        value=t(f"{len(view.links)} HTTPS link(s)\n{count} possible verification link(s)", f"{len(view.links)} \u500b\u5b89\u5168\u9023\u7d50\n{count} \u500b\u53ef\u80fd\u7684\u9a57\u8b49\u9023\u7d50"), inline=False)
    embed.add_field(name=t("\U0001f4dd Message", "\U0001f4dd \u90f5\u4ef6"), value=t("Press Show Text to read your email.", "\u8acb\u6309\u300c\u986f\u793a\u5167\u6587\u300d\u95b1\u8b80\u90f5\u4ef6\u3002"), inline=False)
    profile(embed, inbox)
    channel = await get_channel(inbox["channel_id"])
    if inbox.get("closed"):
        return
    await channel.send(embed=embed, view=view)
    logger.info("Notification delivered | Provider: %s | Text: %s | Links: %s | OTP: %s",
                inbox["provider"], bool(view.text), len(view.links), bool(view.otp))


async def check_single_inbox(key, inbox):
    if inbox.get("closed"):
        return
    # Pending messages are kept in memory and retried after a send error.
    if not inbox.get("expired") and time.time() < inbox.get("expires_at", float("inf")):
        try:
            messages = await PROVIDERS[inbox["provider"]].fetch(inbox)
            for mid, msg in messages:
                if mid not in inbox["seen"]:
                    inbox["pending"].setdefault(mid, msg)
        except Exception as error:
            log_failure(f"{inbox['provider']} inbox fetch", error)
    else:
        inbox["expired"] = True
    for mid, message in list(inbox["pending"].items()):
        if inbox.get("closed"):
            return
        try:
            await notify(inbox, message)
            inbox["seen"].add(mid)
            inbox["pending"].pop(mid, None)
        except Exception as error:
            log_failure("Discord notification retry pending", error)
    if inbox.get("expired") and not inbox["pending"]:
        inbox["closed"] = True
        active_inboxes.pop(key, None)


@tasks.loop(seconds=CHECK_INTERVAL)
async def check_inboxes():
    semaphore = asyncio.Semaphore(5)
    async def limited(key, inbox):
        async with semaphore:
            await check_single_inbox(key, inbox)
    await asyncio.gather(*(limited(key, inbox) for key, inbox in list(active_inboxes.items())))


@check_inboxes.before_loop
async def before_check():
    await bot.wait_until_ready()


@bot.event
async def on_ready():
    logger.info("BOT IS READY | %s", bot.user)
    logger.info("TempFastMail enabled")
    logger.info("TempMail.lol API key configured: %s", bool(TEMPMAIL_API_KEY))
    try:
        await ensure_ticket_panel()
    except (discord.HTTPException, sqlite3.Error) as error:
        log_failure("Ticket panel setup", error)


if __name__ == "__main__":
    if not TOKEN:
        raise RuntimeError("DISCORD_TOKEN missing in Railway Variables")
    bot.run(TOKEN)
