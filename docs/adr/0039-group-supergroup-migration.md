# ADR 0039: Follow a group when Telegram migrates it to a supergroup

- Status: accepted
- Date: 2026-12-04

## Context

Telegram turns a basic group into a supergroup when an admin changes certain settings
(public link, history visibility, topics…). The supergroup gets a **new chat id**, and every
Bot API call on the old id fails with `ChatMigrated` (carrying the new id).

On 2026-12-04 a group subscribed at 16:17 UTC was migrated three minutes later. A button on
the welcome message, left in the old chat, raised `ChatMigrated` and was reported to the debug
chat. The admin subscribed again from the supergroup, so the old subscription was orphaned:
every reminder to it would have failed with `ChatMigrated`. That error is neither "dead"
(ADR 0023) nor reported as harmless, so it would never have been pruned and would have
reached the debug chat once per reminder.

## Decision

- **Primary path**: a `MessageHandler(filters.StatusUpdate.MIGRATE)` (`telegram/migration.py`)
  reads the service message Telegram posts at migration time (`migrate_to_chat_id` in the old
  chat, `migrate_from_chat_id` in the new one; both are handled, the move is idempotent).
- **Fallback at the reminder send site**: a `ChatMigrated` from `send_message` applies the
  same migration and, if the subscription was moved, re-sends that reminder to the new id at
  once (the rebuilt schedule only covers future reminders).
- `Repository.migrate_chat` moves the subscription row and the per-chat state
  (`sent_reminders`, `lineup_confirmations`, `group_*`) to the new id, keeping the new id's
  rows on conflict. Outcomes:
  - `moved`: the row now lives under the new id, `chat_type = 'supergroup'`. Logged in
    `subscription_events` as `migrated_out` (old id) and `migrated_in` (new id).
  - `merged`: the new id already had its own subscription (re-subscribed from the
    supergroup, as in the incident); that one wins and the old row is deleted with a
    `migrated_out` event. No resend, so it cannot race the supergroup's own jobs.
  - `absent`: no subscription on the old id; only the per-chat state is moved.
- The schedule is rebuilt after a migration, since pending jobs carry the old id.
- `ChatMigrated` raised by an update handler is logged and not reported: the migration
  is handled above, and the stale button cannot be fixed.
- No `ALLOWED_CHAT_IDS` gate on the migration handler: it only moves rows that exist.

## Consequences

- Subscriptions, custom offsets, rosters and confirmations survive the migration.
- `subscription_events` gets two new event kinds. A dashboard counting active
  subscriptions from the log must treat `migrated_out` as leaving and `migrated_in` as
  joining (it is the same subscriber under a new id).
- History tables (`subscription_events`, `bot_events`) keep the id the row was written
  under; linking the two ids goes through the `chat_migrated` event in `bot_events`
  (`new_chat_id` field).
