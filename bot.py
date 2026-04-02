"""
╔══════════════════════════════════════════════════════════════╗
║              ADVANCED DISCORD BOT — bot.py                  ║
║  Features: Tickets · AutoMod · Panels · Welcome · Counter   ║
╚══════════════════════════════════════════════════════════════╝

SETUP INSTRUCTIONS
──────────────────
1. Install dependencies:
       pip install discord.py python-dotenv

2. Create a .env file in the same directory:
       DISCORD_TOKEN=your_bot_token_here

3. Edit config.json (auto-created on first run) to set:
       - welcome_channel_id
       - welcome_message
       - welcome_emoji
       - staff_role_id
       - log_channel_id
       - ticket_category_id

4. Run the bot:
       python bot.py

REQUIREMENTS
────────────
  Python 3.10+
  discord.py >= 2.3.0
  python-dotenv >= 1.0.0
"""

import discord
from discord import app_commands, ui
from discord.ext import commands, tasks
import json
import os
import asyncio
import datetime
import re
from dotenv import load_dotenv

# ──────────────────────────────────────────────
#  LOAD ENVIRONMENT & CONFIG
# ──────────────────────────────────────────────

load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")

CONFIG_FILE = "config.json"

DEFAULT_CONFIG = {
    "welcome_channel_id": 0,          # Channel ID for welcome messages
    "welcome_message": "Welcome to the server, {user}! 🎉 We're glad to have you here.",
    "welcome_emoji": "👋",
    "staff_role_id": 0,               # Staff/mod role ID
    "log_channel_id": 0,              # Moderation + ticket log channel ID
    "ticket_category_id": 0,          # Category where ticket channels are created
    "member_counter_channel_id": 0,   # Voice channel used as live counter
    "banned_words": ["badword1", "badword2", "spam"],  # Customise this list
    "anti_link": True,                # Toggle link filtering on/off
    "anti_spam_threshold": 5,         # Messages per 5-second window to trigger mute
    "announcement_channel_id": 0      # Default channel for /announce
}

def load_config() -> dict:
    """Load config from file, creating it with defaults if missing."""
    if not os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, "w") as f:
            json.dump(DEFAULT_CONFIG, f, indent=4)
        print(f"[CONFIG] Created {CONFIG_FILE}. Please fill in your IDs and restart.")
    with open(CONFIG_FILE) as f:
        data = json.load(f)
    # Merge in any new keys from DEFAULT_CONFIG
    changed = False
    for k, v in DEFAULT_CONFIG.items():
        if k not in data:
            data[k] = v
            changed = True
    if changed:
        save_config(data)
    return data

def save_config(cfg: dict):
    """Persist config changes to disk."""
    with open(CONFIG_FILE, "w") as f:
        json.dump(cfg, f, indent=4)

config = load_config()

# ──────────────────────────────────────────────
#  BOT SETUP
# ──────────────────────────────────────────────

intents = discord.Intents.all()
bot = commands.Bot(command_prefix="!", intents=intents)

# Spam tracking: {user_id: [timestamp, ...]}
spam_tracker: dict[int, list[float]] = {}


# ══════════════════════════════════════════════
#  HELPER UTILITIES
# ══════════════════════════════════════════════

def embed(
    title: str = "",
    description: str = "",
    color: discord.Color = discord.Color.blurple(),
    footer: str = "",
    fields: list[tuple] = None,
) -> discord.Embed:
    """Build a clean, consistent embed."""
    e = discord.Embed(title=title, description=description, color=color,
                      timestamp=datetime.datetime.utcnow())
    if footer:
        e.set_footer(text=footer)
    for name, value, inline in (fields or []):
        e.add_field(name=name, value=value, inline=inline)
    return e


async def get_log_channel(guild: discord.Guild) -> discord.TextChannel | None:
    cid = config.get("log_channel_id", 0)
    return guild.get_channel(cid) if cid else None


def is_staff(interaction: discord.Interaction) -> bool:
    """Return True if the invoking user has the staff role or administrator."""
    if interaction.user.guild_permissions.administrator:
        return True
    staff_id = config.get("staff_role_id", 0)
    return any(r.id == staff_id for r in interaction.user.roles)


# ══════════════════════════════════════════════
#  SECTION 1 — 🎫 TICKET SYSTEM
# ══════════════════════════════════════════════

class CloseTicketView(ui.View):
    """Persistent view with a 'Close Ticket' button inside ticket channels."""

    def __init__(self):
        super().__init__(timeout=None)  # Persistent — survives restarts

    @ui.button(label="🔒 Close Ticket", style=discord.ButtonStyle.danger,
               custom_id="close_ticket")
    async def close_ticket(self, interaction: discord.Interaction, button: ui.Button):
        channel = interaction.channel
        guild = interaction.guild

        # Confirm close
        confirm_embed = embed(
            title="Close Ticket?",
            description="This ticket will be closed and the channel deleted.",
            color=discord.Color.orange()
        )
        await interaction.response.send_message(embed=confirm_embed, ephemeral=True)

        # Log to log channel
        log_ch = await get_log_channel(guild)
        if log_ch:
            log_embed = embed(
                title="🎫 Ticket Closed",
                description=f"Ticket `{channel.name}` was closed by {interaction.user.mention}.",
                color=discord.Color.red(),
                footer="Ticket System"
            )
            await log_ch.send(embed=log_embed)

        await asyncio.sleep(3)
        try:
            await channel.delete(reason=f"Ticket closed by {interaction.user}")
        except discord.HTTPException:
            pass


class OpenTicketView(ui.View):
    """Persistent view shown in the panel for opening a new ticket."""

    def __init__(self):
        super().__init__(timeout=None)

    @ui.button(label="🎫 Open a Ticket", style=discord.ButtonStyle.green,
               custom_id="open_ticket")
    async def open_ticket(self, interaction: discord.Interaction, button: ui.Button):
        guild = interaction.guild
        user = interaction.user
        cfg = config

        # Prevent duplicate tickets
        existing = discord.utils.get(guild.text_channels,
                                     name=f"ticket-{user.name.lower()}")
        if existing:
            await interaction.response.send_message(
                f"You already have an open ticket: {existing.mention}", ephemeral=True)
            return

        # Determine category
        cat_id = cfg.get("ticket_category_id", 0)
        category = guild.get_channel(cat_id) if cat_id else None

        # Build permission overwrites
        staff_role = guild.get_role(cfg.get("staff_role_id", 0))
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            user: discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                              read_message_history=True),
        }
        if staff_role:
            overwrites[staff_role] = discord.PermissionOverwrite(
                view_channel=True, send_messages=True, read_message_history=True)

        try:
            channel = await guild.create_text_channel(
                name=f"ticket-{user.name.lower()}",
                category=category,
                overwrites=overwrites,
                topic=f"Support ticket for {user} (ID: {user.id})"
            )
        except discord.Forbidden:
            await interaction.response.send_message(
                "❌ Missing permissions to create ticket channel.", ephemeral=True)
            return

        # Welcome message inside the ticket
        ticket_embed = embed(
            title="🎫 Support Ticket",
            description=(
                f"Hello {user.mention}! A staff member will be with you shortly.\n\n"
                "Please describe your issue in detail."
            ),
            color=discord.Color.green(),
            footer="Use the button below to close the ticket."
        )
        await channel.send(embed=ticket_embed, view=CloseTicketView())
        await interaction.response.send_message(
            f"✅ Your ticket has been created: {channel.mention}", ephemeral=True)


# ══════════════════════════════════════════════
#  SECTION 2 — 🛡️ AUTO-MODERATION
# ══════════════════════════════════════════════

URL_PATTERN = re.compile(
    r"(https?://|www\.)\S+", re.IGNORECASE
)

async def handle_automod(message: discord.Message):
    """Check message against all automod rules."""
    if message.author.bot:
        return
    if not message.guild:
        return

    cfg = config
    content_lower = message.content.lower()
    guild = message.guild
    author = message.author

    # ── Banned words ──
    for word in cfg.get("banned_words", []):
        if word.lower() in content_lower:
            await message.delete()
            await log_mod_action(guild, "🚫 Banned Word", author,
                                 f"Deleted message containing: `{word}`")
            try:
                await author.send(embed=embed(
                    title="Message Removed",
                    description=f"Your message was removed for containing a banned word.",
                    color=discord.Color.red()
                ))
            except discord.Forbidden:
                pass
            return

    # ── Anti-link ──
    if cfg.get("anti_link", True):
        # Exempt admins/staff
        if not (author.guild_permissions.administrator or
                any(r.id == cfg.get("staff_role_id", 0) for r in author.roles)):
            if URL_PATTERN.search(message.content):
                await message.delete()
                await log_mod_action(guild, "🔗 Anti-Link", author,
                                     "Deleted message containing a link.")
                return

    # ── Anti-spam ──
    now = asyncio.get_event_loop().time()
    uid = author.id
    spam_tracker.setdefault(uid, [])
    spam_tracker[uid] = [t for t in spam_tracker[uid] if now - t < 5]
    spam_tracker[uid].append(now)

    threshold = cfg.get("anti_spam_threshold", 5)
    if len(spam_tracker[uid]) >= threshold:
        spam_tracker[uid] = []
        timeout_duration = datetime.timedelta(minutes=5)
        try:
            await author.timeout(timeout_duration, reason="Anti-spam: sending too fast")
            await log_mod_action(guild, "⏱️ Anti-Spam Timeout", author,
                                 f"Timed out for 5 minutes (spam threshold: {threshold} msgs/5s).")
        except discord.Forbidden:
            pass


async def log_mod_action(guild: discord.Guild, action: str,
                         target: discord.Member, reason: str):
    """Send a moderation log embed to the log channel."""
    log_ch = await get_log_channel(guild)
    if not log_ch:
        return
    e = embed(
        title=f"Moderation Action — {action}",
        description=f"**User:** {target.mention} (`{target.id}`)\n**Reason:** {reason}",
        color=discord.Color.orange(),
        footer="AutoMod"
    )
    await log_ch.send(embed=e)


# ══════════════════════════════════════════════
#  SECTION 3 — 📊 PANEL SYSTEM
# ══════════════════════════════════════════════

class PanelView(ui.View):
    """Interactive server panel with multiple action buttons."""

    def __init__(self):
        super().__init__(timeout=None)

    @ui.button(label="🎫 Open Ticket", style=discord.ButtonStyle.green,
               custom_id="panel_ticket")
    async def panel_ticket(self, interaction: discord.Interaction, button: ui.Button):
        # Delegate to the ticket opener
        view = OpenTicketView()
        await view.open_ticket(interaction, button)

    @ui.button(label="ℹ️ Server Info", style=discord.ButtonStyle.blurple,
               custom_id="panel_serverinfo")
    async def panel_serverinfo(self, interaction: discord.Interaction, button: ui.Button):
        guild = interaction.guild
        e = embed(
            title=f"📊 {guild.name}",
            color=discord.Color.blurple(),
            fields=[
                ("👥 Members", str(guild.member_count), True),
                ("📅 Created", guild.created_at.strftime("%Y-%m-%d"), True),
                ("🌍 Region", str(guild.preferred_locale), True),
                ("💎 Boost Level", str(guild.premium_tier), True),
                ("📣 Channels", str(len(guild.channels)), True),
                ("🔐 Roles", str(len(guild.roles)), True),
            ]
        )
        if guild.icon:
            e.set_thumbnail(url=guild.icon.url)
        await interaction.response.send_message(embed=e, ephemeral=True)

    @ui.button(label="📜 Rules", style=discord.ButtonStyle.secondary,
               custom_id="panel_rules")
    async def panel_rules(self, interaction: discord.Interaction, button: ui.Button):
        e = embed(
            title="📜 Server Rules",
            description=(
                "**1.** Be respectful to all members.\n"
                "**2.** No spam, excessive caps, or flooding.\n"
                "**3.** No NSFW content outside designated channels.\n"
                "**4.** No advertising without permission.\n"
                "**5.** Follow Discord's Terms of Service.\n\n"
                "*Breaking rules may result in a mute, kick, or ban.*"
            ),
            color=discord.Color.gold()
        )
        await interaction.response.send_message(embed=e, ephemeral=True)


# ══════════════════════════════════════════════
#  SECTION 4 — 👋 WELCOME SYSTEM
# ══════════════════════════════════════════════

@bot.event
async def on_member_join(member: discord.Member):
    """Send a welcome message and auto-react when a new member joins."""
    cfg = config
    ch_id = cfg.get("welcome_channel_id", 0)
    if not ch_id:
        return

    channel = member.guild.get_channel(ch_id)
    if not channel:
        return

    # Format the welcome message (supports {user} and {server} placeholders)
    msg_text = (cfg.get("welcome_message", DEFAULT_CONFIG["welcome_message"])
                .replace("{user}", member.mention)
                .replace("{server}", member.guild.name))

    welcome_embed = embed(
        title="👋 Welcome!",
        description=msg_text,
        color=discord.Color.green(),
        fields=[
            ("Account Created", member.created_at.strftime("%Y-%m-%d"), True),
            ("Member #", str(member.guild.member_count), True),
        ]
    )
    if member.display_avatar:
        welcome_embed.set_thumbnail(url=member.display_avatar.url)

    try:
        sent = await channel.send(embed=welcome_embed)
        emoji = cfg.get("welcome_emoji", "👋")
        await sent.add_reaction(emoji)
    except (discord.Forbidden, discord.HTTPException):
        pass


# ══════════════════════════════════════════════
#  SECTION 5 — 📈 LIVE MEMBER COUNTER
# ══════════════════════════════════════════════

@tasks.loop(minutes=5)
async def update_member_counter():
    """Update the live member counter channel every 5 minutes."""
    cfg = config
    ch_id = cfg.get("member_counter_channel_id", 0)
    if not ch_id:
        return

    for guild in bot.guilds:
        channel = guild.get_channel(ch_id)
        if not channel:
            continue

        online = sum(1 for m in guild.members
                     if m.status != discord.Status.offline and not m.bot)
        new_name = f"🟢 Online: {online}"

        try:
            if channel.name != new_name:
                await channel.edit(name=new_name, reason="Live member counter update")
        except discord.Forbidden:
            print(f"[Counter] Missing permission to rename channel in {guild.name}")
        except discord.HTTPException as e:
            print(f"[Counter] Rate limited or error: {e}")


@update_member_counter.before_loop
async def before_counter():
    await bot.wait_until_ready()


# ══════════════════════════════════════════════
#  SECTION 6 — ⚙️ SLASH COMMANDS
# ══════════════════════════════════════════════

tree = bot.tree  # Shorthand for app_commands.CommandTree


# ── /ping ──────────────────────────────────────
@tree.command(name="ping", description="Check bot latency.")
async def ping(interaction: discord.Interaction):
    latency_ms = round(bot.latency * 1000)
    color = (discord.Color.green() if latency_ms < 100
             else discord.Color.orange() if latency_ms < 200
             else discord.Color.red())
    await interaction.response.send_message(embed=embed(
        title="🏓 Pong!",
        description=f"Websocket latency: **{latency_ms}ms**",
        color=color
    ))


# ── /userinfo ──────────────────────────────────
@tree.command(name="userinfo", description="Show info about a user.")
@app_commands.describe(member="The member to look up (defaults to yourself).")
async def userinfo(interaction: discord.Interaction,
                   member: discord.Member = None):
    member = member or interaction.user
    roles = [r.mention for r in reversed(member.roles) if r.name != "@everyone"]
    e = embed(
        title=f"👤 {member}",
        color=member.color,
        fields=[
            ("ID", str(member.id), True),
            ("Nickname", member.nick or "None", True),
            ("Bot?", "Yes" if member.bot else "No", True),
            ("Joined Server", member.joined_at.strftime("%Y-%m-%d") if member.joined_at else "?", True),
            ("Account Created", member.created_at.strftime("%Y-%m-%d"), True),
            ("Top Role", member.top_role.mention, True),
            (f"Roles ({len(roles)})", " ".join(roles[:10]) or "None", False),
        ]
    )
    e.set_thumbnail(url=member.display_avatar.url)
    await interaction.response.send_message(embed=e)


# ── /serverinfo ────────────────────────────────
@tree.command(name="serverinfo", description="Display information about this server.")
async def serverinfo(interaction: discord.Interaction):
    guild = interaction.guild
    e = embed(
        title=f"🌐 {guild.name}",
        color=discord.Color.blurple(),
        footer=f"ID: {guild.id}",
        fields=[
            ("Owner", f"<@{guild.owner_id}>", True),
            ("Members", str(guild.member_count), True),
            ("Channels", str(len(guild.channels)), True),
            ("Roles", str(len(guild.roles)), True),
            ("Boost Level", f"Level {guild.premium_tier} ({guild.premium_subscription_count} boosts)", True),
            ("Created", guild.created_at.strftime("%Y-%m-%d"), True),
            ("Verification", str(guild.verification_level).title(), True),
            ("Emojis", str(len(guild.emojis)), True),
        ]
    )
    if guild.icon:
        e.set_thumbnail(url=guild.icon.url)
    if guild.banner:
        e.set_image(url=guild.banner.url)
    await interaction.response.send_message(embed=e)


# ── /clear ─────────────────────────────────────
@tree.command(name="clear", description="Bulk delete messages. (Staff only)")
@app_commands.describe(amount="Number of messages to delete (1–100).")
async def clear(interaction: discord.Interaction, amount: int):
    if not is_staff(interaction):
        await interaction.response.send_message("❌ You need the Staff role.", ephemeral=True)
        return
    if not 1 <= amount <= 100:
        await interaction.response.send_message("❌ Amount must be between 1 and 100.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)
    deleted = await interaction.channel.purge(limit=amount)
    await interaction.followup.send(embed=embed(
        title="🗑️ Cleared",
        description=f"Deleted **{len(deleted)}** messages.",
        color=discord.Color.green()
    ), ephemeral=True)


# ── /announce ──────────────────────────────────
@tree.command(name="announce", description="Send an announcement embed. (Staff only)")
@app_commands.describe(
    title="Announcement title.",
    message="Announcement body.",
    channel="Channel to post in (defaults to current)."
)
async def announce(interaction: discord.Interaction, title: str, message: str,
                   channel: discord.TextChannel = None):
    if not is_staff(interaction):
        await interaction.response.send_message("❌ Staff only.", ephemeral=True)
        return

    target = channel or interaction.channel
    e = embed(
        title=f"📢 {title}",
        description=message,
        color=discord.Color.gold(),
        footer=f"Announced by {interaction.user}"
    )
    await target.send(embed=e)
    await interaction.response.send_message("✅ Announcement sent!", ephemeral=True)


# ── /lock ──────────────────────────────────────
@tree.command(name="lock", description="Lock a channel so members can't send messages. (Staff only)")
@app_commands.describe(channel="Channel to lock (defaults to current).")
async def lock(interaction: discord.Interaction, channel: discord.TextChannel = None):
    if not is_staff(interaction):
        await interaction.response.send_message("❌ Staff only.", ephemeral=True)
        return

    target = channel or interaction.channel
    overwrite = target.overwrites_for(interaction.guild.default_role)
    overwrite.send_messages = False
    await target.set_permissions(interaction.guild.default_role, overwrite=overwrite)
    await interaction.response.send_message(embed=embed(
        title="🔒 Channel Locked",
        description=f"{target.mention} has been locked.",
        color=discord.Color.red()
    ))


# ── /unlock ────────────────────────────────────
@tree.command(name="unlock", description="Unlock a channel. (Staff only)")
@app_commands.describe(channel="Channel to unlock (defaults to current).")
async def unlock(interaction: discord.Interaction, channel: discord.TextChannel = None):
    if not is_staff(interaction):
        await interaction.response.send_message("❌ Staff only.", ephemeral=True)
        return

    target = channel or interaction.channel
    overwrite = target.overwrites_for(interaction.guild.default_role)
    overwrite.send_messages = True
    await target.set_permissions(interaction.guild.default_role, overwrite=overwrite)
    await interaction.response.send_message(embed=embed(
        title="🔓 Channel Unlocked",
        description=f"{target.mention} has been unlocked.",
        color=discord.Color.green()
    ))


# ── /panel ─────────────────────────────────────
@tree.command(name="panel", description="Post the interactive server panel. (Admin only)")
async def panel(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message("❌ Admins only.", ephemeral=True)
        return

    e = embed(
        title="🌟 Welcome to the Server!",
        description=(
            "Use the buttons below to navigate the server.\n\n"
            "🎫 **Open Ticket** — Get help from staff.\n"
            "ℹ️ **Server Info** — View server statistics.\n"
            "📜 **Rules** — Read the server rules."
        ),
        color=discord.Color.blurple(),
        footer="Interactive Server Panel"
    )
    guild = interaction.guild
    if guild.icon:
        e.set_thumbnail(url=guild.icon.url)

    await interaction.channel.send(embed=e, view=PanelView())
    await interaction.response.send_message("✅ Panel sent!", ephemeral=True)


# ── /setup_counter ─────────────────────────────
@tree.command(name="setup_counter",
              description="Create the live member counter channel. (Admin only)")
async def setup_counter(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message("❌ Admins only.", ephemeral=True)
        return

    guild = interaction.guild
    admin_role = discord.utils.get(guild.roles, permissions=discord.Permissions(administrator=True))

    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        guild.me: discord.PermissionOverwrite(view_channel=True, manage_channels=True),
    }
    if admin_role:
        overwrites[admin_role] = discord.PermissionOverwrite(view_channel=True)

    online = sum(1 for m in guild.members
                 if m.status != discord.Status.offline and not m.bot)
    channel = await guild.create_voice_channel(
        name=f"🟢 Online: {online}",
        overwrites=overwrites,
        reason="Live member counter setup"
    )

    # Save channel ID
    config["member_counter_channel_id"] = channel.id
    save_config(config)

    await interaction.response.send_message(embed=embed(
        title="📈 Counter Created",
        description=f"Live member counter: {channel.mention}\nUpdates every 5 minutes.",
        color=discord.Color.green()
    ), ephemeral=True)


# ── /warn ──────────────────────────────────────
@tree.command(name="warn", description="Warn a user. (Staff only)")
@app_commands.describe(member="Member to warn.", reason="Reason for the warning.")
async def warn(interaction: discord.Interaction, member: discord.Member, reason: str):
    if not is_staff(interaction):
        await interaction.response.send_message("❌ Staff only.", ephemeral=True)
        return

    try:
        await member.send(embed=embed(
            title="⚠️ Warning",
            description=f"You have been warned in **{interaction.guild.name}**.\n**Reason:** {reason}",
            color=discord.Color.yellow()
        ))
    except discord.Forbidden:
        pass

    await log_mod_action(interaction.guild, "⚠️ Warning", member,
                         f"Warned by {interaction.user}: {reason}")
    await interaction.response.send_message(embed=embed(
        title="⚠️ User Warned",
        description=f"{member.mention} has been warned.\n**Reason:** {reason}",
        color=discord.Color.yellow()
    ))


# ── /timeout ───────────────────────────────────
@tree.command(name="timeout", description="Timeout a user. (Staff only)")
@app_commands.describe(member="Member to timeout.", minutes="Duration in minutes.",
                       reason="Reason.")
async def timeout_cmd(interaction: discord.Interaction, member: discord.Member,
                      minutes: int, reason: str = "No reason provided"):
    if not is_staff(interaction):
        await interaction.response.send_message("❌ Staff only.", ephemeral=True)
        return

    try:
        await member.timeout(datetime.timedelta(minutes=minutes), reason=reason)
        await log_mod_action(interaction.guild, f"⏱️ Timeout ({minutes}m)", member, reason)
        await interaction.response.send_message(embed=embed(
            title="⏱️ User Timed Out",
            description=f"{member.mention} was timed out for **{minutes} minutes**.\n**Reason:** {reason}",
            color=discord.Color.orange()
        ))
    except discord.Forbidden:
        await interaction.response.send_message("❌ Missing permissions.", ephemeral=True)


# ── /config_view ───────────────────────────────
@tree.command(name="config_view", description="View current bot config. (Admin only)")
async def config_view(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message("❌ Admins only.", ephemeral=True)
        return

    cfg = config
    display = "\n".join(f"`{k}`: `{v}`" for k, v in cfg.items()
                        if k != "banned_words")
    await interaction.response.send_message(embed=embed(
        title="⚙️ Current Config",
        description=display,
        color=discord.Color.blurple()
    ), ephemeral=True)


# ══════════════════════════════════════════════
#  SECTION 7 — EVENT HOOKS
# ══════════════════════════════════════════════

@bot.event
async def on_ready():
    """Called when the bot is ready. Registers views, syncs slash commands, starts tasks."""
    print(f"[BOT] Logged in as {bot.user} ({bot.user.id})")

    # Register persistent views so buttons work after restart
    bot.add_view(CloseTicketView())
    bot.add_view(OpenTicketView())
    bot.add_view(PanelView())

    # Sync slash commands globally (can take up to 1h for global; use guild sync for testing)
    try:
        synced = await tree.sync()
        print(f"[SLASH] Synced {len(synced)} commands globally.")
    except Exception as e:
        print(f"[SLASH] Sync error: {e}")

    # Start background task
    if not update_member_counter.is_running():
        update_member_counter.start()

    await bot.change_presence(
        activity=discord.Activity(type=discord.ActivityType.watching,
                                  name="over the server 🛡️"),
        status=discord.Status.online
    )
    print("[BOT] Ready!")


@bot.event
async def on_message(message: discord.Message):
    """Process automod for every incoming message."""
    await handle_automod(message)
    await bot.process_commands(message)  # Keep prefix commands functional


@bot.event
async def on_app_command_error(interaction: discord.Interaction,
                               error: app_commands.AppCommandError):
    """Global slash command error handler."""
    msg = "An unexpected error occurred."
    if isinstance(error, app_commands.MissingPermissions):
        msg = "❌ You don't have permission to use this command."
    elif isinstance(error, app_commands.BotMissingPermissions):
        msg = "❌ I'm missing the required permissions."
    elif isinstance(error, app_commands.CommandOnCooldown):
        msg = f"⏳ Slow down! Try again in {error.retry_after:.1f}s."

    try:
        await interaction.response.send_message(
            embed=embed(title="Error", description=msg, color=discord.Color.red()),
            ephemeral=True
        )
    except discord.InteractionResponded:
        await interaction.followup.send(
            embed=embed(title="Error", description=msg, color=discord.Color.red()),
            ephemeral=True
        )


# ══════════════════════════════════════════════
#  ENTRY POINT
# ══════════════════════════════════════════════

if __name__ == "__main__":
    if not TOKEN:
        print("[ERROR] No DISCORD_TOKEN found. Create a .env file with:\n"
              "  DISCORD_TOKEN=your_token_here")
    else:
        bot.run(TOKEN)
