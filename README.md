# tg-roulette — anonymous random-chat Telegram bot

Pairs two strangers and relays messages between them. Identity stays private
unless someone chooses `/link`. Premium unlocks a **real gender filter**.

## Commands
| Command | Does |
|---|---|
| `/next` | drop current partner, find a new one |
| `/stop` | end the chat |
| `/link` | share **your** Telegram profile with the partner (opt-in) |
| `/rules` | chat rules |
| `/media` | choose which media you receive |
| `/profile` | view / edit your anonymous profile (nickname, age, gender, about) |
| `/premium` | buy premium → shows owner's UPI QR |
| `/invite` | invite link → earn searches |
| `/blocklist` | blocked users + unblock |
| `/del` | reply to your message to delete it **for both sides** |
| `/block` | block & leave current partner |
| `/filter` | (premium) choose gender of next partner |

Admin: `/whoami`, `/grant <user_id> [days]`

## Matching
- Free = completely random.
- Premium = only matched with the gender you picked (`/filter`).
- **New-user placement boost** (owner-branded as the fresh-user experience):
  a new user gets a female partner after `5` males, then after `9` more,
  then every `10`. Configure in `bot.py` → `BOOST_SCHEDULE`.
  (Only ever places *real* registered users; never fake accounts.)

## Setup
1. Create a bot with @BotFather → copy the token.
2. Edit `~/.config/tg-roulette/config.json`:
   - `token` — the BotFather token
   - `admin_id` — your Telegram numeric id (so `/grant` works)
   - `upi_qr` — path to your UPI QR image; `upi_id` — your UPI id
   - `free_searches_per_day`, `invite_reward`, `premium_price`, `premium_days`
3. Run: `./run.sh start`  (log: `./run.sh log`, stop: `./run.sh stop`)

## Premium payment flow
`/premium` → "Show UPI QR" → user pays → "I've paid" → bot DMs the admin →
admin runs `/grant <user_id> 30` → premium on.

## Notes
- Needs continuous internet. Hosting options: this phone (Termux, may be killed
  by HyperOS), or a free always-on cloud host.
- Premium file: `~/.config/tg-roulette/config.json`; data: `bot.db` (SQLite).
