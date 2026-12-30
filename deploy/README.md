# TUSIM Postmaker on Ubuntu 24.04 x86-64

The bot uses systemd and Telegram long polling. It runs under a dedicated non-interactive `tusimbot` user. TG-Spam listens on a temporary loopback port. Run a single polling process for each bot token.

## Files and ownership

| Path | Purpose |
| --- | --- |
| `/opt/tusim/current` | Symlink to the selected release under `/opt/tusim/releases/` |
| `/opt/tusim/venv` | Python 3.12 environment |
| `/opt/tusim/download` | Release archive, checksums and verification records |
| `/etc/tusim/bot.env` | Root-owned environment file with mode 0600 |
| `/var/lib/tusim` | Persistent database, template, posters and classifier files |
| `/var/log/tusim` | Application logs |
| `/etc/systemd/system/tusim.service` | Installed [service unit](tusim.service) |

Keep the release and environment readable and executable by the service with writes limited to its state and logs. A different bot identity needs its own database to avoid inheriting grants, file IDs and message references.

## Installation

1. Create the `tusimbot` system user and group. Install the release and Python environment at the paths above. Install packages from `requirements.txt`.
2. Give `tusimbot` ownership of both state and log directories with mode 0700. In each release point `data` and `logs` to those directories. Test in an isolated checkout with temporary data.
3. Set `TELEGRAM_BOT_TOKEN`, `ALLOWED_TELEGRAM_USER_ID` and `AIKEYS_API_KEY` in the private environment file. Omit `ANTISPAM_CHAT_ID` for the first editorial launch.
4. For moderation, run `sudo -u tusimbot /opt/tusim/venv/bin/python -B -m app.services.antispam_assets` from the release directory. Installation needs GitHub access. The service must be able to inspect its child process under `/proc` and execute files in its temporary directory.
5. Install the service unit. Run `systemctl daemon-reload` and `systemctl enable --now tusim` as root. Inspect the journal and capture the footer through `/setup_template`.
6. Before enabling moderation, read the [group rules](../docs/guide.md#discussion-moderation). Grant ban and deletion rights in a test supergroup, set its numeric ID in `ANTISPAM_CHAT_ID`, restart and verify `Group moderation ready`.

## Operations

```sh
systemctl is-enabled tusim
systemctl is-active tusim
systemctl show tusim -p MainPID -p NRestarts -p MemoryCurrent
```

Use `systemctl stop tusim` to stop the bot. To keep editing available while disabling moderation, remove the group ID and restart. In an emergency, revoke ban and deletion permissions too. Existing restrictions remain in effect.

## Optional Luna review

The [local RuBERT worker](RUBERT.md) runs without an external API. To enable paid review of ambiguous messages, set `ANTISPAM_LUNA_ENABLED=true` and restart the service. This uses `AIKEYS_API_KEY` and `gpt-6-luna` through API Keys For You. Remove the setting to disable it. Reload systemd after editing a drop-in.

The provider receives candidate text without Telegram metadata. The bot masks recognized links, phone numbers, emails and handles. Names and unusual contact formats can remain. Consider that exposure before enabling review.

The `luna_usage` table reserves up to 100 calls per bot per Moscow calendar day, including failures. At most two requests run concurrently. Timeouts, invalid responses and exhausted budgets skip external review. Local checks remain available. Use `/banstats` to inspect calls and results since startup. A model verdict alone cannot confirm a Telegram ban.

Rotate credentials by editing the environment file as root and restarting the service. Keep values out of command arguments, logs and support tickets.

## Upgrade and rollback

1. Back up the data and settings privately. Check database compatibility before rollback and limit retention of backups containing training examples.
2. Prepare a clean release with `app`, `config`, `requirements.txt`, `tests` and `pytest.ini`. Include `demo.py` for the offline tests. Verify the source revision and pinned classifier checksums.
3. Test as the service user with isolated data and no production environment file.
4. Stop the service, switch `current` to the new release and start it. Restart the optional worker separately when its code changes.
5. Confirm startup and polling, moderation readiness if configured, group permissions and synthetic test results. Keep the previous release available until verification finishes.
