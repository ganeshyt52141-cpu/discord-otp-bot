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
MAX_INBOXES_PER_USER = 5

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
logger = logging.getLogger("TeamEmails")

active_inboxes = {}
create_lock = asyncio.Lock()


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


def extract_message(message):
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
        text = "Preview only (full body unavailable):\n" + message["intro"].strip()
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


def format_sender(value):
    if isinstance(value, dict):
        name = value.get("name") or ""
        address = value.get("address") or value.get("email") or ""
        return f"{name} <{address}>" if name and address else str(address or name or "Unknown")
    return str(value or "Unknown")


def log_failure(stage, error):
    if isinstance(error, ProviderError):
        logger.warning("%s: %s", stage, error)
    elif isinstance(error, discord.HTTPException):
        logger.warning("%s: Discord HTTP %s code %s", stage, error.status, error.code)
    else:
        logger.warning("%s: %s", stage, type(error).__name__)


async def private_response(interaction, title, content, filename="message.txt", code=False):
    content = str(content or ("æ²’æœ‰å¯é¡¯ç¤ºçš„å…§å®¹ã€‚" if any("\u4e00" <= c <= "\u9fff" for c in title) else "No content available."))
    if len(content) > 1700:
        file = discord.File(io.BytesIO(content.encode()), filename=filename)
        await interaction.response.send_message(
            f"**{title}**\n" + ("å®Œæ•´å…§å®¹å·²é™„åŠ ã€‚" if any("\u4e00" <= c <= "\u9fff" for c in title) else "Full content attached."),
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
        self.owner = inbox["user_id"]
        self.email = inbox["email"]
        self.text, self.links, self.otp = "", [], None
        self.subject, self.sender = "", "Unknown"
        if message is not None:
            self.text, self.links = extract_message(message)
            self.subject = str(message.get("subject") or "")
            self.sender = format_sender(message.get("from") or message.get("sender"))
            self.otp = extract_otp(self.subject, self.text)
        self.add_button("Show Email", "ðŸ“§", discord.ButtonStyle.primary, self.show_email)
        if self.otp:
            self.add_button("Show OTP", "ðŸ”", discord.ButtonStyle.success, self.show_otp)
        if self.links:
            self.add_button("Show Links", "ðŸ”—", discord.ButtonStyle.secondary, self.show_links)
        if message is not None:
            self.add_button("Show Text", "ðŸ“", discord.ButtonStyle.secondary, self.show_text)

    def add_button(self, label, emoji, style, callback):
        button = discord.ui.Button(label=label, emoji=emoji, style=style)
        button.callback = callback
        self.add_item(button)

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner:
            await interaction.response.send_message(
                "ðŸ”’ Only the inbox owner can view this.", ephemeral=True)
            return False
        return True

    async def show_email(self, interaction):
        await private_response(interaction, "ðŸ“§ Your Email", self.email, "email.txt", code=True)

    async def show_otp(self, interaction):
        await private_response(interaction, "ðŸ” Your OTP", self.otp, "otp.txt", code=True)

    async def show_links(self, interaction):
        parts = []
        for index, url in enumerate(self.links, 1):
            label = "Possible verification link" if is_verification_link(url) else "HTTPS link"
            parts.append(f"Link {index} â€” {label}\n<{url}>")
        await private_response(interaction, "ðŸ”— Your Links", "\n\n".join(parts), "email_links.txt")

    async def show_text(self, interaction):
        parts = [f"From: {self.sender}",
                 f"To: {self.email}", f"Subject: {self.subject or 'No subject'}",
                 "", "Message:", self.text or "Email body unavailable."]
        if self.otp:
            parts.extend(["", f"OTP: {self.otp}"])
        if self.links:
            parts.extend(["", "Verification / HTTPS Links:"])
            for index, url in enumerate(self.links, 1):
                parts.extend([f"Link {index}:", f"<{url}>"])
        if not self.text and not self.links:
            parts.extend(["", "Provider returned no detectable body or links."])
        await private_response(interaction, "ðŸ“ Your Private Email", "\n".join(parts), "email_message.txt")

    async def on_error(self, interaction, error, item):
        log_failure("Button", error)
        if not interaction.response.is_done():
            try:
                await interaction.response.send_message("Please try again.", ephemeral=True)
            except discord.HTTPException:
                pass



class ChineseEmailView(EmailView):
    def __init__(self, inbox, message=None):
        super().__init__(inbox, message)
        self.clear_items()
        self.add_button("é¡¯ç¤ºé›»å­éƒµä»¶", "ðŸ“§", discord.ButtonStyle.primary, self.show_email)
        if self.otp:
            self.add_button("é¡¯ç¤ºé©—è­‰ç¢¼", "ðŸ”", discord.ButtonStyle.success, self.show_otp)
        if self.links:
            self.add_button("é¡¯ç¤ºé€£çµ", "ðŸ”—", discord.ButtonStyle.secondary, self.show_links)
        if message is not None:
            self.add_button("é¡¯ç¤ºéƒµä»¶å…§å®¹", "ðŸ“", discord.ButtonStyle.secondary, self.show_text)

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner:
            await interaction.response.send_message("ðŸ”’ åªæœ‰ä¿¡ç®±æ“æœ‰è€…å¯ä»¥æŸ¥çœ‹ã€‚", ephemeral=True)
            return False
        return True

    async def show_email(self, interaction):
        await private_response(interaction, "ðŸ“§ æ‚¨çš„é›»å­éƒµä»¶åœ°å€", self.email, "é›»å­éƒµä»¶.txt", code=True)

    async def show_otp(self, interaction):
        await private_response(interaction, "ðŸ” æ‚¨çš„é©—è­‰ç¢¼", self.otp, "é©—è­‰ç¢¼.txt", code=True)

    async def show_links(self, interaction):
        lines = []
        for i, url in enumerate(self.links, 1):
            kind = "å¯èƒ½çš„é©—è­‰é€£çµ" if is_verification_link(url) else "å®‰å…¨é€£çµ"
            lines.append(f"é€£çµ {i} â€” {kind}\n<{url}>")
        await private_response(interaction, "ðŸ”— æ‚¨çš„é€£çµ", "\n\n".join(lines), "é€£çµ.txt")

    async def show_text(self, interaction):
        lines = [f"å¯„ä»¶è€…ï¼š{self.sender}", f"æ”¶ä»¶è€…ï¼š{self.email}",
                 f"ä¸»æ—¨ï¼š{self.subject or 'ç„¡ä¸»æ—¨'}", "",
                 "éƒµä»¶å…§å®¹ï¼š", self.text or "ç„¡æ³•å–å¾—éƒµä»¶å…§å®¹ã€‚"]
        if self.otp:
            lines += ["", f"é©—è­‰ç¢¼ï¼š{self.otp}"]
        if self.links:
            lines += ["", "é©—è­‰é€£çµï¼š"]
            for i, url in enumerate(self.links, 1):
                lines += [f"é€£çµ {i}ï¼š", f"<{url}>"]
        await private_response(interaction, "ðŸ“ æ‚¨çš„ç§äººéƒµä»¶", "\n".join(lines), "éƒµä»¶å…§å®¹.txt")

    async def on_error(self, interaction, error, item):
        log_failure("Chinese button", error)
        if not interaction.response.is_done():
            await interaction.response.send_message("æ“ä½œå¤±æ•—ï¼Œè«‹ç¨å¾Œå†è©¦ã€‚", ephemeral=True)


async def create_chinese_inbox(interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        async with create_lock:
            count = sum(i["user_id"] == interaction.user.id for i in active_inboxes.values())
            if count >= MAX_INBOXES_PER_USER:
                await interaction.edit_original_response(content="ä¿¡ç®±æ•¸é‡å·²é”ä¸Šé™ï¼Œè«‹å…ˆé—œé–‰ç¾æœ‰ä¿¡ç®±ã€‚")
                return
            inbox = await PROVIDERS["TempFastMail"].create()
            inbox.update(user_id=interaction.user.id,
                         channel_id=interaction.channel_id,
                         username=interaction.user.display_name,
                         avatar=str(interaction.user.display_avatar.url),
                         seen=set(), pending={}, closed=False, expired=False,
                         language="zh-TW")
            active_inboxes[("TempFastMail", inbox["uuid"])] = inbox
    except Exception as error:
        log_failure("Create localized inbox", error)
        await interaction.edit_original_response(content="âŒ å»ºç«‹ä¿¡ç®±å¤±æ•—ï¼Œè«‹ç¨å¾Œå†è©¦ã€‚")
        return
    await interaction.edit_original_response(
        content=f"âœ… å·²å»ºç«‹è‡¨æ™‚é›»å­éƒµä»¶åœ°å€ï¼š\n```\n{inbox['email']}\n```")
    embed = discord.Embed(title="ðŸ“© å·²å»ºç«‹æ–°ä¿¡ç®±", color=discord.Color.blue())
    embed.add_field(name="ðŸ‘¤ æ“æœ‰è€…", value=f"<@{inbox['user_id']}>", inline=False)
    embed.add_field(name="ðŸ“§ å—ä¿è­·çš„é›»å­éƒµä»¶åœ°å€",
                    value=f"`{mask_email(inbox['email'])}`", inline=False)
    embed.add_field(name="ðŸ“¡ ç‹€æ…‹", value="æ­£åœ¨ç­‰å¾…æ–°éƒµä»¶", inline=False)
    embed.set_author(name=inbox["username"], icon_url=inbox["avatar"])
    embed.set_thumbnail(url=inbox["avatar"])
    embed.set_footer(text="è‡¨æ™‚é›»å­éƒµä»¶")
    embed.timestamp = discord.utils.utcnow()
    try:
        channel = await get_channel(inbox["channel_id"])
        await channel.send(embed=embed, view=ChineseEmailView(inbox))
    except Exception as error:
        log_failure("Localized notification", error)


def profile(embed, inbox):
    embed.set_author(name=inbox["username"], icon_url=inbox["avatar"])
    embed.set_thumbnail(url=inbox["avatar"])
    embed.set_footer(text="Team Emails")
    embed.timestamp = discord.utils.utcnow()


async def get_channel(channel_id):
    return bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)


async def create_inbox(interaction, provider_name):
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
                    content="Inbox limit reached. Use /close first.")
                return
            inbox = await PROVIDERS[provider_name].create()
            inbox.update(user_id=interaction.user.id,
                         channel_id=interaction.channel_id,
                         username=interaction.user.display_name,
                         avatar=str(interaction.user.display_avatar.url),
                         seen=set(), pending={}, closed=False, expired=False)
            active_inboxes[(provider_name, inbox["uuid"])] = inbox
    except Exception as error:
        log_failure(f"Create {provider_name}", error)
        reason = str(error) if isinstance(error, ProviderError) else "Check Railway logs."
        try:
            await interaction.edit_original_response(content=f"âŒ {provider_name}: {reason}")
        except discord.HTTPException:
            pass
        return
    content = f"âœ… Your temporary email:\n```\n{inbox['email']}\n```"
    try:
        await interaction.edit_original_response(content=content)
        embed = discord.Embed(title="ðŸ“© New Email Created", color=discord.Color.blue())
        embed.add_field(name="ðŸ‘¤ Owner", value=f"<@{inbox['user_id']}>", inline=False)
        embed.add_field(name="ðŸ“§ Protected Email", value=f"`{mask_email(inbox['email'])}`", inline=False)
        embed.add_field(name="ðŸ“¡ Status", value="Waiting for emails", inline=False)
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


@bot.tree.command(name="å»ºç«‹ä¿¡ç®±", description="å»ºç«‹è‡¨æ™‚é›»å­éƒµä»¶ä¿¡ç®±")
async def create_traditional_chinese_email(interaction: discord.Interaction):
    await create_chinese_inbox(interaction)


@bot.tree.command(name="myemails", description="See your active inboxes privately")
async def myemails(interaction: discord.Interaction):
    emails = [i["email"] for i in active_inboxes.values()
              if i["user_id"] == interaction.user.id]
    await private_response(interaction, "ðŸ“§ Your Active Emails",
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
        f"âœ… Stopped monitoring {removed} inbox(es).", ephemeral=True)


@bot.tree.command(name="ping", description="Check bot connection")
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message(
        f"ðŸ“ Gateway latency: {bot.latency * 1000:.0f} ms", ephemeral=True)



async def notify_chinese(inbox, message):
    view = ChineseEmailView(inbox, message)
    if view.otp and view.links:
        title = "ðŸ” æ”¶åˆ°é©—è­‰ç¢¼èˆ‡é€£çµ"
    elif view.otp:
        title = "ðŸ” æ”¶åˆ°æ–°çš„é©—è­‰ç¢¼"
    elif view.links:
        title = "ðŸ”— æ”¶åˆ°éƒµä»¶é€£çµ"
    else:
        title = "ðŸ“¨ æ”¶åˆ°æ–°éƒµä»¶"
    embed = discord.Embed(title=title, color=discord.Color.blue())
    embed.add_field(name="ðŸ‘¤ æ“æœ‰è€…", value=f"<@{inbox['user_id']}>", inline=False)
    embed.add_field(name="ðŸ“§ å—ä¿è­·çš„é›»å­éƒµä»¶åœ°å€",
                    value=f"`{mask_email(inbox['email'])}`", inline=False)
    if view.otp:
        embed.add_field(name="ðŸ” éš±è—çš„é©—è­‰ç¢¼",
                        value=f"`{mask_otp(view.otp)}`", inline=False)
    if view.links:
        count = sum(is_verification_link(url) for url in view.links)
        embed.add_field(name="ðŸ”— åµæ¸¬åˆ°çš„é€£çµ",
                        value=f"å®‰å…¨é€£çµï¼š{len(view.links)} å€‹\nå¯èƒ½çš„é©—è­‰é€£çµï¼š{count} å€‹",
                        inline=False)
    embed.add_field(name="ðŸ“ éƒµä»¶å…§å®¹", value="è«‹æŒ‰ã€Œé¡¯ç¤ºéƒµä»¶å…§å®¹ã€æŸ¥çœ‹ã€‚", inline=False)
    embed.set_author(name=inbox["username"], icon_url=inbox["avatar"])
    embed.set_thumbnail(url=inbox["avatar"])
    embed.set_footer(text="è‡¨æ™‚é›»å­éƒµä»¶")
    embed.timestamp = discord.utils.utcnow()
    channel = await get_channel(inbox["channel_id"])
    if not inbox.get("closed"):
        await channel.send(embed=embed, view=view)

async def notify(inbox, message):
    if inbox.get("language") == "zh-TW":
        return await notify_chinese(inbox, message)
    view = EmailView(inbox, message)
    if view.otp and view.links:
        title, color = "ðŸ” OTP & Links Received", discord.Color.green()
    elif view.otp:
        title, color = "ðŸ” New OTP Received", discord.Color.green()
    elif view.links:
        title, color = "ðŸ”— Email Links Received", discord.Color.blue()
    else:
        title, color = "ðŸ“¨ New Email Received", discord.Color.orange()
    embed = discord.Embed(title=title, color=color)
    embed.add_field(name="ðŸ‘¤ Owner", value=f"<@{inbox['user_id']}>", inline=False)
    embed.add_field(name="ðŸ“§ Protected Email", value=f"`{mask_email(inbox['email'])}`", inline=False)
    if view.otp:
        embed.add_field(name="ðŸ” Protected OTP", value=f"`{mask_otp(view.otp)}`", inline=False)
    if view.links:
        count = sum(is_verification_link(url) for url in view.links)
        embed.add_field(name="ðŸ”— Links Detected",
                        value=f"{len(view.links)} HTTPS link(s)\n{count} possible verification link(s)", inline=False)
    embed.add_field(name="ðŸ“ Message", value="Press Show Text to read your email.", inline=False)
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
