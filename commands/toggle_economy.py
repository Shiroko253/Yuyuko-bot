import discord
from discord.ext import commands
import logging

logger = logging.getLogger("SakuraBot.commands.toggle_economy")


class ToggleEconomy(commands.Cog):
    """開關伺服器經濟系統"""

    def __init__(self, bot: discord.Bot):
        self.bot = bot
        self.data_manager = bot.data_manager

    @discord.slash_command(
        name="toggle_economy",
        description="開啟或關閉本伺服器的幽靈幣系統（僅管理員）",
    )
    @discord.default_permissions(administrator=True)
    async def toggle_economy(self, ctx: discord.ApplicationContext):
        if not ctx.guild:
            await ctx.respond("只能在伺服器裡使用哦～", ephemeral=True)
            return
        if not ctx.author.guild_permissions.administrator:
            await ctx.respond("只有管理員能開關幽靈幣系統～", ephemeral=True)
            return
        if not await self.data_manager.check_backup_status(ctx, "toggle_economy"):
            return

        guild_id = str(ctx.guild.id)
        guild_conf = self.data_manager.guild_config.setdefault(guild_id, {})
        current = guild_conf.get("economy_enabled", True)
        guild_conf["economy_enabled"] = not current
        if await self.data_manager.save_all_async() is False:
            logger.critical("toggle_economy 保存失敗 guild=%s", guild_id)
            await ctx.respond("⚠️ 資料保存失敗，這次操作可能無法保留，請通知管理員～", ephemeral=True)
            return

        state = "開啟" if guild_conf["economy_enabled"] else "關閉"
        await ctx.respond(f"🌸 這個伺服器的幽靈幣系統已**{state}**。", ephemeral=True)
        logger.info(f"{ctx.author} 將 {guild_id} 經濟系統設為 {state}")


def setup(bot: discord.Bot):
    bot.add_cog(ToggleEconomy(bot))
    logger.info("經濟系統開關模組已載入")
