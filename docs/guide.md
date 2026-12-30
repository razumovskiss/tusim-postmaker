# TUSIM Postmaker operator guide

[Setup](../README.md#run-your-own-bot) · [Windows](../PRODUCTION.md) · [Ubuntu](../deploy/README.md)

The bot speaks Russian. This guide translates the button labels and explains the actions behind them.

## Roles and cities

The owner configured by `ALLOWED_TELEGRAM_USER_ID` manages access in private chat. A Telegram group administrator needs a separate grant to use private tools. Type administrative commands directly and verify the numeric user ID first.

| Role | Access |
| --- | --- |
| Owner | Drafts, shared template, editor and moderator grants, training and ban review |
| Editor | Their own drafts and the venue directory for their assigned city |
| Moderator | Help, ban review and statistics when a discussion group is configured |

An account can hold both roles. Use `/editor_add ID City` to grant or update a city for new requests, `/editor_remove ID` to revoke access and `/editors` to list assignments. The owner uses Rostov-on-Don. Venue lookup and saving are city-specific. The template is shared.

Use `/mod_add ID`, `/mod_remove ID` and `/mods` to manage review access separately.
Open `/start` or `/help` to refresh command suggestions. Try `/help spam` to see an example without submitting training data.

## Create and edit a draft

1. The owner sends `/setup_template` and forwards a regular channel post. Use a separate ticket line with the Russian link word `здесь` (“here”) and no promo line after it. Check the saved template with `/template`.
2. Send one poster with a supported event URL, or send the URL immediately after the photo. The bot asks which poster to use if several are waiting. A photo without a caption can also replace a requested image.
3. Check artist, date, time, venue and address. The bot proposes 19:00 when no time was supplied and asks for clarification on a conflict. For a new venue, confirm an address and explicitly choose whether to save it. Use `/venues` to inspect the directory.
4. Use **Previous step** to revisit a question. Enter corrections as ordinary messages. If more than one open question fits, choose the intended poster. A pending selection expires after 15 minutes or a restart.
5. Confirm the facts. Use **New text** to regenerate only the description or **Edit** to revise the full caption. Keep the ticket link distinguishable from the fixed footer links.
6. Select **Verified** on the preview to keep. The bot removes its controls and cleans up the recorded workflow messages. The selected post stays in private chat for the editor to use.

### Rescheduling and promotions

Use **Reschedule** to enter the previous date when the active date is already correct. To change the current date, use the Russian input form `на 8 июня`. For an explicit pair, use `с 5 мая на 8 июня 20:00`. Confirm the new time if the old one belonged to a different session. The old date appears struck through. Removing the reschedule leaves the current date in place.

Choose **Promo code** to select TUSIM or enter a case-sensitive custom code. Both settings belong to one poster and survive regeneration. Remove the code if the discount no longer applies.

### Source and recovery commands

QTickets may retry a temporary connection or read error once within a shared 12-second window. A split link needs explicit approval before use. If the artist is missing, retry the lookup, supply another URL or enter the artist manually.

| Command | When to use it |
| --- | --- |
| `/retry_request` | Restore a request card after a delivery failure |
| `/retry_preview` | Resume a saved generation or delivery attempt |
| `/retry_verification` | Finish verification when Telegram did not confirm the action |
| `/retry_delete` | Continue interrupted draft cleanup |

Cancelling a new request stops work on that poster. Cancelling an edit, image replacement or regeneration keeps the existing draft. Cancelling an input chooser discards only the pending message. Use **Cancel · delete draft** to discard a saved draft. Unsaved dialogues and queued operations live in memory.

## Discussion moderation

Moderation is disabled unless `ANTISPAM_CHAT_ID` identifies a supergroup. Test with a separate bot and group first. [Telegram bans](https://core.telegram.org/bots/api#banchatmember) in supergroups can remove a member's earlier messages. Unbanning cannot restore them.

- **Deletion without a ban.** Four or more Han ideographs in a message or caption trigger a deletion request, including edits. This channel-specific rule can affect legitimate text. It runs even during classifier downtime, skips automatic channel posts and the bot itself, and does not train the filter.
- **Bans.** The bot checks current member status, local classification, contextual rules and repeated advertisements. It exempts the owner and administrators from automatic bans. A classifier outage pauses bans. Private editing remains available.
- **Optional scoring.** Linux can run a separate [RuBERT worker](../deploy/RUBERT.md). [External review](../deploy/README.md#optional-luna-review) sends selected text to the provider and has a separate quota.

On Windows x64, install the pinned classifier with `python -m app.services.antispam_assets`. The installer verifies the release and dictionary checksums. Grant ban and message deletion rights in the selected discussion group. Set its negative numeric ID and restart the bot. For Linux x86-64 use the [systemd guide](../deploy/README.md).

The local process listens on loopback with a temporary password. The bot checks it every five seconds and retries failed starts after 30 seconds. Missed messages are not replayed. [Seed samples](../config/antispam) load on startup. See the [pinned TG-Spam source](https://github.com/umputun/tg-spam/tree/e398bf29efdaa21d76cbbd39a2f880a61137595d).

### Owner feedback

Only the owner can train the local filter in private chat. Copy 25–4096 characters of text and send it with or after `/spam` or `/ham`. Confirm the label within five minutes. Use `/forget` to remove it early. The bot cannot recover text from a manual ban.

SQLite keeps confirmed text for 15 days. Duplicate submissions ignore case and repeated spaces and do not renew the deadline. Changing the label starts a new period. Active examples reload on startup, changes and expiration. Bans pause during reload. A ham label protects exact normalized repeats while active. Training never reverses earlier sanctions.

### Review decisions

Open `/bans` to review this bot's recorded bans. Verify the numeric ID, display name and Moscow timestamp. The journal excludes message bodies. **Keep ban** closes the case for all reviewers. **Unban** requires confirmation and a fresh permission and membership check. [Unbanning](https://core.telegram.org/bots/api#unbanchatmember) lets the user rejoin.

Use `/banstats` to see confirmations, unresolved operations and explicit deletion receipts. Manual and historical bans are outside the queue. Reopen `/bans` after a restart. If a response was lost, check the Telegram administrator log before acting again.

## Live model diagnostic

Run `python -m app.diagnostics --live` only when you intend to use provider quota. It checks a synthetic poster, structured output and caption formatting without sending a Telegram message or saving a test draft. Success ends with `LIVE_SMOKE_OK`.
