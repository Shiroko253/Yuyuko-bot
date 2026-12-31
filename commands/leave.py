import discord
from discord.ext import commands


class Leave(commands.Cog):
    def __init__(self, bot: discord.Bot):
        self.bot = bot

    @discord.slash_command(name="leave", description="🌸 讓幽幽子停止播放、清空歌單並離開語音頻道～")
    async def leave(self, ctx: discord.ApplicationContext):
        music = self.bot.get_cog("Music")
        if music is None:
            await ctx.respond("🌸 留聲機還沒準備好，請稍後再試～", ephemeral=True)
            return
        await music.leave_voice(ctx)


def setup(bot: discord.Bot):
    bot.add_cog(Leave(bot))
