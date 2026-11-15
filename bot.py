from __future__ import annotations

import asyncio
import datetime
import os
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
        self.zero_players_since: datetime.datetime | None = (
            datetime.datetime.fromtimestamp(0, tz=datetime.timezone.utc)
        )
        self.latest_ping_messages: dict[int, discord.Message] = {}
        self.ended_session_messages: dict[int, discord.Message] = {}

    async def setup_hook(self):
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

    verified_role = discord.utils.find(lambda r: r.name == "Verified", guild.roles)
    if verified_role:
        client.verified_roles[guild.id] = verified_role

    member_info_channel = collect_channel_from_guild(
        guild, ChannelNameCollector("member-info")
    )
    if member_info_channel:
        client.member_info_channels[guild.id] = member_info_channel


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
    async with aiohttp.ClientSession(headers=headers) as session:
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

            restricted_start = member.joined_at or now

            time_restricted = now - restricted_start
            if time_restricted >= VERIFICATION_TIMEOUT:
                dm_failed = False
                try:
                    await member.send(
                        f"You have been removed from **{guild.name}** automatically after {VERIFICATION_TIMEOUT_MINUTES} minutes.\n"
                        f"This is **not a rejection**. It is a measure to prevent bots from accessing DMs after the 10 minute join window.\n\n"
                        f"If you did not get the chance to, please complete the verification form: {VERIFICATION_FORM_URL}\n\n"
                        "Feel free to rejoin at any time, but it may take some time to review the application, so **try joining the server again after a day at most**."
                        "The bot will also try to DM you to tell you when you're verified."
                    )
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
                                f"You have been removed from **{guild.name}** automatically after {VERIFICATION_TIMEOUT_MINUTES} minutes.\n"
                                f"This is **not a rejection**. It is a measure to prevent bots from accessing DMs after the 10 minute join window.\n\n"
                                f"If you did not get the chance to, please complete the verification form: {VERIFICATION_FORM_URL}\n\n"
                                "Feel free to rejoin at any time, but it may take some time to review the application, so **try joining the server again after a day at most**."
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
            f"Please note that you will be **automatically kicked after {VERIFICATION_TIMEOUT_MINUTES} minutes** of joining the server,"
            "if you are not approved yet. This is **not a rejection**. It is a measure to prevent bots from accessing server info and"
            "DMs after the 10 minute join window. Feel free to rejoin if you didn't get a chance to verify yet."
            "It may take some time to review the application, so **try joining the server again after a day at most**."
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
                    f"Please note that you will be **automatically kicked after {VERIFICATION_TIMEOUT_MINUTES} minutes** of joining the server,"
                    "if you are not approved yet. This is **not a rejection**. It is a measure to prevent bots from accessing server info and"
                    "DMs after the 10 minute join window. Feel free to rejoin if you didn't get a chance to verify yet."
                    "It may take some time to review the application, so **try joining the server again after a day at most**."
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
        if not target_user:
            try:
                target_user = await client.fetch_user(target_id)
            except Exception:
                target_user = None
    else:
        await interaction.response.send_message(
            "Please specify a user to approve (either via the `user` picker or by providing a `user_id`).",
            ephemeral=True,
        )
        return

    guild = interaction.guild

    if is_member_approved(guild.id, target_id):
        await interaction.response.send_message(
            f"{target_user} is already approved.", ephemeral=True
        )
        return

    member = guild.get_member(target_id)
    if not member:
        try:
            member = await guild.fetch_member(target_id)
        except Exception:
            member = None

    details = []
    success = True
    if member:
        restricted_role = client.restricted_roles.get(guild.id)
        verified_role = client.verified_roles.get(guild.id)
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
            await interaction.response.send_message(
                f"{target_user} is already Verified.", ephemeral=True
            )
            return
    else:
        add_approved_member(guild.id, target_id, approved_by=interaction.user.id)
        details.append("approval queued for next join")

    name_display = f"<@!{target_id}>"
    if target_user:
        name_display = target_user.mention
        if success:
            try:
                await target_user.send(
                    f"You have been approved in **{guild.name}**. If you were automatically kicked within the {VERIFICATION_TIMEOUT_MINUTES} minute timeout, you can now rejoin."
                )
            except Exception:
                traceback.print_exc()
                details.append("failed to notify user of approval")
    else:
        details.append("failed to find user to notify")

    if success:
        message_text = f"Approved {name_display}: {', '.join(details)}."
    else:
        message_text = f"Failed to approve {name_display}: {', '.join(details)}."

    await interaction.response.send_message(
        message_text, allowed_mentions=AllowedMentions.none()
    )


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
    if message.author == client.user or message.author.bot:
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
