# auto-seller

Sells your Roblox Limiteds for you. auto-seller checks the current offers, suggests a price and lists your copies for resale, from the console or from Discord.

![auto-seller console](docs/console.png)

## Features

- The first item opens while the rest of the inventory is still loading.
- The next items and their pictures load in advance, so after Sell the next one opens at once. Listings run in a queue, and a bar shows in colours how many items are listed, queued, failed and loaded.
- Your own offer on each item: its price, whether it comes first, and how far it is from the lowest one.
- Labels for Limited and UGC Limited items.
- Price suggestions based on the lowest offer and the average price. It never undercuts your own listing.
- Price and sales chart for 180, 90 or 30 days. Rare price jumps are marked with ▲ and do not flatten the chart.
- Setup, settings and activity right in the console. You do not have to edit any file.
- Mouse and keyboard control, and a control panel in Discord.
- Selling several items in a row, after you have checked the list.
- Cancelling a listing while it runs, and taking items off sale.
- Automatic 2FA codes from your authenticator key.
- Renewing the Roblox cookie, by itself or when you ask for it.

## Quick start

You need [Python 3.11 or newer](https://www.python.org/downloads/). Download the project:

```
git clone https://github.com/deadlysilencee/auto-seller.git
```

**Windows:** double-click `auto-seller.bat`. The first time it installs the packages it needs. It opens Windows Terminal if you have it, and makes a shortcut with an icon, `AutoSeller.lnk`, that you can keep on the desktop or the taskbar.

**Other systems**, or if you prefer the command line:

```
cd auto-seller
python -m pip install -r requirements.txt
python main.py
```

The first start asks for everything step by step:

1. Your `.ROBLOSECURITY` cookie. auto-seller checks it and shows the account.
2. The setup key of your authenticator app, which is required. See [Two-step verification](#two-step-verification).
3. How to sell, how far to go below the lowest offer, and whether you want a Discord panel.

The answers are saved to `config.json`.

> **Never share `config.json`.** It gives access to your Roblox account. Git ignores the file, so it is not uploaded.

## Controls

| Input | Action |
| --- | --- |
| Mouse, or ↑ ↓ and Enter | Choose an action |
| Digits | Type a price |
| `+` `-`, PgUp PgDn, mouse wheel | Change the price by 1 or 10 |
| ↑ from the first action, then ← → | Choose a suggested price. Enter or ↓ goes back to the actions |
| Tab | Go through the suggested prices |
| ← → | Go to earlier items and back |
| P | Change the chart period |
| Mouse over the chart | See the price and sales of these days |
| A | Activity: messages, listings of this run and your latest sales on Roblox |
| S | Settings |
| Ctrl+V or right click | Paste a cookie, key or address |
| Ctrl+C | Exit, after a question. Press it twice to exit at once |

To select text with the mouse, hold Shift in most terminals. The picture needs a window of at least 78 × 30 characters, and the chart needs about 90 columns.

The picture is sharp in terminals that support Sixel, such as Windows Terminal 1.22 or newer. Other terminals draw it with block characters.

## Settings

Press S to change settings in the console. They are saved at once, and auto-seller tells you if it has to start again. You can also edit `config.json` yourself. The main options in `Auto_Sell`:

| Setting | Meaning |
| --- | --- |
| `Ask_Before_Sell` | `true`: you confirm each item. `false`: auto-seller sells everything by itself |
| `Under_Cut` | How far to go below the lowest offer: `percent` or `robux` |
| `Keep_Copy` | How many copies of each item to keep |
| `Keep_Serials` | Keep copies with a serial number up to this one |
| `Skip_OnSale` | Leave copies that are already on sale alone |
| `Skip_If_Cheapest` | Leave your listing alone if it is already the cheapest |
| `Creators_Blacklist` | Creator IDs whose items are never sold |
| `Save_Progress` | Do not show processed items again |

`Webhook` sends Discord notifications about listings (`OnSale`) and purchases (`OnBuy`).

## Two-step verification

Roblox asks for a code when you sell, so auto-seller works only with an authenticator app. Codes by email are not supported.

1. In the Roblox security settings, turn on Authenticator App and copy the setup key.
2. Add the key to your app, and paste it into auto-seller.
3. auto-seller shows the current code. Compare it with your app.

auto-seller also checks that the app is turned on for the account. It does not solve CAPTCHAs.

## Discord panel

1. Create a bot in the [Discord Developer Portal](https://discord.com/developers/applications) and invite it to your server. It needs View Channels, Send Messages, Embed Links and Attach Files.
2. In the settings, open Discord panel and paste the token of the bot. Then enter your Discord user ID.
3. Use `/start` in Discord.

## Roblox cookie

auto-seller saves the new cookie whenever Roblox renews it. If the cookie expires, the console asks for another one and then continues where it stopped.

In the settings you can also check the cookie, change the account, or get a fresh cookie from Roblox. A fresh cookie signs out your browser and all other devices.

## Project structure

| Path | What is there |
| --- | --- |
| `main.py` | Starts the program |
| `core/seller.py` | The course of a run and the user's decisions |
| `core/inventory.py`, `core/listings.py` | Loading items, and the queue that lists them |
| `core/roblox/` | Requests to Roblox, the authenticator, items and their copies |
| `core/console/` | The console: keys, mouse, buttons and fields |
| `core/screens/` | What the console shows: items, activity, settings and the first setup |
| `core/graphics/` | Pictures and price charts |
| `discord_bot/` | The Discord panel |

## Tests

```
python -m unittest discover -s tests
```

## Help

Discord: `deadlysilence._`

## License

[MIT](LICENSE)
