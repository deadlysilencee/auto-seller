import discord
from discord.ui import Modal, TextInput


class NumberPopup(Modal):
    """Asks for a whole number and passes it to `submit(interaction, number)`."""

    def __init__(self, title, label, submit, default=None):
        super().__init__(title=title)
        self.submit = submit
        self.number = TextInput(label=label, max_length=9, default=str(default) if default is not None else None)
        self.add_item(self.number)

    async def on_submit(self, interaction: discord.Interaction):
        value = self.number.value.strip()
        if not value.isdecimal():
            await interaction.response.send_message("Enter a whole number.", ephemeral=True)
            return
        await self.submit(interaction, int(value))
