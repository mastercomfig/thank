from __future__ import annotations

import asyncio
import datetime
import io
import os
import re
import string
import traceback
from typing import TYPE_CHECKING

import aiohttp
import cachetools
import discord
import profanity_check
from discord import AllowedMentions, Intents, app_commands
from dotenv import load_dotenv
from thefuzz import fuzz
from tinydb import Query, TinyDB

import rag.export
import rag.ingest
from rag.agent import ask_rag_agent

if TYPE_CHECKING:
    from collections.abc import Coroutine

if os.name == "nt":
    # handle Windows imports
    # for colored terminal
    import colorama

    colorama.init()
else:
    # handle POSIX imports
    # for uvloop
    # while we have steam client, we cannot use uvloop due to gevent
    import uvloop

    uvloop.install()


load_dotenv()

intents = Intents.none()
intents.guilds = True
intents.guild_messages = True
intents.message_content = True
intents.members = True
intents.presences = True

mentions = AllowedMentions.none()


class ThankBot(discord.Client):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.tree = app_commands.CommandTree(self)
        self.thank_channels: set[discord.TextChannel] = set()
        self.thank_pairs: dict[int, cachetools.TTLCache[int, discord.Message]] = {}
        self.reddit_channels: list[discord.TextChannel] = []
        self.help_forums: set[discord.ForumChannel] = set()
        self.volunteer_roles: dict[int, discord.Role] = {}
        self.faq_channels: dict[int, discord.TextChannel] = {}
        self.comtress_general_channels: dict[int, discord.TextChannel] = {}
        self.comtress_players_roles: dict[int, discord.Role] = {}
        self.comtress_testers_roles: dict[int, discord.Role] = {}
        self.restricted_roles: dict[int, discord.Role] = {}
        self.verified_roles: dict[int, discord.Role] = {}
        self.member_info_channels: dict[int, discord.TextChannel] = {}
        self.join_requests_channels: dict[int, discord.TextChannel] = {}
        self.applicant_snapshots: cachetools.TTLCache[tuple[int, int], dict] = (
            cachetools.TTLCache(
                maxsize=2000, ttl=datetime.timedelta(days=14).total_seconds()
            )
        )
        self.zero_players_since: datetime.datetime | None = (
            datetime.datetime.fromtimestamp(0, tz=datetime.timezone.utc)
        )
        self.latest_ping_messages: dict[int, discord.Message] = {}
        self.ended_session_messages: dict[int, discord.Message] = {}

    async def setup_hook(self):
        self.add_dynamic_items(ApproveApplicantButton)
        await self.tree.sync()


client = ThankBot(
    intents=intents,
    allowed_mentions=mentions,
)

db = TinyDB("thanks_db.json")
approved_table = db.table("approved_members")


def is_member_approved(guild_id: int, user_id: int) -> bool:
    ApprovedQuery = Query()
    return bool(
        approved_table.search(
            (ApprovedQuery.guild_id == guild_id) & (ApprovedQuery.user_id == user_id)
        )
    )


def add_approved_member(guild_id: int, user_id: int, approved_by: int | None = None):
    ApprovedQuery = Query()
    existing = approved_table.search(
        (ApprovedQuery.guild_id == guild_id) & (ApprovedQuery.user_id == user_id)
    )
    if not existing:
        approved_table.insert(
            {
                "guild_id": guild_id,
                "user_id": user_id,
                "approved_by": approved_by,
                "approved_at": datetime.datetime.now(
                    tz=datetime.timezone.utc
                ).isoformat(),
            }
        )


def remove_approved_member(guild_id: int, user_id: int):
    ApprovedQuery = Query()
    approved_table.remove(
        (ApprovedQuery.guild_id == guild_id) & (ApprovedQuery.user_id == user_id)
    )


def is_moderator_or_admin(member: discord.Member) -> bool:
    if member.guild_permissions.administrator or member.guild_permissions.manage_roles:
        return True
    return any(role.name == "Moderator" for role in member.roles)


VERIFICATION_TIMEOUT_MINUTES = 10
VERIFICATION_TIMEOUT = datetime.timedelta(minutes=VERIFICATION_TIMEOUT_MINUTES)
VERIFICATION_FORM_URL = "https://dyno.gg/form/1750593f"
USER_ID_FOOTER_RE = re.compile(r"User ID:\s*(\d+)")


def extract_presence_info(member: discord.Member) -> tuple[str | None, list[str]]:
    status_labels = {
        discord.Status.online: "🟢 Online",
        discord.Status.idle: "🌙 Idle",
        discord.Status.dnd: "⛔ Do Not Disturb",
    }
    status_str = status_labels.get(member.status)
    if status_str is not None:
        platforms = []
        if member.desktop_status != discord.Status.offline:
            platforms.append("Desktop")
        if member.mobile_status != discord.Status.offline:
            platforms.append("Mobile")
        if member.web_status != discord.Status.offline:
            platforms.append("Web")
        if platforms:
            status_str = f"{status_str} ({', '.join(platforms)})"

    activities: list[str] = []
    activity_type_labels = {
        discord.ActivityType.playing: "Playing",
        discord.ActivityType.watching: "Watching",
        discord.ActivityType.listening: "Listening to",
        discord.ActivityType.competing: "Competing in",
    }
    for act in member.activities:
        if isinstance(act, discord.CustomActivity):
            emoji_str = str(act.emoji) if act.emoji else ""
            state_str = act.name or getattr(act, "state", "") or ""
            custom = " ".join(
                p for p in (emoji_str, discord.utils.escape_markdown(state_str)) if p
            ).strip()
            if custom:
                activities.append(f"Custom: {custom}")
        elif isinstance(act, discord.Spotify):
            title = discord.utils.escape_markdown(act.title)
            artist = discord.utils.escape_markdown(act.artist)
            activities.append(f"Listening to Spotify: {title} — {artist}")
        elif isinstance(act, discord.Streaming):
            name = discord.utils.escape_markdown(act.name or "")
            activities.append(f"Streaming: {name}")
        else:
            prefix = activity_type_labels.get(act.type, "Activity:")
            name = discord.utils.escape_markdown(act.name or "")
            extra_parts = []
            details = getattr(act, "details", None)
            state = getattr(act, "state", None)
            if details:
                extra_parts.append(discord.utils.escape_markdown(str(details)))
            if state:
                extra_parts.append(discord.utils.escape_markdown(str(state)))
            extra = f" ({' — '.join(extra_parts)})" if extra_parts else ""
            if name or extra:
                activities.append(f"{prefix} {name}{extra}".strip())

    return status_str, activities


def format_username(user: discord.abc.User) -> str:
    if user.discriminator and user.discriminator != "0":
        return f"{user.name}#{user.discriminator}"
    return user.name


def update_applicant_snapshot(
    guild_id: int,
    user_id: int,
    *,
    user: discord.abc.User | None = None,
    member: discord.Member | None = None,
    username: str | None = None,
    display_name: str | None = None,
    submission_title: str | None = None,
    submission_url: str | None = None,
) -> dict:
    key = (guild_id, user_id)
    existing = client.applicant_snapshots.get(key, {})

    source_user = member or user
    final_username = (
        format_username(source_user)
        if source_user is not None
        else (username or existing.get("username"))
    )
    final_display_name = (
        source_user.global_name
        if source_user is not None and source_user.global_name is not None
        else (display_name or existing.get("display_name"))
    )

    nick = existing.get("nick")
    final_status = existing.get("status")
    final_activities = existing.get("activities", [])
    joined_at = existing.get("joined_at")

    if member is not None:
        status_str, activities = extract_presence_info(member)
        if member.nick is not None:
            nick = member.nick
        if status_str is not None:
            final_status = status_str
        if activities:
            final_activities = activities
        if member.joined_at is not None:
            joined_at = member.joined_at

    snapshot = {
        "username": final_username,
        "display_name": final_display_name,
        "nick": nick,
        "status": final_status,
        "activities": final_activities,
        "joined_at": joined_at,
        "submission_title": submission_title or existing.get("submission_title"),
        "submission_url": submission_url or existing.get("submission_url"),
    }
    client.applicant_snapshots[key] = snapshot
    return snapshot


def update_member_snapshot(member: discord.Member):
    if member.bot:
        return
    update_applicant_snapshot(member.guild.id, member.id, member=member)


def format_applicant_display(
    guild_id: int,
    user_id: int,
    *,
    user: discord.abc.User | None = None,
    member: discord.Member | None = None,
) -> str:
    snapshot = client.applicant_snapshots.get((guild_id, user_id), {})
    source_user = member or user

    username = (
        format_username(source_user)
        if source_user is not None
        else snapshot.get("username")
    )
    display_name = (
        source_user.global_name
        if source_user is not None and source_user.global_name
        else snapshot.get("display_name")
    )
    nick = (
        member.nick
        if member is not None and member.nick
        else snapshot.get("nick")
    )
    submission_title = snapshot.get("submission_title")
    submission_url = snapshot.get("submission_url")

    context_parts: list[str] = []
    if username:
        clean_user = username.replace("`", "")
        if display_name and display_name != username:
            context_parts.append(
                f"{discord.utils.escape_markdown(display_name)} / `@{clean_user}`"
            )
        else:
            context_parts.append(f"`@{clean_user}`")
    elif display_name:
        context_parts.append(discord.utils.escape_markdown(display_name))
    else:
        context_parts.append(f"`{user_id}`")

    if nick and nick not in {username, display_name}:
        context_parts.append(f"nick: {discord.utils.escape_markdown(nick)}")

    if submission_title and submission_url:
        safe_title = discord.utils.escape_markdown(submission_title)
        context_parts.append(f"[{safe_title}](<{submission_url}>)")

    mention = source_user.mention if source_user is not None else f"<@{user_id}>"
    return f"{mention} ({', '.join(context_parts)})"


THANKING_WORDS = ["thamk", "vroom", "zoom", "nyoom"]
FILLER_WORDS = {
    "you",
    "so",
    "much",
    "very",
    "a",
    "lot",
    "for",
    "the",
    "too",
    "my",
    "our",
}
EASTER_EGGS = {
    "good bot": "vroom vroom <3",
    "bad bot": ":(",
    "meow": "nyaa",
}


class TaskWrapper:
    def __init__(self, task: asyncio.Task):
        self.task: asyncio.Task = task
        task.add_done_callback(self.on_task_done)

    def __getattr__(self, name):
        return getattr(self.task, name)

    def __await__(self):
        self.task.remove_done_callback(self.on_task_done)
        return self.task.__await__()

    def on_task_done(self, fut: asyncio.Future):
        if fut.cancelled() or not fut.done():
            return
        fut.result()

    def __str__(self):
        return f"TaskWrapper<task={self.task}>"


def create_task(coro: Coroutine, *, name: str = None) -> TaskWrapper:
    task = asyncio.create_task(coro, name=name)
    return TaskWrapper(task)


@client.event
async def on_guild_join(guild: discord.Guild):
    collect_from_guild(guild)


class ChannelCollector:
    def collect(self, guild: discord.Guild) -> list[discord.abc.GuildChannel] | None:
        return None


class ChannelNameCollector(ChannelCollector):
    def __init__(self, channel_name: str):
        self.channel_name = channel_name

    def collect(self, guild: discord.Guild) -> list[discord.abc.GuildChannel] | None:
        channel = discord.utils.find(
            lambda c: c.name.startswith(self.channel_name), guild.channels
        )
        if channel is None:
            return None
        return [channel]


class ChannelCategoryCollector(ChannelCollector):
    def __init__(self, category_name: str):
        self.category_name = category_name

    def collect(self, guild: discord.Guild) -> list[discord.abc.GuildChannel] | None:
        category = discord.utils.find(
            lambda c: c.name.startswith(self.category_name), guild.categories
        )
        if category is None:
            return None
        return category.channels


def collect_channels_from_guild(
    guild: discord.Guild,
    collector: ChannelCollector,
    channel_type: discord.ChannelType = discord.ChannelType.text,
) -> list[discord.abc.GuildChannel]:
    channels = collector.collect(guild)

    if not channels:
        return []

    return [c for c in channels if c.type == channel_type]


def collect_channel_from_guild(
    guild: discord.Guild,
    collector: ChannelCollector,
    channel_type: discord.ChannelType = discord.ChannelType.text,
) -> discord.abc.GuildChannel | None:
    channels = collect_channels_from_guild(guild, collector, channel_type)
    if not channels:
        return None
    return channels[0]


def collect_from_guild(guild: discord.Guild):
    thank_channel = collect_channel_from_guild(guild, ChannelNameCollector("thamk"))
    if thank_channel:
        client.thank_channels.add(thank_channel)

    # limit thank message pairs to 1 day and 100 messages
    client.thank_pairs[guild.id] = cachetools.TTLCache(
        maxsize=100, ttl=datetime.timedelta(days=1).total_seconds()
    )

    reddit_channel = collect_channel_from_guild(guild, ChannelNameCollector("reddit"))
    if reddit_channel:
        client.reddit_channels.append(reddit_channel)

    faq_channel = collect_channel_from_guild(guild, ChannelNameCollector("faq"))
    if faq_channel:
        client.faq_channels[guild.id] = faq_channel

    help_forums = collect_channels_from_guild(
        guild, ChannelCategoryCollector("Help & Support"), discord.ChannelType.forum
    )
    if help_forums:
        client.help_forums.update(help_forums)

    client.volunteer_roles[guild.id] = discord.utils.get(guild.roles, name="Volunteer")

    comtress_general = collect_channel_from_guild(
        guild, ChannelNameCollector("tc2-discussion")
    )
    if comtress_general:
        client.comtress_general_channels[guild.id] = comtress_general

    client.comtress_players_roles[guild.id] = discord.utils.get(
        guild.roles, name="Comtress Players"
    )
    client.comtress_testers_roles[guild.id] = discord.utils.get(
        guild.roles, name="Comtress Testers"
    )

    restricted_role = discord.utils.find(lambda r: r.name == "Restricted", guild.roles)
    if restricted_role:
        client.restricted_roles[guild.id] = restricted_role
        for member in restricted_role.members:
            update_member_snapshot(member)

    verified_role = discord.utils.find(lambda r: r.name == "Verified", guild.roles)
    if verified_role:
        client.verified_roles[guild.id] = verified_role

    member_info_channel = collect_channel_from_guild(
        guild, ChannelNameCollector("member-info")
    )
    if member_info_channel:
        client.member_info_channels[guild.id] = member_info_channel

    join_requests_channel = collect_channel_from_guild(
        guild, ChannelNameCollector("join-requests")
    )
    if join_requests_channel:
        client.join_requests_channels[guild.id] = join_requests_channel


window = datetime.timedelta(hours=1)


async def clear_reddit_channels():
    clear_time = datetime.datetime.now(tz=datetime.timezone.utc) - window
    for channel in client.reddit_channels:
        messages = True
        tries = 3
        while messages:
            try:
                messages = await channel.purge(
                    before=clear_time, oldest_first=True, reason="reddit"
                )
            except Exception as e:
                print(e)
                tries -= 1
                if tries <= 0:
                    break
            await asyncio.sleep(0.5)


clear_interval = 60 * 10


async def reddit_clear_job():
    while not client.is_closed():
        await clear_reddit_channels()
        await asyncio.sleep(clear_interval)


reddit_clear_inst: TaskWrapper | None = None


def schedule_reddit_clear():
    global reddit_clear_inst
    if reddit_clear_inst is not None:
        reddit_clear_inst.task.cancel()
    reddit_clear_inst = create_task(reddit_clear_job(), name="Reddit Clear Job")


async def rag_sync_job():
    await client.wait_until_ready()
    while not client.is_closed():
        print("Running RAG sync job...")
        try:
            loop = asyncio.get_event_loop()
            await loop.run_in_executor(None, rag.export.ensure_repo_cloned)

            logs_changed = await rag.export.export_archived_logs(client)
            logs_changed |= await rag.export.export_live_forums(client)
            logs_changed |= await rag.export.export_github_releases()

            await loop.run_in_executor(None, rag.ingest.ingest_all, True, logs_changed)
        except Exception:
            print("RAG sync job failed:")
            traceback.print_exc()
        await asyncio.sleep(60 * 60 * 24)


rag_sync_inst: TaskWrapper | None = None


def schedule_rag_sync():
    global rag_sync_inst
    if rag_sync_inst is not None:
        rag_sync_inst.task.cancel()
    rag_sync_inst = create_task(rag_sync_job(), name="RAG Sync Job")


async def check_roles_pinged_recently(channel: discord.TextChannel) -> bool:
    now = datetime.datetime.now(tz=datetime.timezone.utc)
    one_hour_ago = now - datetime.timedelta(hours=1)
    try:
        roles = {"Comtress Players", "Comtress Testers"}
        async for message in channel.history(limit=200, after=one_hour_ago):
            for role in message.role_mentions:
                if role.name in roles:
                    return True
    except Exception as e:
        print(f"Error checking channel history: {e}")
        return True
    return False


def get_flag_emoji(country_code: str) -> str:
    if not country_code or len(country_code) != 2 or not country_code.isalpha():
        return ""
    return "".join(chr(ord(c) + 127397) for c in country_code.upper())


async def cleanup_ended_session_messages(target_guild: discord.Guild | None = None):
    guilds = [target_guild] if target_guild else client.guilds
    for guild in guilds:
        channel = client.comtress_general_channels.get(guild.id)
        if channel and client.user:
            try:
                async for history_msg in channel.history():
                    if (
                        history_msg.author.id == client.user.id
                        and history_msg.content == "The play session has ended."
                    ):
                        try:
                            await history_msg.delete()
                        except discord.errors.NotFound:
                            pass
                        except Exception as e:
                            print(
                                f"Error deleting ended session message in guild {guild.id}: {e}"
                            )
            except Exception as e:
                print(
                    f"Error cleaning up ended session messages in guild {guild.id}: {e}"
                )


async def comtress_check_job():
    await client.wait_until_ready()
    await cleanup_ended_session_messages()
    headers = {"User-Agent": "ComtressPlayerCheckerBot/1.0"}
    timeout = aiohttp.ClientTimeout(total=30, connect=10)
    async with aiohttp.ClientSession(headers=headers, timeout=timeout) as session:
        while not client.is_closed():
            try:
                async with session.get(
                    "https://api.teamcomtress.com/servers"
                ) as response:
                    if response.status == 200:
                        data = await response.json()
                        servers = data.get("response", {}).get("servers", [])
                        total_players = sum(s.get("players", 0) for s in servers)

                        now = datetime.datetime.now(tz=datetime.timezone.utc)

                        if total_players == 0:
                            if client.zero_players_since is None:
                                client.zero_players_since = now

                            # Edit existing active messages to show session ended (and remove embed)
                            for guild in client.guilds:
                                message = client.latest_ping_messages.get(guild.id)
                                if not message:
                                    channel = client.comtress_general_channels.get(
                                        guild.id
                                    )
                                    if channel and client.user:
                                        try:
                                            async for history_msg in channel.history():
                                                if (
                                                    history_msg.author.id
                                                    == client.user.id
                                                    and history_msg.embeds
                                                    and history_msg.embeds[0].title
                                                    == "Active Team Comtress 2 Servers"
                                                ):
                                                    message = history_msg
                                                    break
                                        except Exception as e:
                                            print(
                                                f"Error searching channel history for active session message: {e}"
                                            )
                                if message:
                                    try:
                                        ended_msg = await message.edit(
                                            content="The play session has ended.",
                                            embed=None,
                                            allowed_mentions=discord.AllowedMentions.none(),
                                        )
                                        if ended_msg:
                                            client.ended_session_messages[guild.id] = (
                                                ended_msg
                                            )
                                    except discord.errors.NotFound:
                                        pass
                                    except Exception as e:
                                        print(
                                            f"Error editing message to ended in guild {guild.id}: {e}"
                                        )
                            client.latest_ping_messages.clear()
                        else:
                            # We have active players!
                            should_ping = False
                            if client.zero_players_since is not None:
                                quiet_duration = now - client.zero_players_since
                                if quiet_duration >= datetime.timedelta(hours=1):
                                    should_ping = True

                            # Build the embed
                            embed = discord.Embed(
                                title="Active Team Comtress 2 Servers",
                                description=f"Total active players: **{total_players}**",
                                color=discord.Color.green(),
                                timestamp=now,
                            )
                            # Sort servers by player count descending
                            sorted_servers = sorted(
                                servers, key=lambda s: s.get("players", 0), reverse=True
                            )
                            for s in sorted_servers:
                                players = s.get("players", 0)
                                if players < 1:
                                    continue

                                name = s.get("name", "Unknown Server")
                                max_players = s.get("max_players", 24)
                                map_name = s.get("map", "unknown")
                                location = s.get("location", "")
                                flag = get_flag_emoji(location)
                                flag_str = f"{flag} " if flag else ""

                                embed.add_field(
                                    name=f"{flag_str}{name}",
                                    value=f"👥 **{players}/{max_players}** players  •  🗺️ `{map_name}`",
                                    inline=False,
                                )

                            for guild in client.guilds:
                                channel = client.comtress_general_channels.get(guild.id)
                                comtress_players = client.comtress_players_roles.get(
                                    guild.id
                                )
                                if channel and comtress_players:
                                    message = client.latest_ping_messages.get(guild.id)
                                    if not message and client.user:
                                        try:
                                            async for history_msg in channel.history():
                                                if (
                                                    history_msg.author.id
                                                    == client.user.id
                                                    and history_msg.embeds
                                                    and history_msg.embeds[0].title
                                                    == "Active Team Comtress 2 Servers"
                                                ):
                                                    message = history_msg
                                                    client.latest_ping_messages[
                                                        guild.id
                                                    ] = message
                                                    break
                                        except Exception as e:
                                            print(
                                                f"Error searching channel history for active session message: {e}"
                                            )

                                    send_ping = False
                                    message_to_delete = None

                                    # If message exists:
                                    if message:
                                        try:
                                            # Check if it is silent
                                            is_silent = (
                                                message.flags.suppress_notifications
                                            )
                                            # If it's silent, but it has been > 1 hour since the last role ping,
                                            # delete the silent message and recreate it as a pinging message.
                                            recently_pinged = (
                                                await check_roles_pinged_recently(
                                                    channel
                                                )
                                            )
                                            if is_silent and not recently_pinged:
                                                message_to_delete = message
                                                message = None
                                                send_ping = True
                                            else:
                                                # Otherwise, just edit the existing message embed silently
                                                await message.edit(embed=embed)
                                        except discord.errors.NotFound:
                                            message = None
                                        except Exception as e:
                                            print(
                                                f"Error editing/updating ping message in guild {guild.id}: {e}"
                                            )
                                            message = None

                                    # If no message exists (or was deleted/recreated), send a new one
                                    if not message:
                                        if not send_ping:
                                            recently_pinged = (
                                                await check_roles_pinged_recently(
                                                    channel
                                                )
                                            )
                                            if should_ping and not recently_pinged:
                                                send_ping = True

                                        message_content = f"{comtress_players.mention} Join up! There are players on Team Comtress 2!"

                                        allowed_mentions = discord.AllowedMentions(
                                            roles=[comtress_players]
                                        )

                                        try:
                                            new_msg = await send_with_retry(
                                                channel,
                                                message_content,
                                                embed=embed,
                                                allowed_mentions=allowed_mentions,
                                                silent=not send_ping,
                                            )
                                            if new_msg:
                                                client.latest_ping_messages[
                                                    guild.id
                                                ] = new_msg

                                                if message_to_delete:
                                                    try:
                                                        await message_to_delete.delete()
                                                    except discord.errors.NotFound:
                                                        pass
                                                    except Exception as e:
                                                        print(
                                                            f"Error deleting old silent message: {e}"
                                                        )

                                                client.ended_session_messages.pop(
                                                    guild.id, None
                                                )
                                                await cleanup_ended_session_messages(
                                                    guild
                                                )

                                        except Exception as e:
                                            print(
                                                f"Error sending ping message in guild {guild.id}: {e}"
                                            )

                            client.zero_players_since = None
                    else:
                        print(
                            f"Failed to fetch Team Comtress servers: HTTP status {response.status}"
                        )
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                print(f"Network error checking Team Comtress players: {e}")
            except Exception as e:
                print(f"Error checking Team Comtress players: {e}")
                traceback.print_exc()

            await asyncio.sleep(60)


comtress_check_inst: TaskWrapper | None = None


def schedule_comtress_check():
    global comtress_check_inst
    if comtress_check_inst is not None:
        comtress_check_inst.task.cancel()
    comtress_check_inst = create_task(comtress_check_job(), name="Comtress Check Job")


async def check_restricted_members():
    now = datetime.datetime.now(tz=datetime.timezone.utc)
    for guild in client.guilds:
        restricted_role = client.restricted_roles.get(guild.id)
        if not restricted_role:
            continue

        for member in list(restricted_role.members):
            if member.bot:
                continue

            if is_member_approved(guild.id, member.id):
                try:
                    await member.remove_roles(
                        restricted_role, reason="Member is approved"
                    )
                except Exception:
                    pass

                verified_role = client.verified_roles.get(guild.id)
                if not verified_role:
                    verified_role = discord.utils.find(
                        lambda r: r.name.lower() == "verified", guild.roles
                    )
                    if verified_role:
                        client.verified_roles[guild.id] = verified_role

                if verified_role and verified_role not in member.roles:
                    try:
                        await member.add_roles(
                            verified_role, reason="Member is approved"
                        )
                    except Exception:
                        pass

                remove_approved_member(guild.id, member.id)

                continue

            update_member_snapshot(member)

            restricted_start = member.joined_at or now

            time_restricted = now - restricted_start
            if time_restricted >= VERIFICATION_TIMEOUT:
                dm_failed = False
                try:
                    await member.send(
                        f"You have been removed from **{guild.name}** automatically after {VERIFICATION_TIMEOUT_MINUTES} minutes.\n"
                        f"This is **not a rejection**. It is a measure to prevent bots from accessing DMs after the 10 minute join window.\n\n"
                        f"If you did not get the chance to, please complete the verification form: {VERIFICATION_FORM_URL}\n\n"
                        "Feel free to rejoin at any time, but it may take some time to review the application, so **try joining the server again after a day at most**. "
                        "The bot will also try to DM you to tell you when you're verified."
                    )
                except discord.Forbidden as e:
                    if e.code == 50278:
                        try:
                            await guild.fetch_member(member.id)
                        except discord.NotFound:
                            guild._remove_member(member)
                            continue
                        except discord.HTTPException:
                            pass
                    dm_failed = True
                except discord.HTTPException as e:
                    print(f"Failed to DM verification info to {member}: {e}")
                    dm_failed = True

                if dm_failed:
                    # in hopes that maybe this will show up as a mobile notification before they get kicked
                    member_info_channel = client.member_info_channels.get(guild.id)
                    if member_info_channel:
                        try:
                            allowed_mentions = AllowedMentions(users=[member])
                            await member_info_channel.send(
                                f"{member.mention} You have been removed from **{guild.name}** automatically after {VERIFICATION_TIMEOUT_MINUTES} minutes.\n"
                                f"This is **not a rejection**. It is a measure to prevent bots from accessing DMs after the 10 minute join window.\n\n"
                                f"If you did not get the chance to, please complete the verification form: {VERIFICATION_FORM_URL}\n\n"
                                "Feel free to rejoin at any time, but it may take some time to review the application, so **try joining the server again after a day at most**. "
                                "The bot will also try to DM you to tell you when you're verified.",
                                allowed_mentions=allowed_mentions,
                            )
                        except discord.Forbidden:
                            print(
                                f"Missing permissions to send kick message in {member_info_channel.name} ({guild.name})."
                            )
                        except discord.HTTPException as e:
                            print(
                                f"Failed to send kick message in {member_info_channel.name} ({guild.name}): {e}"
                            )

                try:
                    await member.kick(reason="Verification timeout")
                except discord.NotFound:
                    guild._remove_member(member)
                except discord.Forbidden:
                    print(
                        f"Missing permissions to kick {member} ({member.id}) from {guild.name}."
                    )
                except discord.HTTPException as e:
                    print(
                        f"Failed to kick {member} ({member.id}) from {guild.name}: {e}"
                    )


restricted_check_interval = 30


async def restricted_check_job():
    await client.wait_until_ready()
    while not client.is_closed():
        try:
            await check_restricted_members()
        except Exception as e:
            print(f"Error checking restricted members: {e}")
            traceback.print_exc()
        await asyncio.sleep(restricted_check_interval)


restricted_check_inst: TaskWrapper | None = None


def schedule_restricted_check():
    global restricted_check_inst
    if restricted_check_inst is not None:
        restricted_check_inst.task.cancel()
    restricted_check_inst = create_task(
        restricted_check_job(), name="Restricted Check Job"
    )


@client.event
async def on_ready():
    for guild in client.guilds:
        collect_from_guild(guild)

    schedule_reddit_clear()
    schedule_rag_sync()
    schedule_comtress_check()
    schedule_restricted_check()

    print("Ready.")


@client.event
async def on_member_join(member: discord.Member):
    if member.bot:
        return

    guild = member.guild

    if is_member_approved(guild.id, member.id):
        verified_role = client.verified_roles.get(guild.id)
        if verified_role and verified_role not in member.roles:
            try:
                await member.add_roles(verified_role, reason="Approved member joined")
            except discord.Forbidden:
                print(
                    f"Missing permissions to assign Verified role to {member} in {guild.name}."
                )
            except discord.HTTPException as e:
                print(f"Failed to assign Verified role to {member}: {e}")
        return

    restricted_role = client.restricted_roles.get(guild.id)
    if not restricted_role:
        return

    update_member_snapshot(member)

    try:
        await member.add_roles(restricted_role, reason="Verification required")
    except discord.Forbidden:
        print(
            f"Missing permissions to assign Restricted role to {member} in {guild.name}."
        )
    except discord.HTTPException as e:
        print(f"Failed to assign Restricted role to {member}: {e}")

    dm_failed = False
    try:
        await member.send(
            f"Welcome to **{guild.name}**!\n\n"
            f"To access the server, please complete the verification form:\n"
            f"{VERIFICATION_FORM_URL}\n\n"
            f"Please note that you will be **automatically kicked after {VERIFICATION_TIMEOUT_MINUTES} minutes** of joining the server, "
            "if you are not approved yet. This is **not a rejection**. It is a measure to prevent bots from accessing server info and "
            "DMs after the 10 minute join window. Feel free to rejoin if you didn't get a chance to verify yet. "
            "It may take some time to review the application, so **try joining the server again after a day at most**. "
            "The bot will also try to DM you to tell you when you're verified."
        )
    except discord.Forbidden:
        dm_failed = True
    except discord.HTTPException as e:
        print(f"Failed to DM verification info to {member}: {e}")
        dm_failed = True

    if dm_failed:
        member_info_channel = client.member_info_channels.get(guild.id)
        if member_info_channel:
            try:
                allowed_mentions = AllowedMentions(users=[member])
                await member_info_channel.send(
                    f"Welcome {member.mention}! To access **{guild.name}**, please complete the verification form:\n"
                    f"{VERIFICATION_FORM_URL}\n\n"
                    f"Please note that you will be **automatically kicked after {VERIFICATION_TIMEOUT_MINUTES} minutes** of joining the server, "
                    "if you are not approved yet. This is **not a rejection**. It is a measure to prevent bots from accessing server info and "
                    "DMs after the 10 minute join window. Feel free to rejoin if you didn't get a chance to verify yet. "
                    "It may take some time to review the application, so **try joining the server again after a day at most**. "
                    "The bot will also try to DM you to tell you when you're verified.",
                    allowed_mentions=allowed_mentions,
                )
            except discord.Forbidden:
                print(
                    f"Missing permissions to send verification message in {member_info_channel.name} ({guild.name})."
                )
            except discord.HTTPException as e:
                print(
                    f"Failed to send verification message in {member_info_channel.name} ({guild.name}): {e}"
                )


@client.event
async def on_presence_update(_before: discord.Member, after: discord.Member):
    if after.bot:
        return
    restricted_role = client.restricted_roles.get(after.guild.id)
    if restricted_role and restricted_role in after.roles:
        update_member_snapshot(after)


@client.event
async def on_member_update(_before: discord.Member, after: discord.Member):
    if after.bot:
        return
    restricted_role = client.restricted_roles.get(after.guild.id)
    if restricted_role and restricted_role in after.roles:
        update_member_snapshot(after)


async def post_applicant_snapshot(
    message: discord.Message,
    target_id: int,
    *,
    submission_title: str | None = None,
):
    guild = message.guild
    if not guild:
        return

    user: discord.User | None = None
    try:
        user = await client.fetch_user(target_id)
    except discord.NotFound:
        await send_with_retry(
            message.channel,
            f"⚠️ Could not fetch applicant profile: unknown Discord user ID `{target_id}`.",
            reference=message.to_reference(fail_if_not_exists=False),
            mention_author=False,
        )
        return
    except discord.HTTPException as e:
        print(f"Failed to fetch applicant user {target_id}: {e}")
        return

    raw_user: dict = {}
    try:
        raw_user = await client.http.get_user(target_id)
    except Exception as e:
        print(f"Failed to fetch raw user payload for {target_id}: {e}")

    member = guild.get_member(target_id)
    if member is None:
        try:
            member = await guild.fetch_member(target_id)
        except (discord.NotFound, discord.HTTPException):
            member = None

    snapshot = update_applicant_snapshot(
        guild.id,
        target_id,
        user=user,
        member=member,
        submission_title=submission_title,
        submission_url=message.jump_url,
    )

    embed_color = user.accent_color or discord.Color.blurple()
    embed = discord.Embed(
        title="Applicant Profile Snapshot",
        description=f"{user.mention} (`{target_id}`)",
        color=embed_color,
        timestamp=datetime.datetime.now(tz=datetime.timezone.utc),
    )

    username_str = format_username(user)
    embed.add_field(
        name="Username",
        value=discord.utils.escape_markdown(username_str),
        inline=True,
    )

    display_name = (
        discord.utils.escape_markdown(user.global_name)
        if user.global_name
        else "*None*"
    )
    embed.add_field(name="Display Name", value=display_name, inline=True)

    if member and member.nick:
        embed.add_field(
            name="Server Nickname",
            value=discord.utils.escape_markdown(member.nick),
            inline=True,
        )
    elif snapshot and snapshot.get("nick"):
        embed.add_field(
            name="Server Nickname",
            value=f"{discord.utils.escape_markdown(snapshot['nick'])} *(from join)*",
            inline=True,
        )

    created_ts = int(user.created_at.timestamp())
    embed.add_field(
        name="Account Created",
        value=f"<t:{created_ts}:F>\n(<t:{created_ts}:R>)",
        inline=False,
    )

    status_lines: list[str] = []
    from_snapshot = False
    if member is not None:
        live_status, live_activities = extract_presence_info(member)
        if live_status:
            status_lines.append(live_status)
        status_lines.extend(live_activities)

    if not status_lines and snapshot:
        snap_status = snapshot.get("status")
        snap_activities = snapshot.get("activities") or []
        if snap_status:
            status_lines.append(snap_status)
        status_lines.extend(snap_activities)
        if status_lines:
            from_snapshot = True

    if status_lines:
        status_value = "\n".join(status_lines)
        if from_snapshot:
            status_value += "\n*(captured while in server)*"
        if len(status_value) > 1024:
            status_value = status_value[:1021] + "..."
        embed.add_field(name="Status", value=status_value, inline=False)

    badges = [
        flag.name.replace("_", " ")
        .title()
        .replace("Hypesquad", "HypeSquad")
        .replace("Http", "HTTP")
        for flag in user.public_flags.all()
    ]
    embed.add_field(
        name="Badges",
        value=", ".join(badges) if badges else "*None*",
        inline=True,
    )

    primary_guild = raw_user.get("primary_guild") or raw_user.get("clan")
    guild_tag_value = "*None*"
    if (
        isinstance(primary_guild, dict)
        and primary_guild.get("tag")
        and primary_guild.get("identity_enabled") is not False
    ):
        raw_tag = str(primary_guild["tag"]).replace("`", "")
        tag_guild_id = primary_guild.get("identity_guild_id")
        badge_hash = primary_guild.get("badge")
        if tag_guild_id and badge_hash:
            badge_url = f"https://cdn.discordapp.com/clan-badges/{tag_guild_id}/{badge_hash}.png?size=64"
            guild_tag_value = f"[`{raw_tag}`]({badge_url}) (`{tag_guild_id}`)"
        elif tag_guild_id:
            guild_tag_value = f"`{raw_tag}` (`{tag_guild_id}`)"
        else:
            guild_tag_value = f"`{raw_tag}`"
    embed.add_field(name="Guild Tag", value=guild_tag_value, inline=True)

    embeds = [embed]
    attachments: list[tuple[str, bytes]] = []

    avatar_asset = user.display_avatar.with_size(1024)
    avatar_ext = "gif" if user.display_avatar.is_animated() else "png"
    avatar_filename = f"avatar_{target_id}.{avatar_ext}"
    try:
        avatar_bytes = await avatar_asset.read()
        attachments.append((avatar_filename, avatar_bytes))
        embed.set_thumbnail(url=f"attachment://{avatar_filename}")
    except Exception as e:
        print(f"Failed to download avatar snapshot for {target_id}: {e}")
        embed.set_thumbnail(url=avatar_asset.url)

    if member is not None and member.guild_avatar is not None:
        guild_avatar_asset = member.guild_avatar.with_size(1024)
        guild_avatar_ext = "gif" if member.guild_avatar.is_animated() else "png"
        guild_avatar_filename = f"server_avatar_{target_id}.{guild_avatar_ext}"
        try:
            guild_avatar_bytes = await guild_avatar_asset.read()
            attachments.append((guild_avatar_filename, guild_avatar_bytes))
            guild_avatar_embed = discord.Embed(
                title="Server Profile Picture Snapshot",
                color=embed_color,
            )
            guild_avatar_embed.set_thumbnail(
                url=f"attachment://{guild_avatar_filename}"
            )
            embeds.append(guild_avatar_embed)
        except Exception as e:
            print(f"Failed to download server avatar snapshot for {target_id}: {e}")

    banner_source = (
        member.guild_banner
        if member is not None and getattr(member, "guild_banner", None)
        else None
    ) or user.banner
    if banner_source is not None:
        banner_asset = banner_source.with_size(1024)
        banner_ext = "gif" if banner_source.is_animated() else "png"
        banner_filename = f"banner_{target_id}.{banner_ext}"
        try:
            banner_bytes = await banner_asset.read()
            attachments.append((banner_filename, banner_bytes))
            embed.set_image(url=f"attachment://{banner_filename}")
        except Exception as e:
            print(f"Failed to download banner snapshot for {target_id}: {e}")
            embed.set_image(url=banner_asset.url)

    restricted_role = client.restricted_roles.get(guild.id)
    verified_role = client.verified_roles.get(guild.id)
    already_approved = is_member_approved(guild.id, target_id) or (
        member is not None
        and (restricted_role or verified_role)
        and (not restricted_role or restricted_role not in member.roles)
        and (not verified_role or verified_role in member.roles)
    )

    ref = message.to_reference(fail_if_not_exists=False)
    allowed_mentions = AllowedMentions(users=[user], replied_user=False)
    for _ in range(3):
        try:
            files = [
                discord.File(io.BytesIO(data), filename=fname)
                for fname, data in attachments
            ]
            view = discord.ui.View(timeout=None)
            view.add_item(
                ApproveApplicantButton(
                    target_id,
                    disabled=already_approved,
                    label="Approved" if already_approved else "Approve",
                )
            )
            await message.channel.send(
                content=user.mention,
                embeds=embeds,
                files=files,
                view=view,
                reference=ref,
                mention_author=False,
                allowed_mentions=allowed_mentions,
                silent=True,
            )
            break
        except discord.errors.DiscordServerError:
            await asyncio.sleep(2)
        except discord.HTTPException as e:
            print(f"Failed to send applicant snapshot for {target_id}: {e}")
            break


async def handle_join_request_message(message: discord.Message):
    for embed in message.embeds:
        footer_text = embed.footer.text if embed.footer else ""
        if not footer_text:
            continue
        is_dyno_form = (embed.url and "dyno.gg/form/" in embed.url) and (
            embed.title and embed.title.startswith("Verification")
        )
        if not is_dyno_form:
            continue
        match = USER_ID_FOOTER_RE.search(footer_text)
        if not match:
            continue
        target_id = int(match.group(1))
        await post_applicant_snapshot(
            message, target_id, submission_title=embed.title
        )


async def run_approval(
    interaction: discord.Interaction,
    target_id: int,
    target_user: discord.User | None = None,
    *,
    from_button: bool = False,
) -> tuple[bool, bool]:
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message(
            "This action can only be used in a server.", ephemeral=True
        )
        return False, False

    if not is_moderator_or_admin(interaction.user):
        await interaction.response.send_message(
            "You do not have permission to approve members.", ephemeral=True
        )
        return False, False

    guild = interaction.guild
    member = guild.get_member(target_id)

    if is_member_approved(guild.id, target_id):
        display = format_applicant_display(
            guild.id, target_id, user=target_user, member=member
        )
        await interaction.response.send_message(
            f"{display} is already approved.",
            ephemeral=True,
            allowed_mentions=AllowedMentions.none(),
        )
        return True, False

    restricted_role = client.restricted_roles.get(guild.id)
    verified_role = client.verified_roles.get(guild.id)
    if (
        member
        and (restricted_role or verified_role)
        and (not restricted_role or restricted_role not in member.roles)
        and (not verified_role or verified_role in member.roles)
    ):
        display = format_applicant_display(
            guild.id, target_id, user=target_user, member=member
        )
        await interaction.response.send_message(
            f"{display} is already Verified.",
            ephemeral=True,
            allowed_mentions=AllowedMentions.none(),
        )
        return True, False

    await interaction.response.defer()

    if not target_user:
        try:
            target_user = await client.fetch_user(target_id)
        except Exception:
            target_user = None

    if not member:
        try:
            member = await guild.fetch_member(target_id)
        except Exception:
            member = None

    if target_user is not None or member is not None:
        update_applicant_snapshot(
            guild.id, target_id, user=target_user, member=member
        )

    name_display = format_applicant_display(
        guild.id, target_id, user=target_user, member=member
    )

    details = []
    success = True
    if member:
        did_something = not restricted_role and not verified_role

        if restricted_role:
            if restricted_role in member.roles:
                did_something = True
                try:
                    await member.remove_roles(
                        restricted_role, reason=f"Member is approved"
                    )
                    details.append("removed **Restricted** role")
                except discord.Forbidden:
                    details.append(
                        "failed to remove Restricted role (missing permissions)"
                    )
                    success = False
                except discord.HTTPException as e:
                    details.append(f"failed to remove Restricted role ({e})")
                    success = False

        if verified_role:
            if verified_role not in member.roles:
                did_something = True
                try:
                    await member.add_roles(verified_role, reason=f"Member is approved")
                    details.append("assigned **Verified** role")
                except discord.Forbidden:
                    details.append(
                        "failed to assign Verified role (missing permissions)"
                    )
                    success = False
                except discord.HTTPException as e:
                    details.append(f"failed to assign Verified role ({e})")
                    success = False

        if not did_something:
            await interaction.followup.send(
                f"{name_display} is already Verified.",
                allowed_mentions=AllowedMentions.none(),
            )
            return True, False
    else:
        add_approved_member(guild.id, target_id, approved_by=interaction.user.id)
        details.append("approval queued for next join")

    if target_user:
        if success:
            try:
                await target_user.send(
                    f"You have been approved in **{guild.name}**. If you were automatically kicked within the {VERIFICATION_TIMEOUT_MINUTES} minute timeout, you can now rejoin."
                )
            except discord.Forbidden as e:
                if e.code == 50278:
                    details.append(
                        "failed to notify user of approval (no mutual servers)"
                    )
                elif e.code == 50007:
                    details.append(
                        "failed to notify user of approval (DMs disabled or bot blocked)"
                    )
                else:
                    reason = e.text or f"HTTP {e.status}"
                    details.append(f"failed to notify user of approval ({reason})")
            except discord.HTTPException as e:
                reason = e.text or f"HTTP {e.status}"
                details.append(f"failed to notify user of approval ({reason})")
            except Exception:
                traceback.print_exc()
                details.append("failed to notify user of approval")
    else:
        details.append("failed to find user to notify")

    actor_prefix = f"{interaction.user.mention} " if from_button else ""
    if success:
        verb = "approved" if from_button else "Approved"
        message_text = (
            f"{actor_prefix}{verb} {name_display}: {', '.join(details)}."
        )
    else:
        verb = "failed to approve" if from_button else "Failed to approve"
        message_text = (
            f"{actor_prefix}{verb} {name_display}: {', '.join(details)}."
        )

    mention_users = [target_user] if target_user else []
    await interaction.followup.send(
        message_text,
        allowed_mentions=AllowedMentions(users=mention_users),
        silent=True,
    )
    return success, success


class ApproveApplicantButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"approve_applicant:(?P<user_id>[0-9]+)",
):
    def __init__(
        self,
        user_id: int,
        *,
        disabled: bool = False,
        label: str = "Approve",
    ) -> None:
        super().__init__(
            discord.ui.Button(
                label=label,
                style=discord.ButtonStyle.success,
                custom_id=f"approve_applicant:{user_id}",
                disabled=disabled,
            )
        )
        self.user_id = user_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
        /,
    ) -> ApproveApplicantButton:
        return cls(int(match["user_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        if (
            interaction.guild
            and interaction.message
            and (interaction.guild.id, self.user_id)
            not in client.applicant_snapshots
            and interaction.message.embeds
        ):
            snap_embed = interaction.message.embeds[0]
            field_map = {f.name: f.value for f in snap_embed.fields}
            raw_uname = field_map.get("Username")
            raw_dname = field_map.get("Display Name")
            update_applicant_snapshot(
                interaction.guild.id,
                self.user_id,
                username=raw_uname.replace("\\", "") if raw_uname else None,
                display_name=(
                    raw_dname.replace("\\", "")
                    if raw_dname and raw_dname != "*None*"
                    else None
                ),
            )

        target_user = client.get_user(self.user_id)
        should_disable, newly_approved = await run_approval(
            interaction, self.user_id, target_user, from_button=True
        )
        if should_disable and interaction.message:
            label = (
                f"Approved by {interaction.user.display_name}"
                if newly_approved
                else "Approved"
            )
            if len(label) > 80:
                label = label[:77] + "..."
            disabled_view = discord.ui.View(timeout=None)
            disabled_view.add_item(
                ApproveApplicantButton(
                    self.user_id, disabled=True, label=label
                )
            )
            try:
                await interaction.message.edit(view=disabled_view)
            except discord.HTTPException:
                pass


@client.tree.command(
    name="approve",
    description="Promote a user from Restricted to Verified",
)
@app_commands.guild_only()
@app_commands.default_permissions(manage_roles=True)
@app_commands.describe(
    user="The member to approve (if currently in the server)",
    user_id="The Discord User ID to approve (if not in the server)",
)
async def approve_command(
    interaction: discord.Interaction,
    user: discord.User | None = None,
    user_id: str | None = None,
):
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message(
            "This command can only be used in a server.", ephemeral=True
        )
        return

    if not is_moderator_or_admin(interaction.user):
        await interaction.response.send_message(
            "You do not have permission to use this command.", ephemeral=True
        )
        return

    target_id: int | None = None
    target_user: discord.User | None = None

    if user is not None:
        target_id = user.id
        target_user = user
    elif user_id is not None:
        cleaned_id = user_id.strip("<@!> ")
        try:
            target_id = int(cleaned_id)
        except ValueError:
            await interaction.response.send_message(
                f"Invalid user ID: `{user_id}`. Please provide a valid numeric Discord user ID.",
                ephemeral=True,
            )
            return

        target_user = client.get_user(target_id)
    else:
        await interaction.response.send_message(
            "Please specify a user to approve (either via the `user` picker or by providing a `user_id`).",
            ephemeral=True,
        )
        return

    await run_approval(interaction, target_id, target_user)


bad_chars = set("/{}\\%$[]#()-=<>|^@`*_")


def interpret_int(txt: str):
    if not txt:
        return None
    try:
        return int(txt)
    except ValueError:
        return None


THANK_BAIT_USER_ID = interpret_int(os.getenv("THANK_BAIT_USER_ID"))


async def bait_msg(message: discord.Message):
    await message.channel.send("bait used to be believable")


async def send_with_retry(sendable, *args, **kwargs):
    for _ in range(3):
        try:
            return await sendable.send(*args, **kwargs)
        except discord.errors.DiscordServerError:
            await asyncio.sleep(2)


@client.event
async def on_thread_create(thread: discord.Thread):
    if not thread.guild:
        return

    thread_owner = thread.owner
    if thread_owner is None:
        thread_owner = thread.guild.get_member(thread.owner_id)
        if not thread_owner:
            thread_owner = await thread.guild.fetch_member(thread.owner_id)

    if thread_owner is None:
        return

    if thread_owner == client.user or thread_owner.bot:
        return

    volunteer_role = client.volunteer_roles.get(thread.guild.id)
    if volunteer_role is None:
        return

    if thread.parent not in client.help_forums:
        return

    # wait for starter_message
    starter_msg = thread.starter_message
    while not starter_msg:
        await asyncio.sleep(2)
        try:
            starter_msg = await thread.fetch_message(thread.id)
        except Exception:
            pass

    allowed_mentions = AllowedMentions(users=[thread_owner], roles=[volunteer_role])

    faq_channel = client.faq_channels.get(thread.guild.id)
    faq_mention = faq_channel.mention if faq_channel else "#faq"

    await send_with_retry(
        thread,
        f"""Hello {thread_owner.mention}! I see you need some assistance. Make sure to supply as much detail as possible in your post so that someone may help you at their earliest convenience.

It may be helpful to check {faq_mention} and the [Installation Instructions](https://docs.comfig.app/latest/setup/install/) and [Quick Fixes](https://docs.comfig.app/latest/next_steps/quick_fixes/) as they can provide an immediate answer or solution to your question.

I have also pinged {volunteer_role.mention} so that they see your thread and can help you as soon as possible!

Once you're done, tag this thread as :white_check_mark: Solved.""",
        allowed_mentions=allowed_mentions,
    )

    try:
        prompt_content = f"Title: {thread.name}\n\n{starter_msg.content}"
        if starter_msg.attachments:
            attachment_names = [a.filename for a in starter_msg.attachments]
            prompt_content += (
                f"\n[User provided attachments: {', '.join(attachment_names)}]"
            )

        response = await ask_rag_agent(prompt_content)

        if response.startswith("NEED_INFO:"):
            question = response.replace("NEED_INFO:", "").strip()
            await send_with_retry(thread, f"{thread_owner.mention} {question}")
        elif response == "ESCALATE":
            pass  # Volunteer is already pinged
        else:
            thread_owner_mention = AllowedMentions(users=[thread_owner])
            full_text = f"{thread_owner.mention} Here is some relevant information that might help:\n\n{response}\n\n*If this doesn't solve your issue, {volunteer_role.name}s will be here soon to assist further!*"

            for i in range(0, len(full_text), 1950):
                await send_with_retry(
                    thread,
                    full_text[i : i + 1950],
                    allowed_mentions=thread_owner_mention,
                )
    except Exception as e:
        print("RAG agent failed:", e)


@client.event
async def on_message(message: discord.Message):
    if message.author == client.user or not message.guild:
        return

    # add join request metadata to dyno
    if message.author.bot:
        join_requests_channel = client.join_requests_channels.get(message.guild.id)
        if join_requests_channel and message.channel.id == join_requests_channel.id:
            await handle_join_request_message(message)
            return

    if message.author.bot:
        return

    if client.user in message.mentions:
        target_user = None

        if message.reference:
            if isinstance(message.reference.resolved, discord.Message):
                target_user = message.reference.resolved.author
            elif message.reference.cached_message:
                target_user = message.reference.cached_message.author
            elif message.reference.message_id:
                try:
                    ref_msg = await message.channel.fetch_message(
                        message.reference.message_id
                    )
                    target_user = ref_msg.author
                except Exception:
                    pass

        if not target_user:
            for user in message.mentions:
                if user != client.user and not user.bot and user != message.author:
                    target_user = user
                    break

        if target_user:
            if target_user == message.author:
                await message.channel.send("You cannot thamk yourself!")
                return
            elif target_user == client.user or target_user.bot:
                pass
            else:
                UserQuery = Query()
                user_record = db.search(UserQuery.user_id == target_user.id)
                new_thanks = 1
                if user_record:
                    new_thanks = user_record[0].get("thanks", 0) + 1
                    db.update(
                        {"thanks": new_thanks}, UserQuery.user_id == target_user.id
                    )
                else:
                    db.insert({"user_id": target_user.id, "thanks": 1})

                await message.channel.send(
                    f"Logged a thamk for {target_user.mention}! They now have {new_thanks} thamks.",
                    silent=True,
                )
                return

    is_bait = message.author.id == THANK_BAIT_USER_ID
    is_thank_channel = message.channel in client.thank_channels
    is_valid_target = is_bait or is_thank_channel
    if not is_valid_target:
        return

    length = len(message.content)
    if length < 1 or length > 1019:
        return

    text = message.content

    text = "".join(filter(lambda x: x in string.printable, text))
    if not text:
        return

    text = text.strip()
    if not text:
        return

    if any((c in bad_chars) for c in text):
        return

    if "http" in text:
        return

    text = text.lower()

    if not text:
        return

    if profanity_check.predict([text])[0] > 0.5:
        return

    if is_bait:
        await bait_msg(message)
        return

    easter_egg_reply = EASTER_EGGS.get(text)
    if easter_egg_reply:
        thank_msg = await message.channel.send(easter_egg_reply)
        client.thank_pairs[message.guild.id][message.id] = thank_msg
        return

    if get_thankness(text) > 70:
        thank_msg = await message.channel.send(text.replace("n", "m"))
        client.thank_pairs[message.guild.id][message.id] = thank_msg


@client.event
async def on_message_delete(message: discord.Message):
    await delete_from_message(message)


@client.event
async def on_message_edit(before: discord.Message, _after: discord.Message):
    await delete_from_message(before)


async def delete_from_message(message: discord.Message):
    if message.author == client.user or message.author.bot:
        return

    if not message.guild:
        return

    guild_pairs = client.thank_pairs.get(message.guild.id)
    if not guild_pairs:
        return

    thank_msg = guild_pairs.pop(message.id, None)

    if thank_msg is not None:
        try:
            await thank_msg.delete()
        except discord.errors.NotFound:
            pass


def get_thankness(text: str) -> float:
    words = [w for w in text.split() if w not in FILLER_WORDS]

    length = len(words)

    if length < 1 or length > 170:
        return 0.0

    thankness = 0.0

    for word in words:
        best = 0.0
        for keyword in THANKING_WORDS:
            if keyword == word:
                best = 100.0
                break
            ratio = fuzz.ratio(keyword, word)
            if ratio > best:
                best = ratio
        thankness += best

    return thankness / length


if __name__ == "__main__":
    client.run(os.environ["THANK_TOKEN"])
