# Bangladesh News Drafts for X (free, you tap to post)

The bot finds and ranks Bangladesh news, writes the post, and sends it to your phone.
You tap "Post on X" and press Post. You are the one posting, so no X API, no developer account, no cost.

## Pick ONE delivery channel (set variable NOTIFY_CHANNEL)

### ntfy (default, easiest: no account)
1. Install the free **ntfy** app (Android or iPhone).
2. In the app: + Subscribe to topic, enter your secret topic name: `bdnow-sb7gffpg8gap2z` (anyone who knows the name can read it, so keep it private; you can use your own random name).
3. GitHub secret: `NTFY_TOPIC` = that topic name.
Tapping a notification (or its "Post on X" button) opens X with the post pre-filled.

### Telegram
@BotFather > /newbot, copy the token. Message your bot "hi", open https://api.telegram.org/botTOKEN/getUpdates and copy the chat id.
Secrets: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID. Variable: NOTIFY_CHANNEL = telegram.

### Discord
Server settings > Integrations > Webhooks > New Webhook > Copy URL. Secret: DISCORD_WEBHOOK_URL. Variable: NOTIFY_CHANNEL = discord.
Posts show as a message with a tappable "Post on X" link.

### Email
Gmail with 2-step verification on > Google Account > App passwords > create one.
Secrets: SMTP_USER (your Gmail address), SMTP_PASS (the app password), EMAIL_TO. Variable: NOTIFY_CHANNEL = email.

### WhatsApp / Messenger
Not supported: no free official way to message yourself automatically.

## Setup
1. New PUBLIC GitHub repo (unlimited free runs). Upload bot.py, requirements.txt, quotes.txt, README.md.
   Create `.github/workflows/post.yml` (Add file > Create new file, type the full path, paste the workflow).
2. Settings > Secrets and variables > Actions: add the secret(s) for your channel. Variable DRY_RUN = 1.
3. Actions > bd-news-drafts > Run workflow with "Only send a test notification" ticked. You should get a message.
4. Run it once normally in dry-run mode and read the log. When happy, set DRY_RUN = 0.

## Daily use
About 1 draft per run, none 00:00-06:00 Bangladesh time unless BREAKING. Tap, check, Post. Skip any you don't like.
Pictures: the link in the post makes X show the article's picture. Videos: add YouTube channel RSS feeds to VIDEO_FEEDS in bot.py.
Quotes/reposts: paste tweet URLs into quotes.txt (examples inside).
