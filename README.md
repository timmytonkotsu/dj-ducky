# DJ Ducky: setup

## 1. Make the bot
1. Open https://discord.com/developers/applications, click New Application and name it DJ Ducky.
2. On the Bot page, reset and copy the token. Keep it secret.
3. On OAuth2 > URL Generator, tick `bot` and `applications.commands`, then the permissions View Channels, Send Messages, Embed Links, Read Message History, Attach Files, Connect and Speak. Open the link to invite it.

## 2. Run it on your computer
**Windows:** open PowerShell and run this once:

    winget install Python.Python.3.13 Gyan.FFmpeg DenoLand.Deno

Then restart your computer and double-click `start.bat`.

**Mac:** with Homebrew installed, open Terminal and run this once:

    brew install python ffmpeg deno opus

Then type `sh ` (with a space), drag `start.command` into Terminal and press Enter.

The first start asks for your bot token and saves it in `token.txt`. Never share that file. Delete it to enter a new token.
Keep the window open: closing it turns DJ Ducky off.

## 3. Use it
- `/panel` posts the player and removes the bot's older messages in that channel.
- **Add link / file** plays or queues a link, playlist or file. Only MP3 uploads are saved.
- `/songs` privately lists your saved MP3s (8 per page, 40 at most; the oldest is deleted first).
