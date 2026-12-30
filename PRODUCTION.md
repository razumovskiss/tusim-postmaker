# TUSIM Postmaker on Windows x64

Start with the [bot setup](README.md#run-your-own-bot). This guide covers an existing installation and optional group moderation.

## Upgrade a running installation

1. Choose a quiet period. Stop the previous process with Ctrl+C. Run one polling process per Telegram token. Saved drafts persist, but editors may need to repeat unfinished conversations and reviewers must reopen their cards.
2. Keep a private backup of the current code, `.env` and the entire `data` directory, including SQLite, templates and images. Restrict access to logs and backups.
3. Copy `app`, `config`, `requirements.txt` and `start.bat` from one tested revision. Preserve local venue or dictionary changes separately. Keep the installation's `.env`, `data`, `examples` and `.venv` in place.
4. Open PowerShell in the installation directory. Create the environment with `py -3.12 -m venv .venv` if needed.

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip check
```

For moderation only, run `.\.venv\Scripts\python.exe -m app.services.antispam_assets`. The installer verifies the pinned classifier and dictionaries. Investigate checksum failures before continuing.

## Configuration and permissions

Check `TELEGRAM_BOT_TOKEN`, the owner's `ALLOWED_TELEGRAM_USER_ID` and the selected model provider. Revoke exposed keys, remove stale overrides and enter replacement values directly in the private environment file. Enable two-step verification on owner and moderator accounts.

For editing alone, omit `ANTISPAM_CHAT_ID`. For group moderation, grant `can_delete_messages` and `can_restrict_members` in the discussion supergroup. The bot needs no channel posting or administrator appointment permissions. Set the negative numeric ID of that group. Sanctions can start immediately, including on pending updates.

Read the [moderation rules](docs/guide.md#discussion-moderation) first. The Han deletion rule operates independently of classifier readiness. A supergroup ban can remove message history, and unbanning cannot recover it.

## Verify the installation

1. Optionally run the [live diagnostic](docs/guide.md#live-model-diagnostic). It consumes provider quota.
2. Run `.\start.bat`. Check the current startup in `logs/app.log` for `TUSIM bot startup` and, when enabled, `Group moderation ready`. Check actual group rights separately.
3. From the owner's private chat, try `/start`, `/template`, `/editors` and, when applicable, `/mods`. Set up the template if needed. Create and cancel a synthetic draft.
4. Test sanctions only in an isolated group with a disposable non-admin account. Compare a normal message and a synthetic spam example against Telegram's administrator log. Check `/banstats`, review and unban. Remove any remaining test restrictions manually.
5. Stop the test instance before switching configuration. Review grants whenever the group changes. Keep the host awake during polling.

## Recovery and retention

If sanctions misfire, revoke both group permissions immediately, stop the bot, remove the group ID and restart for editing only. Check earlier decisions manually. Disabling moderation leaves existing bans in place.

Training text expires from the active database after 15 days. Backups and private Telegram messages have separate retention. Protect them and remove obsolete backups. See [owner feedback](docs/guide.md#owner-feedback).

A membership check reports current status and cannot always distinguish simultaneous administrator actions. If the journal reports pending invalidations or a prolonged storage outage, reconcile decisions against the administrator log before unbanning. More than 512 pending changes can invalidate older review cards without changing bans.

For rollback, stop the bot and save a separate copy of the latest state. Check database compatibility and restore a consistent backup. Never replace a live database.
