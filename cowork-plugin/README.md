# WhatsApp Recall — Cowork skills plugin

Ask questions about your own WhatsApp history from Claude, answered by querying
your **local** archive on demand. Nothing is bulk-uploaded, and the whole
archive never goes into the chat context — each skill runs a small, read-only
query and returns just the slice a question needs.

## Skills

- **who-to-call-back** — "who should I call back?"; people you haven't replied to.
- **ask-messages** — search, read a chat, "what did X say about Y?", activity
  over time, resolve a name to a person.
- **setup** — check the archive is connected and how fresh it is.

All three run one bundled, read-only script (`scripts/whatsapp_query.py`,
Python standard library only — nothing to install) against `whatsapp.db`.

## Prerequisites

1. The **WhatsApp Recall** app installed and synced at least once (it writes
   `whatsapp.db` into its data folder).
2. **Claude Desktop** (macOS/Windows), signed in on a plan that includes Cowork
   (Pro, Max, Team, or Enterprise).
3. **"Code execution and file creation" enabled.** The skills run a small Python
   query against `whatsapp.db`, which executes in Cowork's sandbox. On Team /
   Enterprise this capability is toggled by an org admin; it must be on.
4. In Claude Desktop's **Cowork** tab, **attach the WhatsApp Recall data folder**
   as a workspace folder so the skills can read `whatsapp.db` (the app has an
   folder on its Home page, with **Copy path** and **Open folder** buttons). Keep the archive on a **local drive**
   (the app's default, under your user profile) — Cowork's sandbox can read
   attached local folders but cannot reach mapped network drives or UNC paths.

## Install for one person

- In Claude Desktop: **Customize → Plugins → upload** the plugin package
  (`WhatsAppRecall-Plugin.zip`), then open the **Cowork** tab, attach your data
  folder, and ask a trigger question ("who should I call back?").
  (Plugins work in Cowork and Code, not the Chat tab.)
- For local testing: run Claude Code with `--plugin-dir <path to this folder>`
  and ask a trigger question.

## Install for a team (Team / Enterprise admin)

- In **Organization settings**, first enable **Skills** and **Code execution and
  file creation**, then under **Plugins** add this plugin (upload the ZIP or sync
  a private marketplace) and set its installation preference — *Installed by
  default* or *Required* (Required can't be removed). Skills bundled in the
  plugin are then available to everyone; each member still attaches their own
  local data folder.

## Privacy

- **Read-only.** The query script opens the database in read-only mode and
  returns only the small result a question needs.
- **Times are local.** Answers use the owner's time zone, recorded by the app
  at each sync, so an evening message isn't reported as the next day.
- **The full archive stays on the machine.** Query *answers* are processed by
  Claude in Anthropic's cloud (there is no on-device model); on a Claude Team
  plan, that data is not used for training. No connection to WhatsApp's
  servers, ever.
