import discord
from discord.ext import commands
import asyncio
import httpx
import re
from collections import defaultdict
from datetime import datetime, timedelta
import parsedatetime as pdt
from dotenv import load_dotenv
import os

load_dotenv()

# ======================
# OLLAMA CONFIG
# ======================

OLLAMA_URL = os.getenv('OLLAMA_URL')
MODEL = os.getenv('OLLAMA_MODEL')

# ======================
# BOT SETUP
# ======================
intents = discord.Intents.default()
intents.message_content = True
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents, status=discord.Status.invisible)

# ======================
# TIMER TRACKING
# ======================
active_timers = defaultdict(lambda: None)      # user_id -> asyncio.Task
cancel_events = defaultdict(lambda: asyncio.Event())  # user_id -> Event

# ======================
# DATETIME PARSER
# ======================
cal = pdt.Calendar()

# ======================
# Channel Tracker
# ======================
timer_channels = {}

# ======================
# OLLAMA HELPER
# ======================
async def ask_ollama(prompt: str) -> str:
    async with httpx.AsyncClient() as client:
        try:
            response = await client.post(
                OLLAMA_URL,
                json={
                    "model": MODEL,
                    "prompt": prompt,
                    "stream": False
                },
                timeout=60.0  # Be generous
            )
            response.raise_for_status()
            return response.json().get("response", "").strip()
        except httpx.ConnectError as e:
            print(f"[Ollama Error] Cannot connect: {e}")
            return "Sorry, I couldn't reach the timer service."
        except httpx.TimeoutException:
            print("[Ollama Error] Request timed out")
            return ""
        except httpx.HTTPStatusError as e:
            print(f"[Ollama Error] HTTP {e.response.status_code}: {e.response.text}")
            return ""
        except Exception as e:
            print(f"[Ollama Error] {e}")
            return ""

# ======================
# ON READY
# ======================
@bot.event
async def on_ready():
    print(f"{bot.user} is online (invisible) @ {datetime.now().strftime('%H:%M EET')}")
    print("Supports: 'at 23:00', 'after 5 min', 'brb 2 hours', '!cancel'")

# ======================
# CANCEL COMMAND (ENHANCED)
# ======================
@bot.command()
async def cancel(ctx, target: str = None):
    author = ctx.author

    # --- CASE 1: !cancel all (Admins only) ---
    if target and target.lower() == "all":
        if not ctx.author.guild_permissions.administrator:
            await ctx.send(f"{author.mention}, only admins can cancel all timers.")
            return

        count = 0
        for uid, task in list(active_timers.items()):
            if task and not task.done():
                cancel_events[uid].set()
                task.cancel()
                active_timers[uid] = None
                count += 1
        await ctx.send(f"Cancelled **{count}** active timers.")
        return

    # --- CASE 2: !cancel @user ---
    if target:
        member = None
        # Try mention
        if ctx.message.mentions:
            member = ctx.message.mentions[0]
        else:
            # Try name/nick
            try:
                member = await commands.MemberConverter().convert(ctx, target)
            except:
                pass

        if not member:
            await ctx.send(f"User `{target}` not found.")
            return

        user_id = member.id
        if user_id not in active_timers or not active_timers[user_id] or active_timers[user_id].done():
            await ctx.send(f"{member.mention} has no active timer.")
            return

        cancel_events[user_id].set()
        active_timers[user_id].cancel()
        active_timers[user_id] = None
        await ctx.send(f"{author.mention} cancelled timer for {member.mention}!")
        return

    # --- CASE 3: !cancel (self) ---
    user_id = author.id
    if user_id not in active_timers or not active_timers[user_id] or active_timers[user_id].done():
        await ctx.send(f"You have no active timer, {author.mention}.")
        return

    cancel_events[user_id].set()
    active_timers[user_id].cancel()
    active_timers[user_id] = None
    await ctx.send(f"Timer cancelled, {author.mention}.")

# ======================
# MAIN MESSAGE HANDLER
# ======================
@bot.event
async def on_message(message):
    if message.author.bot:
        return

    content = message.content.strip()
    if len(content) > 300:
        await bot.process_commands(message)
        return

    # --- CANCEL COMMAND ---
    if content.lower() == "!cancel":
        user_id = message.author.id
        if user_id in active_timers and active_timers[user_id] and not active_timers[user_id].done():
            cancel_events[user_id].set()
            active_timers[user_id].cancel()
            active_timers[user_id] = None
            await message.channel.send(f"Timer cancelled, {message.author.mention}.")
        else:
            await message.channel.send(f"No active timer to cancel, {message.author.mention}.")
        return

    # --- TIMER DETECTION VIA LLM ---
    prompt = f"""
    You are a timer bot. Analyze and respond with ONLY:

    - "NO TIMER"
    - "AT HH:MM"     → for "at 23:00", "come at 9 PM"
    - "AFTER X UNIT" → for "in 5 min", "after 2 hours", "brb 30 sec"

    Use 24h format. X = number. UNIT = min/hour/sec.

    Message: "{content}"
    Answer:
        """.strip()

    llm_response = await ask_ollama(prompt)

    if "NO TIMER" in llm_response.upper():
        await bot.process_commands(message)
        print(f"[LLM] {content} → {llm_response}")
        return

    user = message.author
    channel = message.channel
    user_id = user.id
    now = datetime.now()

    # Cancel any existing timer
    if user_id in active_timers and active_timers[user_id] and not active_timers[user_id].done():
        cancel_events[user_id].set()
        active_timers[user_id].cancel()

    # Reset cancel event
    cancel_events[user_id] = asyncio.Event()

    # --- CASE 1: AT HH:MM ---
    if "AT" in llm_response.upper():
        time_match = re.search(r"(\d{1,2}):(\d{2})", llm_response)
        if time_match:
            try:
                hour = int(time_match.group(1))
                minute = int(time_match.group(2))
                if not (0 <= hour <= 23 and 0 <= minute <= 59):
                    raise ValueError("Invalid time")

                target_time = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
                if target_time < now:
                    target_time += timedelta(days=1)  # Tomorrow

                delay = (target_time - now).total_seconds()
                if delay > 86400:  # >24h
                    await channel.send(f"Too far ahead, {user.mention}.")
                    await bot.process_commands(message)
                    return

                time_str = target_time.strftime("%H:%M")
                await channel.send(
                    f"Timer set for **{time_str}** ({user.mention})\n"
                    f"That's in **{int(delay // 60)} minutes**.\n"
                    f"Use `!cancel` to stop."
                )

                await start_timer(user, channel, user_id, delay, f"at {time_str}")
                await bot.process_commands(message)
                return

            except Exception as e:
                print(f"[Time Parse Error] {e}")
                # Continue to fallback

    elif "AFTER" in llm_response.upper():
        # --- CASE: AFTER X UNIT ---
        num_match = re.search(r"(\d+)", llm_response)
        unit_match = re.search(r"(minute|hour|second|min|hr|sec|m|h|s)", llm_response, re.IGNORECASE)

        if not num_match:
            await bot.process_commands(message)
            return

        amount = int(num_match.group(1))
        unit = unit_match.group(1).lower() if unit_match else "m"

        if "h" in unit or "hour" in unit:
            minutes = amount * 60
        elif "s" in unit or "second" in unit:
            minutes = amount / 60
        else:
            minutes = amount

        if minutes < 0.1 or minutes > 1440:
            await bot.process_commands(message)
            return

        unit_display = "second" if "s" in unit else "minute" if "m" in unit else "hour"
        plural = "s" if amount != 1 else ""
        await channel.send(
            f"Timer started: {user.mention}, ping in **{amount} {unit_display}{plural}**!\n"
            f"Use `!cancel` to stop."
        )
        await start_timer(user, channel, user_id, minutes * 60, f"{amount} {unit_display}{plural}")

    else:
        # --- UNKNOWN FORMAT ---
        await bot.process_commands(message)
        return

    await bot.process_commands(message)

# ======================
# TIMER STARTER
# ======================
async def start_timer(user, channel, user_id, delay_seconds, label):
    timer_channels[user_id] = channel  # Track channel

    async def run_timer():
        try:
            await asyncio.sleep(delay_seconds)
            if cancel_events[user_id].is_set():
                return
            await channel.send(f"DING! {user.mention}, your timer for **{label}** is up!")
        except asyncio.CancelledError:
            pass
        except Exception as e:
            print(f"[Timer Error] {e}")
        finally:
            active_timers[user_id] = None
            timer_channels.pop(user_id, None)

    task = asyncio.create_task(run_timer())
    active_timers[user_id] = task

# ======================
# VOICE STATE LISTENER (Auto-cancel on VC join)
# ======================
@bot.event
async def on_voice_state_update(member, before, after):
    user_id = member.id
    if member.bot or user_id not in active_timers:
        return

    task = active_timers[user_id]
    if not task or task.done():
        return

    was_in_vc = before.channel is not None
    now_in_vc = after.channel is not None

    if not was_in_vc and now_in_vc:
        cancel_events[user_id].set()
        task.cancel()
        active_timers[user_id] = None

        # Prefer original timer channel
        notify_channel = timer_channels.get(user_id)
        if not notify_channel or not notify_channel.permissions_for(member.guild.me).send_messages:
            # Fallback: first writable text channel
            for ch in member.guild.text_channels:
                if ch.permissions_for(member.guild.me).send_messages:
                    notify_channel = ch
                    break

        if notify_channel:
            await notify_channel.send(
                f"Timer cancelled — {member.mention} joined **{after.channel.name}**!"
            )

        # Clean up
        timer_channels.pop(user_id, None)

# ======================
# HELP COMMAND
# ======================
@bot.command()
async def help_timer(ctx):
    embed = discord.Embed(title="Timer Bot", color=0x00ff00)
    embed.add_field(name="Future", value="`brb 5 min`, `come in 2 hours`, `at 23:00`", inline=False)
    embed.add_field(name="Past = No Timer", value="`I did this before 2 hours`", inline=False)
    embed.add_field(name="Cancel", value="`!cancel`", inline=False)
    await ctx.send(embed=embed)

# ======================
# RUN BOT
# ======================

if __name__ == "__main__":
    # === REPLACE THIS WITH YOUR REAL BOT TOKEN ===
    BOT_TOKEN = os.getenv("BOT_TOKEN")
    # =============================================

    if BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
        print("ERROR: Replace BOT_TOKEN with your real Discord bot token!")
    else:
        bot.run(BOT_TOKEN)