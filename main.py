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
import secrets
import string
from html.parser import HTMLParser
from urllib.parse import quote, urlsplit

import aiohttp
import discord
from discord.ext import commands, tasks
from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError

TOKEN = os.getenv("DISCORD_TOKEN")
TEMPMAIL_API_KEY = os.getenv("TEMPMAIL_API_KEY")
SIGNUP_URL = os.getenv(
    "SIGNUP_URL", "https://forgegui.com/join/ganeshyt52141"
).strip()
TEMPFAST_API = "https://tempfastmail.com"
TEMPMAIL_API = "https://api.tempmail.lol/v3"
CHECK_INTERVAL = 10
BUTTON_TIMEOUT = None
REQUEST_TIMEOUT = 25
MAX_INBOXES_PER_USER = 5

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
logger = logging.getLogger("TeamEmails")

active_inboxes = {}
create_lock = asyncio.Lock()
signup_running = set()


class MailBot(commands.Bot):
    async def setup_hook(self):
        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)
        )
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
            count = sum(i["user_id"] == interaction.user.id for i in active_inboxes.values())
            if count >= MAX_INBOXES_PER_USER:
                await interaction.edit_original_response(
                    content=t("Inbox limit reached. Use /close first.", "\u5df2\u9054\u4fe1\u7bb1\u6578\u91cf\u4e0a\u9650\uff0c\u8acb\u5148\u505c\u6b62\u76e3\u63a7\u73fe\u6709\u4fe1\u7bb1\u3002"))
                return
            inbox = await PROVIDERS[provider_name].create()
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
    return inbox


@bot.tree.command(name="create", description="Create one temporary inbox")
async def create_email(interaction: discord.Interaction):
    await create_inbox(interaction, "TempFastMail")


def signup_password():
    alphabet = string.ascii_letters + string.digits + "!@#$%"
    return "Aa9!" + "".join(secrets.choice(alphabet) for _ in range(20))


async def signup_email_code(inbox, timeout=180):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        messages = await TempFastMail.fetch(inbox)
        for mid, message in messages:
            inbox["seen"].add(mid)
            subject = str(message.get("subject") or "")
            text, _ = extract_message(message)
            code = extract_otp(subject, text)
            if not code:
                # The signup form specifically requests six digits.
                codes = set(re.findall(r"(?<!\d)\d{6}(?!\d)", subject + " " + text))
                if len(codes) == 1:
                    code = codes.pop()
            if code and re.fullmatch(r"\d{6}", code):
                return code
        await asyncio.sleep(5)
    raise TimeoutError("No six-digit code was received")


async def forgegui_account_created(page, otp_field, timeout=45):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        path = urlsplit(page.url).path.rstrip("/")
        if path not in ("/signup", "/join/ganeshyt52141") and not path.startswith("/join/"):
            if not await otp_field.is_visible():
                start_button = page.get_by_role(
                    "button", name="Start for Free", exact=True
                )
                if not await start_button.is_visible():
                    return True
        await asyncio.sleep(1)
    return False


async def click_otp_submit(page, timeout=20):
    """Submit the filled code using the site's visible verification action."""
    labels = (
        "Continue", "Verify", "Verify Code", "Verify Email",
        "Verify OTP", "Confirm", "Confirm Code", "Submit",
        "Sign Up", "Complete Sign Up", "Create Account", "Next",
    )
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for label in labels:
            button = page.get_by_role("button", name=label, exact=True)
            if await button.count() == 1 and await button.is_visible() and await button.is_enabled():
                logger.info("ForgeGUI signup stage: submitting OTP with %s", label)
                await button.click(timeout=10000)
                return label
        # The site's wording may include extra words, such as "Verify and
        # continue". Match only actions that clearly submit verification.
        button = page.get_by_role(
            "button",
            name=re.compile(r"^(?:verify|confirm|continue|submit|complete|finish|sign up|create account|next)(?:\b|$)", re.I)
        )
        if await button.count() == 1 and await button.is_visible() and await button.is_enabled():
            label = (await button.inner_text()).strip()[:80]
            logger.info("ForgeGUI signup stage: submitting OTP with %s", label)
            await button.click(timeout=10000)
            return label
        await asyncio.sleep(0.5)
    logger.warning("ForgeGUI verification submit button not found | path: %s",
                   urlsplit(page.url).path)
    raise TimeoutError("No visible verification submit button appeared")


async def run_forgegui_signup():
    logger.info("ForgeGUI signup stage: creating test inbox")
    inbox = await TempFastMail.create()
    inbox["seen"] = set()
    inbox["pending"] = {}
    name = "User" + secrets.token_hex(5)
    password = signup_password()

    async with async_playwright() as playwright:
        logger.info("ForgeGUI signup stage: launching browser")
        browser = await playwright.chromium.launch(
            headless=True, args=["--no-sandbox"]
        )
        try:
            page = await browser.new_page()
            page.set_default_timeout(30000)
            logger.info("ForgeGUI signup stage: opening invite link")
            try:
                # Modern signup pages can commit their navigation while scripts
                # keep domcontentloaded pending. Wait for the actual buttons below.
                await page.goto(SIGNUP_URL, wait_until="commit", timeout=45000)
            except PlaywrightTimeoutError:
                logger.warning("ForgeGUI invite navigation timed out | host: %s | path: %s",
                               urlsplit(page.url).hostname, urlsplit(page.url).path)
                raise
            start = page.get_by_role("button", name="Start for Free", exact=True)
            create = page.get_by_role("button", name="Create an Account", exact=True)
            await page.get_by_role(
                "button", name=re.compile(r"^(Start for Free|Create an Account)$", re.I)
            ).first.wait_for(state="visible", timeout=30000)
            if not await create.is_visible():
                await start.click()
            await create.click()
            logger.info("ForgeGUI signup stage: filling form")
            await page.get_by_placeholder("Name", exact=True).fill(name)
            await page.get_by_placeholder("Email", exact=True).fill(inbox["email"])
            await page.get_by_placeholder("Password", exact=True).fill(password)
            logger.info("ForgeGUI signup stage: submitting form")
            await page.get_by_role("button", name="Sign Up", exact=True).click()
            otp_field = page.get_by_role(
                "textbox", name="Six-digit verification code"
            )
            logger.info("ForgeGUI signup stage: waiting for verification page")
            try:
                await otp_field.wait_for(state="visible", timeout=60000)
            except PlaywrightTimeoutError:
                logger.warning(
                    "ForgeGUI verification page did not appear | path: %s",
                    urlsplit(page.url).path
                )
                raise
            logger.info("ForgeGUI signup stage: waiting for email")
            code = await signup_email_code(inbox)
            await otp_field.fill(code)
            await click_otp_submit(page)
            logger.info("ForgeGUI signup stage: verifying authenticated page")
            # Keep a private visual record of the page after the OTP action.
            # It may reveal another required button or an on-page error.
            await asyncio.sleep(2)
            screenshots = []
            try:
                screenshots.append(("after_otp.png", await page.screenshot()))
            except Exception as error:
                log_failure("ForgeGUI after-OTP screenshot", error)
            created = await forgegui_account_created(page, otp_field)
            if not created:
                try:
                    screenshots.append(("after_result_check.png", await page.screenshot()))
                except Exception as error:
                    log_failure("ForgeGUI result screenshot", error)
            logger.info("ForgeGUI signup result | success check: %s | path: %s",
                        created, urlsplit(page.url).path)
            return created, screenshots
        finally:
            await browser.close()


@bot.tree.command(
    name="test_tempfastmail",
    description="Automatically test ForgeGUI signup with TempFastMail"
)
async def test_tempfastmail(interaction: discord.Interaction):
    age_seconds = (discord.utils.utcnow() - interaction.created_at).total_seconds()
    logger.info("ForgeGUI command received | interaction age: %.2fs", age_seconds)
    acknowledged = False
    try:
        await interaction.response.defer(ephemeral=True, thinking=True)
        acknowledged = True
    except discord.NotFound:
        logger.warning(
            "Discord refused acknowledgement; using channel-status fallback | "
            "age at callback: %.2fs | gateway latency: %.2fs",
            age_seconds, bot.latency
        )

    async def show_status(status):
        if acknowledged:
            try:
                await interaction.edit_original_response(content=status)
                return
            except discord.NotFound:
                logger.warning("Original interaction response unavailable; using channel fallback")
        try:
            channel = interaction.channel or await get_channel(interaction.channel_id)
            await channel.send(status, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as error:
            log_failure("Signup status delivery", error)

    async def show_screenshots(screenshots):
        if not screenshots:
            return
        files = [discord.File(io.BytesIO(data), filename=name)
                 for name, data in screenshots]
        if acknowledged:
            try:
                await interaction.followup.send(
                    "ForgeGUI page after OTP (private):", files=files,
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
                )
                return
            except discord.HTTPException as error:
                log_failure("Private screenshot response", error)
        # An expired slash-command interaction cannot send an ephemeral reply.
        # DM the command owner; never publish a screenshot in the channel.
        try:
            files = [discord.File(io.BytesIO(data), filename=name)
                     for name, data in screenshots]
            await interaction.user.send("ForgeGUI page after OTP:", files=files)
        except discord.HTTPException as error:
            log_failure("Private screenshot DM", error)

    if interaction.user.id in signup_running:
        await show_status("Failed")
        return
    signup_running.add(interaction.user.id)
    try:
        created, screenshots = await run_forgegui_signup()
        await show_status("Account created" if created else "Failed")
        await show_screenshots(screenshots)
    except Exception as error:
        log_failure("ForgeGUI signup test", error)
        await show_status("Failed")
    finally:
        signup_running.discard(interaction.user.id)


@bot.tree.command(name="createlink", description="Create one temporary inbox for HTML and links")
async def create_link_email(interaction: discord.Interaction):
    await create_inbox(interaction, "TempMail.lol")


@bot.tree.command(name="\u5efa\u7acb\u4fe1\u7bb1", description="\u5efa\u7acb\u4e00\u500b\u81e8\u6642\u96fb\u5b50\u90f5\u4ef6\u4fe1\u7bb1")
async def create_chinese_email(interaction: discord.Interaction):
    await create_inbox(interaction, "TempFastMail", language="zh-TW")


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


if __name__ == "__main__":
    if not TOKEN:
        raise RuntimeError("DISCORD_TOKEN missing in Railway Variables")
    bot.run(TOKEN)
