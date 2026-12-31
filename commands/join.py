import discord
from discord.ext import commands


class Join(commands.Cog):
    def __init__(self, bot: discord.Bot):
        self.bot = bot

    @discord.slash_command(name="join", description="🌸 叫幽幽子進入你所在的語音頻道～")
    async def join(self, ctx: discord.ApplicationContext):
        music = self.bot.get_cog("Music")
        if music is None:
            await ctx.respond("🌸 留聲機還沒準備好，請稍後再試～", ephemeral=True)
            return
        await music.join_voice(ctx)


def setup(bot: discord.Bot):
    bot.add_cog(Join(bot))
