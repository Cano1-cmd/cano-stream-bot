import os
import json
import time
import asyncio
from datetime import datetime, timezone
from typing import Optional, Tuple, List

import discord
from discord import app_commands
from dotenv import load_dotenv
import aiohttp

load_dotenv()

# ---------------- Discord config ----------------
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
GUILD_ID = int(os.getenv("GUILD_ID", "0"))
ANNOUNCE_CHANNEL_ID = int(os.getenv("ANNOUNCE_CHANNEL_ID", "0"))
LOG_CHANNEL_ID = int(os.getenv("LOG_CHANNEL_ID", "0"))

# ---------------- Twitch config ----------------
TWITCH_CLIENT_ID = os.getenv("TWITCH_CLIENT_ID", "").strip()
TWITCH_CLIENT_SECRET = os.getenv("TWITCH_CLIENT_SECRET", "").strip()
TWITCH_LOGIN = os.getenv("TWITCH_LOGIN", "").strip().lower()
CHECK_INTERVAL_SECONDS = int(os.getenv("CHECK_INTERVAL_SECONDS", "60"))

# ---------------- Mini-upgrade links ----------------
TIKTOK_URL = os.getenv("TIKTOK_URL", "").strip()
INSTAGRAM_URL = os.getenv("INSTAGRAM_URL", "").strip()
DISCORD_INVITE = os.getenv("DISCORD_INVITE", "").strip()

STATE_FILE = "canostream_state.json"

if not DISCORD_TOKEN:
    raise RuntimeError("DISCORD_TOKEN fehlt in .env")
if not (GUILD_ID and ANNOUNCE_CHANNEL_ID and LOG_CHANNEL_ID):
    raise RuntimeError("GUILD_ID / ANNOUNCE_CHANNEL_ID / LOG_CHANNEL_ID fehlt in .env")
if not (TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET and TWITCH_LOGIN):
    raise RuntimeError("TWITCH_CLIENT_ID / TWITCH_CLIENT_SECRET / TWITCH_LOGIN fehlt in .env")

TWITCH_URL = f"https://twitch.tv/{TWITCH_LOGIN}"

intents = discord.Intents.default()

# ---------------- Helpers ----------------
def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

def load_state() -> dict:
    if not os.path.exists(STATE_FILE):
        return {}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def save_state(state: dict) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)

def is_adminish(member: discord.Member) -> bool:
    p = member.guild_permissions
    return p.administrator or p.manage_guild

def twitch_thumbnail_url(template: str, w: int = 1280, h: int = 720) -> str:
    # Twitch returns template like: https://.../live_user_xxx-{width}x{height}.jpg
    return template.replace("{width}", str(w)).replace("{height}", str(h))

def ts_from_iso8601(iso_str: str) -> Optional[int]:
    # Example: "2024-01-01T12:34:56Z"
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        return int(dt.timestamp())
    except Exception:
        return None

# ---------------- Twitch API ----------------
class TwitchClient:
    def __init__(self, session: aiohttp.ClientSession):
        self.session = session
        self.access_token: Optional[str] = None
        self.token_expiry: float = 0.0  # epoch seconds

    async def _get_app_token(self) -> str:
        now = time.time()
        if self.access_token and now < (self.token_expiry - 60):
            return self.access_token

        url = "https://id.twitch.tv/oauth2/token"
        params = {
            "client_id": TWITCH_CLIENT_ID,
            "client_secret": TWITCH_CLIENT_SECRET,
            "grant_type": "client_credentials",
        }
        async with self.session.post(url, params=params) as resp:
            data = await resp.json()
            if resp.status != 200:
                raise RuntimeError(f"Twitch token error {resp.status}: {data}")

            self.access_token = data["access_token"]
            self.token_expiry = now + int(data.get("expires_in", 3600))
            return self.access_token

    async def _headers(self) -> dict:
        token = await self._get_app_token()
        return {"Client-ID": TWITCH_CLIENT_ID, "Authorization": f"Bearer {token}"}

    async def get_user(self, login: str) -> Optional[dict]:
        """Returns Twitch user dict containing id, display_name, profile_image_url, etc."""
        url = "https://api.twitch.tv/helix/users"
        async with self.session.get(url, headers=await self._headers(), params={"login": login}) as resp:
            data = await resp.json()
            if resp.status != 200:
                raise RuntimeError(f"Twitch users error {resp.status}: {data}")
            arr = data.get("data", [])
            return arr[0] if arr else None

    async def get_stream(self, user_id: str) -> Optional[dict]:
        url = "https://api.twitch.tv/helix/streams"
        async with self.session.get(url, headers=await self._headers(), params={"user_id": user_id}) as resp:
            data = await resp.json()
            if resp.status != 200:
                raise RuntimeError(f"Twitch streams error {resp.status}: {data}")
            arr = data.get("data", [])
            return arr[0] if arr else None


# ---------------- Discord Bot ----------------
class CanoStream(discord.Client):
    def __init__(self):
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

        self.http_session: Optional[aiohttp.ClientSession] = None
        self.twitch: Optional[TwitchClient] = None

        # Twitch channel info cache
        self.twitch_user_id: Optional[str] = None
        self.twitch_display_name: str = TWITCH_LOGIN
        self.twitch_profile_image_url: Optional[str] = None

        self.bg_task: Optional[asyncio.Task] = None

        # Presence rotation
        self.presence_task: Optional[asyncio.Task] = None
        self.presence_index: int = 0
        self.current_live: bool = False

    async def setup_hook(self):
        # Fast sync to your server
        guild_obj = discord.Object(id=GUILD_ID)
        self.tree.copy_global_to(guild=guild_obj)
        await self.tree.sync(guild=guild_obj)

        # HTTP + Twitch
        self.http_session = aiohttp.ClientSession()
        self.twitch = TwitchClient(self.http_session)

        # Fetch user info once (display name, avatar)
        user = await self.twitch.get_user(TWITCH_LOGIN)
        if not user:
            raise RuntimeError(f"Twitch user not found: {TWITCH_LOGIN}")

        self.twitch_user_id = user["id"]
        self.twitch_display_name = user.get("display_name") or TWITCH_LOGIN
        self.twitch_profile_image_url = user.get("profile_image_url")

        # Tasks
        self.bg_task = asyncio.create_task(self.twitch_loop())
        self.presence_task = asyncio.create_task(self.presence_loop())

    async def close(self):
        if self.bg_task:
            self.bg_task.cancel()
        if self.presence_task:
            self.presence_task.cancel()
        if self.http_session:
            await self.http_session.close()
        await super().close()

    def _get_text_channel(self, guild: discord.Guild, channel_id: int) -> Optional[discord.TextChannel]:
        ch = guild.get_channel(channel_id)
        return ch if isinstance(ch, discord.TextChannel) else None

    async def log(self, guild: discord.Guild, title: str, description: str, color: int = 0x2B2D31):
        ch = self._get_text_channel(guild, LOG_CHANNEL_ID)
        if not ch:
            return
        embed = discord.Embed(title=title, description=description, color=color)
        embed.set_footer(text=f"CanoStream Logs • {utc_stamp()}")
        try:
            await ch.send(embed=embed)
        except Exception:
            pass

    async def announce(self, guild: discord.Guild, content: str, embed: Optional[discord.Embed] = None):
        ch = self._get_text_channel(guild, ANNOUNCE_CHANNEL_ID)
        if not ch:
            await self.log(guild, "❌ Announce fehlgeschlagen", "Announcement Channel nicht gefunden.", 0xED4245)
            return
        try:
            await ch.send(content=content, embed=embed)  # content enthält @everyone
        except Exception as e:
            await self.log(guild, "❌ Announce Send Error", f"Error: `{e}`", 0xED4245)

    async def presence_loop(self):
        """Rotiert den Status alle 20 Sekunden. LIVE = lila Streaming Status."""
        await self.wait_until_ready()
        guild = self.get_guild(GUILD_ID)
        if guild:
            await self.log(guild, "🎛️ Presence Rotation", "Status-Rotation gestartet (alle 20s).", 0x57F287)

        offline_rot: List[Tuple[str, str]] = [
            ("watching", f"wartet auf den nächsten Stream 👀 • {TWITCH_URL}"),
            ("playing",  "Discord Community 💬"),
            ("watching", f"Folgt auf Twitch 👉 {TWITCH_URL}"),
        ]
        if TIKTOK_URL:
            offline_rot.append(("watching", f"TikTok Clips 🎵 • {TIKTOK_URL}"))
        if INSTAGRAM_URL:
            offline_rot.append(("watching", f"Insta Updates 📸 • {INSTAGRAM_URL}"))
        if DISCORD_INVITE:
            offline_rot.append(("playing",  f"Join Discord 💬 • {DISCORD_INVITE}"))

        live_rot = [
            "Cano_TV ist LIVE 🔴",
            "Jetzt live auf Twitch 👀",
            "Drop ein Follow 💜",
        ]

        while not self.is_closed():
            try:
                if self.current_live:
                    text = live_rot[self.presence_index % len(live_rot)]
                    activity = discord.Streaming(name=f"{text} • {TWITCH_URL}", url=TWITCH_URL)
                    await self.change_presence(activity=activity, status=discord.Status.online)
                else:
                    kind, text = offline_rot[self.presence_index % len(offline_rot)]
                    if kind == "playing":
                        await self.change_presence(activity=discord.Game(name=text), status=discord.Status.idle)
                    else:
                        await self.change_presence(activity=discord.Activity(type=discord.ActivityType.watching, name=text),
                                                   status=discord.Status.idle)
                self.presence_index += 1
            except asyncio.CancelledError:
                return
            except Exception:
                pass

            await asyncio.sleep(20)

    def build_official_twitch_embed(self, stream: dict) -> discord.Embed:
        """
        'Official' style embed:
        - Author with channel name + avatar
        - Title = stream title
        - Fields: Game, Viewers, Started
        - Image = twitch thumbnail
        """
        title = stream.get("title", "LIVE")
        game = stream.get("game_name", "—")
        viewers = stream.get("viewer_count", 0)
        started_at = stream.get("started_at", "")
        started_ts = ts_from_iso8601(started_at)

        thumb_template = stream.get("thumbnail_url", "")
        thumb = twitch_thumbnail_url(thumb_template, 1280, 720) if thumb_template else None
        # prevent Discord caching the same image forever: add a cache buster
        if thumb:
            thumb = f"{thumb}?cb={int(time.time())}"

        embed = discord.Embed(
            title=title,
            url=TWITCH_URL,
            description="",
            color=0x9146FF,  # Twitch purple
        )

        # Author section like "official"
        if self.twitch_profile_image_url:
            embed.set_author(
                name=f"{self.twitch_display_name} • LIVE auf Twitch",
                url=TWITCH_URL,
                icon_url=self.twitch_profile_image_url,
            )
        else:
            embed.set_author(name=f"{self.twitch_display_name} • LIVE auf Twitch", url=TWITCH_URL)

        embed.add_field(name="🎮 Spiel", value=game, inline=True)
        embed.add_field(name="👀 Viewer", value=str(viewers), inline=True)
        if started_ts:
            embed.add_field(name="⏱️ Gestartet", value=f"<t:{started_ts}:R>", inline=True)

        if thumb:
            embed.set_image(url=thumb)

        embed.set_footer(text="CanoStream • Twitch Live")
        return embed

    async def twitch_loop(self):
        await self.wait_until_ready()
        guild = self.get_guild(GUILD_ID)
        if guild is None:
            return

        state = load_state()
        last_live = bool(state.get("last_live", False))
        last_stream_id = state.get("last_stream_id")

        # initial check just to set live flag (no spam)
        try:
            assert self.twitch is not None and self.twitch_user_id is not None
            stream = await self.twitch.get_stream(self.twitch_user_id)
            self.current_live = stream is not None
        except Exception:
            self.current_live = False

        await self.log(
            guild,
            "✅ CanoStream gestartet",
            f"Twitch: **{self.twitch_display_name}** (`{TWITCH_LOGIN}`)\n"
            f"Announce: <#{ANNOUNCE_CHANNEL_ID}>\nLogs: <#{LOG_CHANNEL_ID}>\n"
            f"Interval: **{max(30, CHECK_INTERVAL_SECONDS)}s**",
            0x57F287,
        )

        while not self.is_closed():
            try:
                assert self.twitch is not None and self.twitch_user_id is not None
                stream = await self.twitch.get_stream(self.twitch_user_id)
                is_live = stream is not None
                self.current_live = is_live

                if is_live:
                    stream_id = stream.get("id")
                    # announce only on offline->live OR new stream id
                    if (not last_live) or (stream_id and stream_id != last_stream_id):
                        embed = self.build_official_twitch_embed(stream)

                        await self.announce(
                            guild,
                            content=f"@everyone 🔴 **{self.twitch_display_name}** ist jetzt LIVE! {TWITCH_URL}",
                            embed=embed,
                        )

                        await self.log(
                            guild,
                            "🔔 Twitch LIVE Announcement",
                            f"Stream ID: `{stream_id}`\nTitle: **{stream.get('title','')}**\nGame: **{stream.get('game_name','—')}**\n"
                            f"Viewers: **{stream.get('viewer_count', 0)}**",
                            0x9146FF,
                        )

                        last_live = True
                        last_stream_id = stream_id
                        state["last_live"] = True
                        state["last_stream_id"] = stream_id
                        save_state(state)

                else:
                    if last_live:
                        await self.log(guild, "⚫ Twitch OFFLINE", f"**{self.twitch_display_name}** ist offline.", 0xFEE75C)
                    last_live = False
                    state["last_live"] = False
                    save_state(state)

            except asyncio.CancelledError:
                return
            except Exception as e:
                await self.log(guild, "⚠️ Twitch Loop Error", f"Error: `{e}`", 0xFEE75C)

            await asyncio.sleep(max(30, CHECK_INTERVAL_SECONDS))


bot = CanoStream()

# ---------------- Slash command: /announce ----------------
@bot.tree.command(name="announce", description="Postet ein Announcement (pingt @everyone).")
@app_commands.describe(text="Text fürs Announcement")
async def announce_cmd(interaction: discord.Interaction, text: str):
    if not interaction.guild:
        return await interaction.response.send_message("Nur im Server nutzbar.", ephemeral=True)

    guild = interaction.guild
    invoker: discord.Member = interaction.user  # type: ignore

    if not is_adminish(invoker):
        await bot.log(
            guild,
            "🚫 Unautorisierter /announce",
            f"User: {invoker.mention} (`{invoker.id}`)\nText: {text}",
            0xED4245,
        )
        return await interaction.response.send_message("❌ Kein Zugriff.", ephemeral=True)

    embed = discord.Embed(description=text, color=0x5865F2)
    embed.set_footer(text=f"Announcement von {invoker.display_name}")

    await bot.announce(guild, content="@everyone 📢 **Announcement**", embed=embed)

    await bot.log(
        guild,
        "📢 Announcement gepostet",
        f"Invoker: {invoker.mention} (`{invoker.id}`)\nChannel: <#{ANNOUNCE_CHANNEL_ID}>\nText: {text}",
        0x57F287,
    )

    await interaction.response.send_message("✅ Gepostet.", ephemeral=True)

@bot.event
async def on_ready():
    g = bot.get_guild(GUILD_ID)
    print(f"✅ CanoStream online als {bot.user}")
    if g:
        await bot.log(g, "✅ Bot Online", f"Logged in als **{bot.user}**", 0x57F287)

bot.run(DISCORD_TOKEN)