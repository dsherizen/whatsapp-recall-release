# 0016 — The CSV copy holds the chats you choose; the Claude part is set aside

**Status:** Accepted
**Date:** 2026-11-10
**Refines:** 0012, 0015 (what a CSV copy holds).
**Sets aside, for now:** 0004's user-facing part (the Claude plugin, "Ask
Claude about your messages", installing Claude). 0004 is not superseded: the
code and the plugin stay in the repo.

## Context

the owner (2026-11-10): "all I want to do is make sure this thing is regularly
backing up the CSV … I want to be able to choose what it's backing up."
Then: "I also want to do a thing where you plug it in and then it'll ask you
which chats you want to back up", and: "Let's just focus on the CSV. Forget
about Claude. Let's actually remove the Claude part for now."

Until now a CSV copy held every chat in the archive. The only way to keep a
chat out of it was to leave it out of the archive (ADR 0010), which deletes
it there.

Asked whether the choice should apply to the CSV only or to the archive
too, the owner took the proposal as made: the CSV only, a picker the first time,
and afterwards a question about new chats only (not the whole list on every
plug-in: with over a thousand chats that becomes a dialog to click past).

## Decision

1. **A choice of chats for CSV copies only.** The archive keeps every chat
   (ADR 0010's switches are unchanged and still remove a chat from the
   archive and from every CSV). The choice applies to every CSV the app
   writes: the copy kept up to date (ADR 0015) and one saved by hand.
2. **Until the user chooses, every chat goes in**, as before.
3. **Kept in `exports/<user>/csv-chats.json`** (`{"include_new": bool,
   "chats": {jid: true|false}}`), next to `auto-csv.json`, so the daily task
   and the CLI apply it too. No file means every chat; a damaged file means
   every chat.
4. **A chat that turns up later stays out until the user answers**, unless
   they ticked "Put new chats in the CSV copy without asking me". Out is the
   safe side for a file that may sit in Google Drive.
5. **The app asks, once each time:**
   - the first time a copy is kept up to date (switching it on, or the first
     sync after this version): the picker with every chat ticked;
   - after a sync that found chats nobody has answered about: the picker
     with just those, ticked.
   Cancelled, it doesn't come back by itself; Home keeps a line ("2 new
   chats aren't in your CSV copy yet · Choose") and the daily status says so.
   "Choose chats…" on Home and in Settings opens the full picker any time.
6. **Saving a choice rewrites the kept copy at once.**
7. **The Claude part is hidden behind one switch**, `core.CLAUDE_ENABLED =
   False`: Home's "Ask Claude" card, Settings' plugin section and the wording
   that mentions Claude. The installer no longer offers to install Claude
   and the build no longer makes the plugin zip (`build.ps1 -WithClaude`
   brings both back). Nothing is deleted: `cowork-plugin/`, the plugin's
   tests and the code behind the switch stay.
8. **Home now leads with the CSV copy**: where it is, when it was last
   written, how many chats are in it.

## Consequences

- A chat left out of the CSV is still in the archive on the PC and in the
  Messages page.
- The CSV can lag a new chat by one question. That is the price of asking.
- `ExportReport` counts in Python while writing (it needs the per-chat
  filter anyway), instead of two extra SQL counts.

## Alternatives rejected

- **Ask about every chat on every plug-in.** What the owner first described.
  Rejected with him: too many chats, and the answer rarely changes.
- **Choose by tag only.** Tags help (the picker's search matches `#tag`),
  but a tag-only rule can't say "this one chat".
- **Use the archive's own switches.** That deletes the chat from the
  archive; the owner wants the archive whole.
- **Delete the Claude code.** "For now" means it may come back.
