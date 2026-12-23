# inbox-sorter

A small self-hosted replacement for Sanebox's "train by moving" sorting. It works with any IMAP account and runs in a Docker container, for example on a Raspberry Pi.

> inbox-sorter is an independent open-source project. It is not affiliated with, endorsed by or sponsored by SaneBox, Inc. "SaneBox" is a trademark of its owner and is only mentioned to describe compatibility with existing SaneBox folders.

## How it works

- **Training folders.** Only folders whose name starts with `@` (such as `@SaneLater` and `@SaneNews`) are used. The sorter finds them on the server by itself, including new ones you create later. When you move a message into one of them, the sorter remembers the sender and files their future mail there. Other folders are never learned from or filed into. `@SaneLater` is the fallback for mail nothing else could classify: it never creates rules or teaches the AI, and moving a message into it removes that sender's rule.
- **Retraining.** Moving a filed message back to the inbox, or into another training folder, updates the rule.
- **New mail.** The sorter watches the inbox with IMAP IDLE and moves mail from known senders right away. Mail from unknown senders stays in the inbox.
- **Domain rules.** When two or more senders from the same domain end up in the same folder, the sorter replaces their rules with one rule for the whole domain, so new senders from that domain are filed too. Public mail providers (Gmail, Outlook, iCloud, Ziggo, KPN and so on) and your own domain never get a domain rule; add more with `no_domain_rules`. Moving one sender's message elsewhere makes an exception for just that sender.
- **Expiry and archive.** On the web UI's Archive page you can give any @-folder an expiry in days. Mail in that folder older than the expiry moves to `@SaneArchive` (the first folder starting with `@SaneArchive` if there's no exact match). The archive folder is never used for training, and mail you take back out of it isn't archived again. On the same page (Archive & delete) you choose per folder whether old mail is archived or deleted instead; deleted mail goes to your Trash folder, or is removed for good when the server has none. The archive folder itself can be set to delete.
- **Unknown senders.** Like Sanebox, mail from senders without a rule is sorted by a strictness setting (Rules page, or `unknown_senders` in the config). *Strict* (the default, like Sanebox) keeps only people you've written to in the inbox: everyone else goes to `@SaneLater`, except mail that is clearly a newsletter (`@SaneNews`) or a receipt or invoice (`@SaneBulk`). *Bulk only* moves just newsletters and other bulk mail to `@SaneLater`. *Off* leaves unknown senders in the inbox. Contacts are learned from your Sent folder. Moving a message back to the inbox keeps that sender there.
- **@SaneCC and automatic replies.** With an `@SaneCC` folder, mail where you are only on CC (not in To) goes there. Out-of-office and other automatic replies go to `@SaneLater`. Both can be switched off on the Settings page.
- **Snooze.** Move a message into `@SaneTomorrow` (back tomorrow morning), `@SaneNextWeek` (back next Monday morning) or a folder of your own like `@SaneSnooze3h`, `@SaneSnooze2d` or `@SaneSnooze1w`. When the time comes it returns to the inbox, marked unread. The Snoozed page lists what's waiting.
- **No replies.** Mail you sent that hasn't been answered after a few days (3 by default) is listed on the No replies page, and copied into `@SaneNoReplies` if that folder exists. The copy disappears when a reply arrives. Replies are matched by the `In-Reply-To` and `References` headers, looking back 4 weeks.
- **Daily Digest.** Once a day (07:00 by default) a summary of everything filed out of the inbox lands in the inbox, grouped by folder. It's built on the Pi and appended to your mailbox directly; no mail is sent.
- **Subject rules.** "Subject like" rules on the Rules page (or `subject:` in the config) beat sender and domain rules. Subjects match loosely: case, accents, numbers, dates, month and day names, `Re:`/`Fwd:` prefixes and small spelling differences don't matter, so "invoice" matches "RE: Your invoices 2026-117 for May". How strict this is can be set on the Settings page (100% means every word must be there exactly).
- **Trained senders bring their mail along.** When you move a message to train a sender, the sender's other mail in the inbox and in the @-folders moves to the new folder too. Mail that a subject rule sends elsewhere stays put. The black hole, the archive and the special folders (snooze, @SaneCC, @SaneNoReplies, the ASSP spam folders) are left alone. Settings can switch this off.
- **One sender, two folders.** When you file mail from a sender into a different folder while other mail from that sender is still in its usual folder, the sorter learns a subject rule for that sender (for example *shop@example.com with subject like "invoice order"* to `@SaneBulk`) and keeps the sender's own rule for everything else. Moving such mail back to the usual folder removes the subject rule. If nothing from the sender is left in the old folder, or three of its subject rules point at the same new folder, the sender itself moves. You can add these rules yourself as `sender | words` on the Rules page, or with `sender:` and `subject:` together in the config.
- **Deep Clean.** The Deep Clean page groups everything already in your inbox by sender. Move all of one sender's mail to an @-folder in one go, optionally with a rule for the future. Picking the black hole also unsubscribes.
- **Local AI model.** For senders without a rule who aren't your contacts, a small model reads the subject and the start of the body and files the mail the way you would. It learns from the mail already in your inbox and @-folders (up to 150 per folder at the start) and from every message you move, so moving a message back corrects it. It only acts when it's at least 85% sure (adjustable); otherwise the unknown-sender setting decides. It starts in *suggest only* mode, which logs its guesses on the Activity page without moving anything; switch it to *on* on the Settings page once the guesses look right. It runs inside the sorter and needs no download.
- **Optional LLM.** When the built-in model isn't sure, it can ask a local LLM served by [Ollama](https://ollama.com) (default `gemma3:1b`), in a second container on the Pi. Off by default; see [deploy/DEPLOY.md](deploy/DEPLOY.md).
- **Settings.** Digest on/off and time, snooze wake-up time, no-reply days, black-hole grace period and the CC/auto-reply switches and the AI model. Times follow the `TZ` setting.
- **Starting from Sanebox.** Sanebox has no export, so on first start the sorter reads the newest messages already in your training folders (up to `bootstrap_limit` per folder) and seeds rules from them. Existing inbox mail is never touched.
- **Rules.** Learned rules are per sender address. You can also add fixed sender, domain or subject rules in the config or with the CLI. A sender rule beats a domain rule, and a domain rule covers subdomains.
- **One-click unsubscribe.** Moving a message into the black-hole folder (for example `@SaneBlackHole`) blocks the sender, so their future mail goes straight to the black hole. Everything that lands in the black hole is marked as read. If you set `trash_folder`, black-holed mail moves on to the trash after a grace period (7 days by default, like Sanebox; 0 on the Settings page trashes it right away). The sorter also unsubscribes, using the message's `List-Unsubscribe` header: a one-click HTTPS request (RFC 8058) when the sender supports it, otherwise an unsubscribe email if you've configured SMTP. When a sender only offers a web page, the web UI lists the link so you can finish it yourself. Moving a black-holed message back to the inbox unblocks the sender.
- **Web UI.** Browse, add, change and delete rules, see how much was filed per day and per folder, how often you moved something back, and the unsubscribe log. It runs on port 8000 with a login page (user `admin`, password from `.env`).
- **Several people, several accounts.** The admin adds users on the Users page; each person logs in with their own password and adds their own mail accounts on the Accounts page (Gmail, Outlook.com, iCloud, Yahoo, KPN, Ziggo or any IMAP server), with a "Test connection" button. Each person only sees their own accounts, rules, statistics and settings. Accounts start and stop live, without a restart. Account passwords are stored encrypted with a key in `data/secret.key`; back up the whole `data` folder, because the database is useless without that key. Accounts in `config.yaml` keep working and belong to the admin.
- **ASSP spam reports.** If you run an [ASSP](https://sourceforge.net/projects/assp/) spam filter, switch on "ASSP spam reports" for an account (Accounts page, or `assp:` in the config) and create `@Spam` and `@NotSpam`. Mail you move into `@Spam` is forwarded as an attachment to ASSP's spam address (`assp-spam@assp.local` by default) through the account's SMTP server and deleted once sent. Mail moved into `@NotSpam` is reported to `assp-notspam@assp.local` and then filed by your rules, as if it had just arrived. Failed reports stay in the folder and are retried. ASSP's replies are logged on the Activity page and removed from the inbox. ASSP only accepts reports from local or authenticated senders, so send through ASSP with an address it knows. Neither folder ever creates rules.
- **Gmail.** Use an app password (needs 2-Step Verification; create one at myaccount.google.com/apppasswords) and create the @-folders as labels. Gmail's own Sent and Trash folders are found automatically, in any language. Moving a message into a label folder removes it from the inbox, as in Gmail's "Move to". Work or school (Google Workspace) accounts may have app passwords switched off by their admin.
- **Attachments to Google Drive or OneDrive.** On the Attachments page, switch on saving large attachments and pick a size (5 MB by default). New mail with an attachment at least that big gets it uploaded to Google Drive or OneDrive, into folders you choose from sender address, sender domain, subject, year, month or date (up to three levels under a main folder, for example `Mail attachments/example.com/2026-12/invoice.pdf`). The email keeps everything else, with a short note and a link in place of the attachment; the original goes to the Trash folder. Signed and encrypted email is left alone, and nothing changes if an upload fails. You connect your Drive or OneDrive with the Connect button: the normal Google or Microsoft sign-in page opens and brings you back afterwards. Because those services only return to https addresses, the sign-in passes through a small static page in this repository ([docs/oauth](docs/oauth/index.html), served by GitHub Pages) that hands it straight to your Pi; it stores nothing, and the code it passes is useless without a check value only your Pi holds (PKCE). A sign-in code (google.com/device, microsoft.com/devicelogin) works as a fallback. Admins can use their own Google and Microsoft apps instead of the built-in ones on the same page. Google Drive access is limited to files the sorter created itself.
- **Activity and log.** The Activity page lists every event (filed, learned, archived, deleted, AI guesses and more) with sender, subject, folder and reason, filterable by type and searchable. Its *Sorter log* tab shows the sorter's own log lines (the last 5000 per account) in a scrollable box that updates live; admins also see general lines. The web UI follows Material Design 3 (light and dark, with a navigation drawer that folds away on phones).
- **Dry run.** The default config logs what it would move without moving anything. Training still happens, so you can run it next to Sanebox and compare.

State (rules, folder positions, recently filed messages) is kept in a SQLite file in the data folder.

### Order of decisions for new inbox mail

1. Subject rules for one sender, then other subject rules.
2. Sender and domain rules, also for people you've written to.
3. Automatic replies to `@SaneLater`; mail where you're only on CC to `@SaneCC`.
4. People you've written to stay in the inbox.
5. For everyone else: mail that is clearly a receipt or invoice goes to `@SaneBulk`, and mail that is clearly a newsletter goes to `@SaneNews` (when those folders exist; Settings can switch this off).
6. The AI model (when it's switched on and sure enough).
7. The unknown-sender setting: in strict mode, everything left goes to `@SaneLater`.

## Running on a Raspberry Pi

See [deploy/DEPLOY.md](deploy/DEPLOY.md): a one-command installer pulls a prebuilt image, sets up your account and starts the sorter in dry-run mode.

## Running with Docker (building from source)

```sh
git clone https://github.com/wbvreeuwijk/inbox-sorter.git
cd inbox-sorter
mkdir -p data
cp config.example.yaml data/config.yaml   # edit it
cp .env.example .env                      # put your IMAP app password(s) here
docker compose up -d --build
docker compose logs -f
```

Useful commands inside the container:

```sh
docker compose run --rm inbox-sorter folders              # exact folder names on the server
docker compose run --rm inbox-sorter run --once --dry-run # one pass, then exit
docker compose run --rm inbox-sorter rules list
docker compose run --rm inbox-sorter rules add --account personal --domain shop.com --folder @SaneLater
docker compose run --rm inbox-sorter rules remove --account personal --sender someone@shop.com
```

Open the web UI at `http://<your-pi>:8000` and log in with `admin` and the `WEB_PASSWORD` from `.env`.

When the dry-run logs look right, set `dry_run: false` in `data/config.yaml` and restart with `docker compose restart`. Turn off Sanebox for the account at the same time, so the two don't fight over the same folders. In dry-run mode nothing is unsubscribed either.

Rules in the config file are re-applied on every start, so change those in the config rather than in the web UI.

## Development

```sh
python -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
```

## License

Copyright (C) 2026 the inbox-sorter authors.

This program is free software: you can redistribute it and/or modify it under the terms of the GNU General Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option) any later version. It is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See [LICENSE](LICENSE) for the full text.
