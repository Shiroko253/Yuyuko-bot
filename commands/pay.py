from decimal import Decimal, ROUND_DOWN, InvalidOperation
import discord
from discord.ext import commands
import logging

logger = logging.getLogger("SakuraBot.commands.pay")


class Pay(commands.Cog):
    """幽靈幣轉帳"""

    def __init__(self, bot: discord.Bot):
        self.bot = bot
        self.data_manager = bot.data_manager

    @discord.slash_command(name="pay", description="把幽靈幣轉給其他靈魂～")
    async def pay(
        self,
        ctx: discord.ApplicationContext,
        member: discord.Member,
        amount: str,
    ):
        if not await self.data_manager.check_economy_enabled(ctx, "pay"):
            return
        if not await self.data_manager.check_backup_status(ctx, "pay"):
            return
        if not ctx.guild:
            await ctx.respond("轉帳只能在伺服器裡使用哦～", ephemeral=True)
            return
        if member.bot or member.id == ctx.author.id:
            await ctx.respond("不能轉給自己或機器人哦～", ephemeral=True)
            return

        try:
            amount_decimal = Decimal(amount)
            # 先捨去到小數第二位，再檢查是否大於 0（避免 0.001 變成 0.00 仍通過）
            amount_decimal = amount_decimal.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
            if amount_decimal <= 0:
                raise ValueError("金額必須大於 0")
        except (InvalidOperation, ValueError, TypeError):
            await ctx.respond("金額格式不對哦～請輸入正數", ephemeral=True)
            return

        guild_id = str(ctx.guild.id)
        sender_id = str(ctx.author.id)
        recipient_id = str(member.id)
        amount_float = float(amount_decimal)

        insufficient = False
        async with self.data_manager.balance_lock:
            guild_balance = self.data_manager.balance.setdefault(guild_id, {})
            sender_balance = float(guild_balance.get(sender_id, 0.0))
            if sender_balance < amount_float:
                insufficient = True
            else:
                guild_balance[sender_id] = round(sender_balance - amount_float, 2)
                guild_balance[recipient_id] = round(float(guild_balance.get(recipient_id, 0.0)) + amount_float, 2)
                new_sender = guild_balance[sender_id]
                new_recipient = guild_balance[recipient_id]

        if insufficient:
            await ctx.respond(
                f"你的幽靈幣不足，目前只有 **{sender_balance:.2f}**。",
                ephemeral=True,
            )
            return

        # 先 defer，避免 save_all_async 耗時導致互動逾時 (10062)
        await ctx.defer()
        if await self.data_manager.save_all_async() is False:
            logger.critical("轉帳保存失敗 guild=%s", ctx.guild.id if ctx.guild else "DM")
            await ctx.followup.send("⚠️ 資料保存失敗，這次轉帳可能無法保留，請通知管理員～", ephemeral=True)
            return
        embed = discord.Embed(
            title="🌸 幽靈幣轉帳成功",
            description=(
                f"{ctx.author.mention} 轉給 {member.mention} **{amount_float:.2f}** 幽靈幣～\n\n"
                f"**你的餘額:** {new_sender:.2f}\n"
                f"**對方餘額:** {new_recipient:.2f}"
            ),
            color=discord.Color.from_rgb(255, 182, 193),
        )
        await ctx.followup.send(embed=embed)
        logger.info(f"{sender_id} 轉帳 {amount_float:.2f} 給 {recipient_id}")


def setup(bot: discord.Bot):
    bot.add_cog(Pay(bot))
    logger.info("轉帳模組已載入")
