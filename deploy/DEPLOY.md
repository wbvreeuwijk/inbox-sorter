# Running inbox-sorter on a Raspberry Pi

Every push to `main` runs the tests and then builds a Docker image for the Pi (64-bit and 32-bit Raspberry Pi OS) and for x86. The image is published privately at `ghcr.io/wbvreeuwijk/inbox-sorter`. The Pi pulls that image, so it never has to build anything itself.

## What you need

- A Raspberry Pi 3, 4 or 5 running Raspberry Pi OS (64-bit recommended), with SSH access.
- Your IMAP server name and an **app password** for your mail account. Most providers (iCloud, Fastmail, Gmail, Outlook) require an app password for IMAP when two-factor sign-in is on.
- A GitHub token so the Pi can pull the private image. Create a classic token at <https://github.com/settings/tokens/new> with the **`read:packages`** scope (add **`repo`** if you want to download the installer with it, as below). You only need it during install.

## Install

On the Pi:

```sh
# Download the installer (the repo is private, so the token is needed here too)
curl -fsSL -H "Authorization: token <YOUR_TOKEN>" \
  https://raw.githubusercontent.com/wbvreeuwijk/inbox-sorter/main/deploy/install.sh -o install.sh

bash install.sh
```

Or copy `deploy/install.sh` to the Pi any other way (for example `scp`) and run `bash install.sh`.

The installer:

1. Installs Docker with Docker's official script if it isn't there yet (it asks first).
2. Logs in to the GitHub container registry with your token.
3. Asks for your IMAP server, username and password and a web UI password, and writes them to `/opt/inbox-sorter`. Passwords go in `/opt/inbox-sorter/.env`, which only you can read.
4. Pulls the image, checks that it can log in to your mail and lists your folders (the `@` folders are marked "used"), then starts the service in **dry-run mode**.

It is safe to run again: your config, passwords and learned rules are kept.

## Dry run, then go live

In dry-run mode the sorter learns from your existing `@` folders and logs what it *would* move, but doesn't move mail or unsubscribe. Leave it running next to Sanebox for a day or two and compare:

```sh
cd /opt/inbox-sorter
docker compose logs -f            # "Would move …" lines
```

Or open the web UI at `http://<pi-address>:8000` (user `admin`) and check the Rules page.

When it looks right:

1. Turn off Sanebox for this mail account, so the two don't fight over the same folders.
2. Switch the sorter to live mode:

   ```sh
   cd /opt/inbox-sorter
   sudo sed -i 's/^dry_run: true/dry_run: false/' data/config.yaml
   docker compose restart
   ```

## Day to day

| Task | Command (in `/opt/inbox-sorter`) |
|---|---|
| See logs | `docker compose logs -f` |
| Update to the newest version | `docker compose pull && docker compose up -d` |
| Change settings | `sudo nano data/config.yaml`, then `docker compose restart` |
| List folders on the server | `docker compose run --rm inbox-sorter folders` |
| Stop / start | `docker compose stop` / `docker compose up -d` |

The service starts by itself when the Pi boots. Learned rules live in `data/inbox-sorter.sqlite3`; back up the `data` folder if you want to keep them.

### More accounts and more people

Add mail accounts on the web UI's **Accounts** page; pick your provider and fill in the address and (app) password, then **Test connection** and **Save**. As admin, add a login for each person on the **Users** page; they add their own accounts after logging in, and nobody sees anyone else's mail settings or statistics.

For Gmail: turn on 2-Step Verification, create an app password at <https://myaccount.google.com/apppasswords>, and create the @-folders as labels (for example `@SaneLater`, `@SaneNews`, `@SaneBlackHole`).

Back up the whole `data` folder: account passwords in the database are encrypted with `data/secret.key`, and are lost without it.

### Optional Sanebox folders

Create any of these in your mail app, with exactly this name, to switch the feature on. The sorter picks them up within a few minutes, and the web UI's Settings page shows which ones it found.

| Folder | What it does |
|---|---|
| `@SaneCC` | Mail where you're only on CC |
| `@SaneNoReplies` | Copies of sent mail that got no reply yet |
| `@SaneTomorrow` | Snooze until tomorrow morning |
| `@SaneNextWeek` | Snooze until next Monday morning |
| `@SaneSnooze3h`, `@SaneSnooze2d`, `@SaneSnooze1w` | Snooze for 3 hours, 2 days, 1 week (any number works) |

To get a working link to the web UI in the Daily Digest, add `public_url: http://<pi-address>:8000` under `web:` in `data/config.yaml`.

### Local AI model

The built-in model is on in *suggest only* mode by default: it learns from your folders and logs what it would do on the Activity page ("AI guess"). When those guesses look right, set **Local AI model** to **On** on the Settings page.

### Optional: a local LLM with Ollama

This adds a second opinion from a small language model for mail the built-in model isn't sure about. It needs 64-bit Raspberry Pi OS, and realistically a Pi 5 with 8 GB of memory; expect several seconds per message.

```bash
cd /opt/inbox-sorter
docker compose --profile llm up -d                    # starts the ollama container
docker compose exec ollama ollama pull gemma3:1b      # download the model (about 1 GB)
```

Then add this to `data/config.yaml` (at the top level, not under the account), restart with `docker compose restart inbox-sorter`, and switch on **Ask the local LLM** on the Settings page:

```yaml
ai:
  ollama_url: http://ollama:11434
  ollama_model: gemma3:1b
```

If your compose file predates this feature, re-run the installer or copy the `ollama` service from `deploy/docker-compose.yml` in the repo.

## Troubleshooting

- **"Could not log in to the mail server"**: check the server name, port (993 for SSL) and app password in `data/config.yaml` and `.env`, then run the installer again.
- **"denied" when pulling the image**: the token is missing the `read:packages` scope, or has expired. Run `docker login ghcr.io -u wbvreeuwijk` with a new token.
- **Web UI password doesn't work**: the log shows which password the web UI uses and how long it is (`docker compose logs | grep "Web UI login"`), and each failed login says whether the username or the password was wrong. To set a new password without editing files, run `docker compose exec -it inbox-sorter inbox-sorter set-password`. It takes effect right away and overrides `.env`. `set-password --clear` goes back to the `.env` password.
- **Web UI not reachable**: check that the container is running (`docker compose ps`) and that port 8000 is free on the Pi.
