import discord
from discord import app_commands
from discord.ext.commands import Bot, Context, when_mentioned

from core.display import Display
from discord_bot.visuals.view import ControlPanel


async def start(seller):
    try:
        await run_bot(seller, prefix_commands=True)
    except discord.PrivilegedIntentsRequired:
        # Slash commands work without reading messages, so only the prefix command is lost.
        Display.info(f"{seller.bot_prefix}start is off because Message Content Intent is disabled for your bot in the "
                     "Discord Developer Portal. Use /start instead.")
        await run_bot(seller, prefix_commands=False)


async def run_bot(seller, *, prefix_commands):
    # The bot never joins voice channels, so skip warnings about missing voice libraries.
    discord.VoiceClient.warn_nacl = discord.VoiceClient.warn_dave = False
    intents = discord.Intents.default()
    intents.message_content = prefix_commands
    bot = Bot(command_prefix=seller.bot_prefix if prefix_commands else when_mentioned, intents=intents)

    @bot.event
    async def on_ready():
        seller.discord_state = "online"
        await bot.tree.sync()

    @bot.event
    async def on_message_delete(message):
        if seller.control_panel and seller.control_panel.message == message:
            seller.control_panel.stop()
            seller.control_panel = None

    @bot.hybrid_command(name="start", description="Open the limited resale panel")
    @app_commands.describe(channel="The channel to send the control panel to")
    async def start_command(ctx: Context, channel: discord.TextChannel = None):
        await ctx.defer()
        # The panel sells items, so without a list only the owner of the Discord application gets in.
        allowed = ctx.author.id in seller.owners_list if seller.owners_list else await bot.is_owner(ctx.author)
        if not allowed:
            return await ctx.reply("You do not have permission to open the panel. Ask the owner to add your "
                                   "Discord user ID to Owner_IDs.")
        async with seller.action_lock:
            if seller.auto_sell or not seller.items:
                return await ctx.reply("The panel is available during manual selling.")
            if seller.control_panel:
                return await ctx.reply(f"A panel is already open: {seller.control_panel.message.jump_url}")
            try:
                await ControlPanel(seller, channel or ctx.channel, ctx).start()
            except discord.Forbidden:
                return await ctx.reply("I need View Channel, Send Messages, Embed Links and Attach Files to post the panel. "
                                       "Run /start in a channel where I have these permissions.")
            await ctx.reply(f"Opened control panel: {seller.control_panel.message.jump_url}")

    async with bot:
        try:
            await bot.start(seller.bot_token)
        finally:
            if seller.control_panel:
                seller.control_panel.stop()
                try:
                    await seller.control_panel.message.delete()
                except discord.HTTPException:
                    pass
