# AutoSeller

Sells your Roblox Limiteds for you. AutoSeller checks the current offers, suggests a price and lists your copies for resale, from the console or from Discord.

![AutoSeller console](docs/console.png)

## Features

- Price suggestions based on the lowest offer and the average price. It never undercuts your own listing.
- Price and sales chart for 180, 90 or 30 days.
- Mouse and keyboard control in the console, and a control panel in Discord.
- Selling several items in a row, after you have checked the list.
- Cancelling a listing while it runs, and taking items off sale.
- Automatic 2FA codes from an authenticator key or your mailbox.
- Automatic saving of the renewed Roblox cookie.

## Quick start

You need [Python 3.11 or newer](https://www.python.org/downloads/).

```
git clone https://github.com/deadlysilencee/auto-seller.git
cd auto-seller
python -m pip install -r requirements.txt
python main.py
```

The first start creates `config.json`. Put the value of your `.ROBLOSECURITY` cookie into `Cookie`, save the file and start AutoSeller again.

> **Never share `config.json`.** It gives access to your Roblox account. Git ignores the file, so it is not uploaded.

## Controls

| Input | Action |
| --- | --- |
| Mouse, or ↑ ↓ and Enter | Choose an action |
| Digits | Type a price |
| `+` `-`, PgUp PgDn, mouse wheel | Change the price by 1 or 10 |
| Tab | Go through the suggested prices |
| ← → | Go to earlier items and back |
| P | Change the chart period |
| Ctrl+C | Exit, after a question. Press it twice to exit at once |

To select text with the mouse, hold Shift in most terminals. The picture needs a window of at least 78 × 30 characters, and the chart needs about 90 columns.

## Settings

Everything is in `config.json`. The main options in `Auto_Sell`:

| Setting | Meaning |
| --- | --- |
| `Ask_Before_Sell` | `true`: you confirm each item. `false`: AutoSeller sells everything by itself |
| `Under_Cut` | How far to go below the lowest offer: `percent` or `robux` |
| `Keep_Copy` | How many copies of each item to keep |
| `Keep_Serials` | Keep copies with a serial number up to this one |
| `Skip_OnSale` | Leave copies that are already on sale alone |
| `Skip_If_Cheapest` | Leave your listing alone if it is already the cheapest |
| `Creators_Blacklist` | Creator IDs whose items are never sold |
| `Save_Progress` | Do not show processed items again |

`Webhook` sends Discord notifications about listings (`OnSale`) and purchases (`OnBuy`).

## Automatic 2FA

Set up one of these. If both are on, AutoSeller uses the authenticator.

- **Authenticator:** when you add an authenticator app in the Roblox security settings, copy the setup key into `Authenticator_2FA.Secret` and set `Enabled` to `true`. Some accounts can only sell this way.
- **Email:** fill in `Email_2FA`. Use an app password, not your normal one. For Gmail, [create it here](https://myaccount.google.com/apppasswords).

AutoSeller does not solve CAPTCHAs.

## Discord panel

1. Create a bot in the [Discord Developer Portal](https://discord.com/developers/applications) and invite it to your server. It needs View Channels, Send Messages, Embed Links and Attach Files.
2. In `Discord_Bot`, paste the `Token`, set `Enabled` to `true` and add your Discord user ID to `Owner_IDs`.
3. Start AutoSeller and use `/start`.

## If the cookie expires

AutoSeller saves renewed cookies by itself. If Roblox rejects the cookie anyway, paste a new one into `config.json` while AutoSeller is running, and it will continue.

## Tests

```
python -m unittest discover -s tests
```

## Help

Discord: `deadlysilence._`

## License

[MIT](LICENSE)
