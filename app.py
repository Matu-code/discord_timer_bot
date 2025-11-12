# app.py
import discord
from discord.ext import commands
import asyncio
import httpx
import re
import os
from collections import defaultdict
from datetime import datetime, timedelta
import parsedatetime as pdt
from dotenv import load_dotenv
from typing import Optional, Dict, Any

load_dotenv()

# ======================
# CONFIG
# ======================
class Config:
    OLLAMA_URL = os.getenv('OLLAMA_URL')
    MODEL = os.getenv('OLLAMA_MODEL')
    BOT_TOKEN = os.getenv('BOT_TOKEN')
    MAX_MESSAGE_LENGTH = 300
    MAX_TIMER_MINUTES = 1440  # 24 hours
    MAX_AT_DELAY_HOURS = 24

    @classmethod
    def validate(cls):
        if not cls.BOT_TOKEN or cls.BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
            raise ValueError("BOT_TOKEN is missing or invalid!")
        if not cls.OLLAMA_URL or not cls.MODEL:
            raise ValueError("OLLAMA_URL and OLLAMA_MODEL must be set!")


# ======================
# LLM PARSER
# ======================
class LLMParser:
    PROMPT_TEMPLATE = """
    You are a timer bot. Analyze and respond with ONLY:

    - "NO TIMER"
    - "AT HH:MM"     → for "at 23:00", "come at 9 PM"
    - "AFTER X UNIT" → for "in 5 min", "after 2 hours", "brb 30 sec"

    Use 24h format. X = number. UNIT = min/hour/sec.

    Message: "{message}"
    Answer:
    """.strip()

    def __init__(self, url: str, model: str):
        self.url = url
        self.model = model
        self.client = httpx.AsyncClient()

    async def ask(self, message: str) -> str:
        prompt = self.PROMPT_TEMPLATE.format(message=message)
        try:
            response = await self.client.post(
                self.url,
                json={"model": self.model, "prompt": prompt, "stream": False},
                timeout=60.0
            )
            response.raise_for_status()
            return response.json().get("response", "").strip()
        except Exception as e:
            print(f"[LLM Error] {e}")
            return ""

    async def close(self):
        await self.client.aclose()


# ======================
# TIME PARSER
# ======================
class TimeParser:
    def __init__(self):
        self.cal = pdt.Calendar()

    def parse_relative(self, text: str) -> Optional[timedelta]:
        """Parse 'in 5 min', '2 hours', etc."""
        # Use regex to extract number + unit
        num_match = re.search(r"(\d+(?:\.\d+)?)", text)
        unit_match = re.search(r"(second|minute|hour|sec|min|hr|s|m|h)", text, re.IGNORECASE)

        if not num_match:
            return None

        amount = float(num_match.group(1))
        unit = (unit_match.group(1)[0].lower() if unit_match else 'm')

        if unit in ('h', 'hour'):
            return timedelta(hours=amount)
        elif unit in ('m', 'min', 'minute'):
            return timedelta(minutes=amount)
        elif unit in ('s', 'sec', 'second'):
            return timedelta(seconds=amount)
        return None

    def parse_absolute(self, text: str, now: datetime) -> Optional[datetime]:
        """Parse 'at 23:00' → datetime"""
        match = re.search(r"(\d{1,2}):(\d{2})", text)
        if not match:
            return None

        try:
            hour, minute = int(match.group(1)), int(match.group(2))
            if not (0 <= hour <= 23 and 0 <= minute <= 59):
                return None

            target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if target < now:
                target += timedelta(days=1)
            if (target - now).total_seconds() > Config.MAX_AT_DELAY_HOURS * 3600:
                return None
            return target
        except:
            return None


# ======================
# TIMER MANAGER
# ======================
class TimerManager:
    def __init__(self):
        self.active_timers: Dict[int, asyncio.Task] = {}
        self.cancel_events: Dict[int, asyncio.Event] = defaultdict(asyncio.Event)
        self.channels: Dict[int, discord.TextChannel] = {}

    def start_timer(self, user_id: int, channel: discord.TextChannel, delay: float, label: str, user: discord.User):
        self.cancel(user_id)  # Cancel any existing

        self.channels[user_id] = channel
        self.cancel_events[user_id].clear()

        async def timer_task():
            try:
                await asyncio.sleep(delay)
                if self.cancel_events[user_id].is_set():
                    return
                await channel.send(f"DING! {user.mention}, your timer for **{label}** is up!")
            except asyncio.CancelledError:
                pass
            except Exception as e:
                print(f"[Timer Error] {e}")
            finally:
                self.cleanup(user_id)

        task = asyncio.create_task(timer_task())
        self.active_timers[user_id] = task

    def cancel(self, user_id: int):
        if user_id in self.active_timers:
            task = self.active_timers[user_id]
            if not task.done():
                self.cancel_events[user_id].set()
                task.cancel()
            self.cleanup(user_id)

    def cancel_all(self):
        for uid in list(self.active_timers.keys()):
            self.cancel(uid)

    def cleanup(self, user_id: int):
        self.active_timers.pop(user_id, None)
        self.cancel_events.pop(user_id, None)
        self.channels.pop(user_id, None)

    def get_channel(self, user_id: int) -> Optional[discord.TextChannel]:
        return self.channels.get(user_id)

    def has_active(self, user_id: int) -> bool:
        task = self.active_timers.get(user_id)
        return task is not None and not task.done()


# ======================
# MAIN BOT CLASS
# ======================
class TimerBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True

        super().__init__(
            command_prefix="!",
            intents=intents,
            # status=discord.Status.invisible
        )

        self.llm = LLMParser(Config.OLLAMA_URL, Config.MODEL)
        self.time_parser = TimeParser()
        self.timer_manager = TimerManager()

        self.add_commands()
        self.setup_events()

    def add_commands(self):
        @self.command(name="cancel")
        async def cancel(ctx, target: str = None):
            await self.handle_cancel(ctx, target)

        @self.command(name="help_timer")
        async def help_timer(ctx):
            embed = discord.Embed(title="Timer Bot Help", color=0x00ff00)
            embed.add_field(name="Set Timer", value="`brb 5 min`, `at 23:00`, `in 2 hours`", inline=False)
            embed.add_field(name="Cancel", value="`!cancel` or `!cancel @user` or `!cancel all` (admin)", inline=False)
            embed.add_field(name="Auto-Cancel", value="Timer cancels if you join voice!", inline=False)
            await ctx.send(embed=embed)

    def setup_events(self):
        @self.event
        async def on_ready():
            print(f"{self.user} is online @ {datetime.now().strftime('%H:%M EET')}")
            print("Supports: 'at 23:00', 'after 5 min', 'brb 2 hours', '!cancel'")

        @self.event
        async def on_message(message):
            if message.author.bot:
                return
            if len(message.content) > Config.MAX_MESSAGE_LENGTH:
                return await self.process_commands(message)

            content = message.content.strip().lower()
            if content == "!cancel":
                await self.handle_cancel(message)
                return

            await self.process_timer_message(message)
            await self.process_commands(message)

        @self.event
        async def on_voice_state_update(member, before, after):
            if member.bot:
                return
            user_id = member.id
            if not self.timer_manager.has_active(user_id):
                return
            if before.channel is None and after.channel is not None:
                channel = self.timer_manager.get_channel(user_id)
                if channel and channel.permissions_for(member.guild.me).send_messages:
                    await channel.send(f"Timer cancelled — {member.mention} joined **{after.channel.name}**!")
                else:
                    for ch in member.guild.text_channels:
                        if ch.permissions_for(member.guild.me).send_messages:
                            await ch.send(f"Timer cancelled — {member.mention} joined VC!")
                            break
                self.timer_manager.cancel(user_id)

    # ======================
    # COMMAND: CANCEL
    # ======================
    async def handle_cancel(self, ctx_or_msg, target: str = None):
        author = ctx_or_msg.author
        is_ctx = hasattr(ctx_or_msg, "send")

        async def send(msg):
            if is_ctx:
                await ctx_or_msg.send(msg)
            else:
                await ctx_or_msg.channel.send(msg)

        # !cancel all (admin)
        if target and target.lower() == "all":
            if not author.guild_permissions.administrator:
                await send(f"{author.mention}, only admins can cancel all.")
                return
            count = sum(1 for t in self.timer_manager.active_timers.values() if t and not t.done())
            self.timer_manager.cancel_all()
            await send(f"Cancelled **{count}** active timers.")
            return

        # !cancel @user
        if target:
            member = None
            if getattr(ctx_or_msg, "message", None) and ctx_or_msg.message.mentions:
                member = ctx_or_msg.message.mentions[0]
            else:
                try:
                    member = await commands.MemberConverter().convert(ctx_or_msg, target)
                except:
                    pass
            if not member:
                await send(f"User `{target}` not found.")
                return
            if not self.timer_manager.has_active(member.id):
                await send(f"{member.mention} has no active timer.")
                return
            self.timer_manager.cancel(member.id)
            await send(f"{author.mention} cancelled timer for {member.mention}!")
            return

        # !cancel (self)
        if not self.timer_manager.has_active(author.id):
            await send(f"You have no active timer, {author.mention}.")
            return
        self.timer_manager.cancel(author.id)
        await send(f"Timer cancelled, {author.mention}.")

    # ======================
    # TIMER DETECTION
    # ======================
    async def process_timer_message(self, message):
        content = message.content
        llm_response = await self.llm.ask(content)

        if "NO TIMER" in llm_response.upper():
            return

        user = message.author
        channel = message.channel
        now = datetime.now()

        # Cancel existing
        self.timer_manager.cancel(user.id)

        if "AT" in llm_response.upper():
            target_time = self.time_parser.parse_absolute(llm_response, now)
            if not target_time:
                return
            delay = (target_time - now).total_seconds()
            time_str = target_time.strftime("%H:%M")
            await channel.send(
                f"Timer set for **{time_str}** ({user.mention})\n"
                f"That's in **{int(delay // 60)} minutes**.\n"
                f"Use `!cancel` to stop."
            )
            self.timer_manager.start_timer(user.id, channel, delay, f"at {time_str}", user)

        elif "AFTER" in llm_response.upper():
            delta = self.time_parser.parse_relative(llm_response)
            if not delta:
                return
            total_seconds = delta.total_seconds()
            if total_seconds < 6 or total_seconds > Config.MAX_TIMER_MINUTES * 60:
                return

            minutes = int(total_seconds // 60)
            seconds = int(total_seconds % 60)
            if minutes > 0:
                label = f"{minutes} minute{'s' if minutes != 1 else ''}"
            else:
                label = f"{seconds} second{'s' if seconds != 1 else ''}"

            await channel.send(
                f"Timer started: {user.mention}, ping in **{label}**!\n"
                f"Use `!cancel` to stop."
            )
            self.timer_manager.start_timer(user.id, channel, total_seconds, label, user)

    async def close(self):
        await self.llm.close()
        await super().close()


# ======================
# RUN
# ======================
if __name__ == "__main__":
    try:
        Config.validate()
        bot = TimerBot()
        bot.run(Config.BOT_TOKEN)
    except Exception as e:
        print(f"[Startup Error] {e}")
    finally:
        if 'bot' in locals():
            asyncio.run(bot.close())