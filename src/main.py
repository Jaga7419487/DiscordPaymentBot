from functools import wraps

import discord
from discord.ext import commands

from backend import start_fastapi
from bookkeeping import add_bookkeeping_record
from config_logger import get_logger
from constants import (
    BOT_DESCRIPTION,
    BOT_KEY,
    BOT_STATUS,
    INIT_STATE,
    PAYMENT_CHANNEL_ID,
    SUPPORTED_CURRENCY,
    TIMEZONE,
    USER_MAPPING,
)
from encryption import decrypt_command, encrypt_command
from firebase_manager import write_bot_log, write_log
from payment.payment_logic import (
    create_user,
    delete_user,
    init_payment_runtime,
    payment_system,
    refetch_payment_record,
    show_logs,
    show_payment_record,
)
from ping_worker import ping_bot
from session_service import get_default_store, session_cleanup_loop
from utils import B, channel_to_text, get_emoji

logger = get_logger(__name__)


class BotState:
    """A class to manage the state of the bot."""

    def __init__(self):
        self.active = INIT_STATE

    def toggle(self):
        self.active = not self.active
        return self.active


async def start_background_tasks(
    bot, *, ledger=None, payment_pipeline=None
) -> None:
    """Let the bot to handle background tasks once per bot instance."""
    if getattr(bot, "_background_tasks_started", False):
        return
    store = get_default_store()
    bot._background_tasks_started = True
    fastapi_coro = (
        start_fastapi(bot)
        if ledger is None and payment_pipeline is None
        else start_fastapi(bot, ledger=ledger, payment_pipeline=payment_pipeline)
    )
    bot._background_tasks = [
        bot.loop.create_task(ping_bot()),
        bot.loop.create_task(fastapi_coro),
        bot.loop.create_task(session_cleanup_loop(store)),
    ]


def start_bot():
    intents = discord.Intents.all()
    bot = commands.Bot(command_prefix="!", intents=intents)
    bot_state = BotState()

    async def notify_error(ctx: commands.Context, error: Exception):
        user_id = USER_MAPPING["jaga"]
        await ctx.send(f"Hey <@{user_id}>, your code bug zho")
        user = await bot.fetch_user(user_id)
        await user.send(f"Error in command {ctx.command}: {error}")

    def command_wrapper(bot_active=True, in_payment_channel=False, command_type=None):
        """
        Wrap commands with common checks and logger.

        Args:
            bot_active: Whether the bot must be active.
            in_payment_channel: Whether the command must run in the payment channel.
            command_type: The type of command to log.

        Returns:
            Callable: The command decorator.
        """

        def decorator(func):
            @wraps(func)
            async def wrapper(ctx: commands.Context, *args, **kwargs):
                if bot_active and not bot_state.active:
                    await ctx.send("Bot is not started! Call !switch to start the bot")
                    return
                if in_payment_channel and ctx.channel.id != PAYMENT_CHANNEL_ID:
                    await ctx.send("Please input the record in the **payment** channel")
                    return
                try:
                    await func(ctx, *args, **kwargs)
                    # Use a safe accessor for channel name. DMChannel objects do not have a 'name' attribute.
                    channel_name = getattr(
                        ctx.channel, "name", None
                    ) or channel_to_text(ctx.channel)
                    logger.info(
                        f"Command executed: {ctx.message.content} by {ctx.author.name} in {channel_name}"
                    )
                    if command_type:
                        write_log(
                            command_type,
                            channel_to_text(ctx.channel),
                            ctx.author.name,
                            ctx.message.content,
                            ctx.message.created_at.astimezone(TIMEZONE),
                        )
                except Exception as e:
                    logger.exception(f"Error in command {ctx.command}")
                    await notify_error(ctx, e)

            return wrapper

        return decorator

    @bot.event
    async def on_ready():
        logger.info(f"Bot started as {bot.user} (Call !switch to start/stop)")
        await bot.change_presence(activity=discord.Game(name=BOT_STATUS))
        write_bot_log()
        await start_background_tasks(bot, ledger=ledger, payment_pipeline=pipeline)

    @bot.command(hidden=True)
    @command_wrapper(bot_active=False, command_type="manage")
    async def switch(message: commands.Context):
        state = bot_state.toggle()
        await message.channel.send(B(f"Bot {'started' if state else 'stopped'}!"))

    @bot.command(hidden=True)
    @command_wrapper(command_type="read")
    async def status(message: commands.Context):
        await message.channel.send("Bot is active!")

    @bot.command(help="Show the bot information", brief="Bot information")
    @command_wrapper(command_type="read")
    async def info(message: commands.Context):
        await message.channel.send(BOT_DESCRIPTION)

    @bot.command(
        name="list",
        aliases=["l", "L"],
        help="List out all payment records stored in the bot",
        brief="List all payment records",
    )
    @command_wrapper(command_type="read")
    async def show(message: commands.Context):
        await message.channel.send(show_payment_record(message.author.id))
        refetch_payment_record()  # refetch afterwards -> immediate response & latest data

    @bot.command(
        help="Show the history of command inputs", brief="Latest command inputs"
    )
    @command_wrapper(command_type="read")
    async def history(message: commands.Context):
        response = await message.channel.send("loading...")
        await response.edit(content=show_logs(message.message.content.lower().split()))

    @bot.command(
        name="currencies",
        help="Show all the supported currencies",
        brief="All supported currencies",
    )
    @command_wrapper(command_type="read")
    async def show_all_currencies(message: commands.Context):
        response_text = (
            "### Supported currencies ([Details](https://www.iban.com/currency-codes)):\n"
            + f"```\n{', '.join([key for key in SUPPORTED_CURRENCY.keys()])}\n```"
        )
        await message.channel.send(response_text)

    @bot.command(help="Create a new user with a name", brief="Create a new user")
    @command_wrapper(in_payment_channel=True, command_type="manage")
    async def create(message: commands.Context):
        response = await message.channel.send("loading...")
        result = await create_user(bot, message)
        await response.edit(content=result)

    @bot.command(help="Delete a user if he has no debts", brief="Delete a user")
    @command_wrapper(in_payment_channel=True, command_type="manage")
    async def delete(message: commands.Context):
        response = await message.channel.send("loading...")
        result = await delete_user(bot, message)
        await response.edit(content=result)

    @bot.command(help="Enters a payment record", brief="Enters a payment record")
    @command_wrapper(in_payment_channel=True)
    async def pm(message: commands.Context):
        await payment_system(bot, message)

    @bot.command(
        aliases=["enc"], help="Encrypt a string with a key", brief="Encrypt a string"
    )
    @command_wrapper(command_type="others")
    async def encrypt(message: commands.Context):
        await encrypt_command(message)

    @bot.command(
        aliases=["dec"], help="Decrypt a string with a key", brief="Decrypt a string"
    )
    @command_wrapper(command_type="others")
    async def decrypt(message: commands.Context):
        await decrypt_command(message)

    @bot.command(hidden=True)
    @command_wrapper(command_type="others")
    async def emoji(message: commands.Context):
        emoji = str(message.message.content.upper().split()[-1])
        await message.message.add_reaction(get_emoji(emoji))

    @bot.command(hidden=True)
    @command_wrapper(command_type="others")
    async def log(message: commands.Context):
        await message.send(add_bookkeeping_record(message))

    @bot.command(hidden=True)
    @command_wrapper(command_type="others")
    async def image(ctx: commands.Context):
        # POC for image reasons - to be implemented after refactoring payment module
        channel = await bot.fetch_channel(878318098896281650)
        msg = await channel.fetch_message(1455212140129685574)

        logger.debug(f"Message attachments: {msg.attachments}")

        if msg_attachments := next(iter(msg.attachments), None):
            shared_url = "https://picsum.photos/500"  # share url for all embeds -> parallel images shown in a single embed
            
            main_embed = discord.Embed(
                title="Payment record successfully updated!",
                description="`ppl1: ppl1 owe ppl2 $741 (POC)`\n-# Updated records:\n-# ppl1 needs to pay...",
                url=shared_url
            )
            main_embed.set_image(url=msg_attachments.url)
            
            # mimic sending more attachments
            image_embed = discord.Embed(url=shared_url)
            image_embed.set_image(url=msg_attachments.url)
            
            await ctx.send(embeds=[main_embed, image_embed])

    ledger, pipeline = init_payment_runtime()
    try:
        bot.run(BOT_KEY)
    finally:
        ledger.stop_worker()


if __name__ == "__main__":
    start_bot()
