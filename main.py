"""Start AutoSeller."""
import asyncio
from pathlib import Path

try:
    import discord

    from core.config import ConfigFile, FileSync
    from core.console import ConsoleExit, create_console
    from core.display import Display
    from core.roblox.client import RobloxError
    from core.seller import AutoSeller
except ModuleNotFoundError as error:
    raise SystemExit(f"Missing {error.name}. Run: python -m pip install -r requirements.txt") from error

ROOT = Path(__file__).resolve().parent


async def main():
    config_file = ConfigFile(ROOT / "config.json", ROOT / "config.example.json")
    config_file.load()  # Report a typo in the file before the screen opens.
    console = create_console()
    with console.session():
        while await AutoSeller(config_file.load(), FileSync(ROOT / "blacklist/blacklist.json"),
                               FileSync(ROOT / "blacklist/seen.json"), console, config_file).start():
            Display.info("Starting again with the new settings")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, ConsoleExit):
        print("Stopped")
    except (ValueError, OSError, RobloxError, discord.DiscordException, EOFError) as error:
        raise SystemExit(str(error) or type(error).__name__) from None
