# Guidance sent to the models (`/guidance`)

Type `/guidance` in a conversation to open the panel. It lists the texts that guide the models tare calls, shows
where each one goes and who wrote it, and lets you change the ones that can be changed. Any changed text shows
before × after, and one button takes it back to its default.

Your choices are kept in `<storage>/serve/guidance.json`, written by `relay/guidance.py`. If you have saved nothing,
there is no file, and tare sends what the CLIs write, except the blocks tare leaves out by default (below).

## What tare leaves out by default

| CLI | Block | Why |
| --- | --- | --- |
| Codex | `skills_instructions`, the skills list | It lists every skill installed on the machine, about 16,000 characters on the owner's. tare turns Codex's tools off, so the model cannot open those skills. tare will have its own skills and its own way of calling them (decided 2026-11-12). |

tare leaves a block out only on a CLI version where it has checked that the CLI really does. The check happens when
the TUI opens: one more reading without tokens, with the block asked out. An installed copy of tare that updates by
itself may meet a Codex that ignores the request. There the block is still sent, and the panel says so; leaving it
out unchecked would make every Codex call fail. Before the first reading, nothing is left out.

In the panel the block is marked `T`. The view below it shows what is left out, and **Vendor's default** sends it
again as the CLI writes it. Then it is marked `M`, and **tare's default** leaves it out again. **Reset everything**
also goes back to tare's defaults. A choice of your own for that block always wins over tare's.

## Common texts and variables

The CLIs say the same things in different words: the environment, the date, the model. A common text is written
once and tare adds it to its own system text for every route, CLI or API alike.

### Variables

A variable is a name and a text. You use one inside any text you can edit by writing its name in angle brackets,
as in `<language>`. tare replaces it only where the exact name is written; any other text in angle brackets stays
as it is, and a variable's own text is not searched for further names.

These variables are built in. tare fills them, and they cannot be edited:

| Variable | What it stands for | When it is filled |
| --- | --- | --- |
| `<date>` | today's date | on each turn |
| `<local time>` | the date and time here, with the time zone | on each turn |
| `<OS version>` | this machine's operating system | on each turn |
| `<working directory>` | the session's project folder | on each turn |
| `<model id>` | the session model's id | on each turn |
| `<model name>` | the model's name in tare | on each turn |

Your own variables are created, edited and deleted in the panel's Variables group. Write a name and press Add. A
name cannot be one of the built-in ones.

### Common texts

The built-in common text is **Context**: "Today's date is `<date>`. You are `<model name>` (model id
`<model id>`)."

- It is off by default. Turn it on with **Turn on**.
- Edit its text as you like, adding other variables. **tare's default** brings tare's text back.
- Your own common texts are created in the Common group and turned on or off the same way. They only add text.

A common text that is on is added at the end of the system text of each new session. Sessions are conversations
and the work they delegate. Each session keeps the texts it started with and records each text's SHA-256 beside its
role guidance; a change reaches new sessions only. The built-in variables are filled again on each turn, so a
conversation resumed the next day has the right date.

### What Context replaces

While Context is on, the calls of a session that carries it leave out the vendor blocks that say the same:

| CLI | Left out | Condition |
| --- | --- | --- |
| Claude Code | `attachment:environment`, `attachment:date` | when its latest reading has the block |
| Codex | `environment_context` | where the startup reading checked that this Codex version leaves it out |
| AGY | nothing | `request:ADDITIONAL_METADATA` and `request:USER_SETTINGS_CHANGE` cannot be left out; the panel says so |

Claude Code's model block stays: it also gives the model's knowledge cutoff, which tare has no value for. Its
environment block carries a caution about downloaded files; Context's default text says the same in tare's words,
so that caution is not lost and reaches every CLI. If you rewrite Context, keep or drop that sentence knowingly.

Such a block is marked `T` in the panel, with the common text that stands for it. **Vendor's default** sends it
again. A choice of your own for the block wins.

**Both or neither.** Calls outside a session keep the CLI's own blocks, because they do not get the Context text
either. These are heads-up notes, image descriptions, research and conversation summaries made outside a session.
A call never loses those blocks without Context in their place. Your own removals still apply to every call.

### Where variables are filled

| Path | What is filled |
| --- | --- |
| tare's sessions (`run_session`) | variables in the role guidance, and the common texts that are on |
| a Work attempt (`native_work`) | variables in the implementer's guidance |
| tare serve (`native_serve`) | variables in its working rules |
| the researcher (`research_api`, `research_cli`) | variables in its guidance |
| your replacement of a Claude Code block | your variables, before it goes to the Kernel; the CLI's own values (`<date>`, ...) are filled by tare's mod |

The common texts reach sessions only.

### Conditions and off-session auxiliary prompts

- **Conditional common texts.** Any common text can optionally carry a validated `condition` (`guidance.set_condition()`): `roles` (restrict to named roles such as `["implementer"]` or `["heads_up"]`), `every_n_turns` (positive integer cadence over session invocations), `after_tool` (only after a recorded tool effect in the session journal), and `off_session` (opt in to auxiliary off-session calls like heads-up notes). Unconditional and role-only common texts remain in the immutable session system prefix; turn-scheduled texts (`every_n_turns`, `after_tool`) append to the matching turn's message so prompt prefix caching and journal replay stay intact. Unknown condition keys or invalid types fail closed.
- **OS auxiliary prompts (`tare · auxiliary prompts`).** Prompts outside sessions — the heads-up writer (`heads_up#system`), vision image description (`vision#image`), CLI web search (`search#web`), and research map/reduce (`research#map`, `research#reduce`) — are inspectable and editable in `/guidance`, with `<variable>` substitution and one-button reset to tare's default.
- **Session framing & CLI codec parity (`tare · protocol texts (read-only)`).** Lists the fixed boundary sentences `run_session` appends around role guidance plus a zero-token verification of Kernel's CLI tool codec framing (`guidance.role_codec_parity()`, confirming structured CLI calls hoist tare's role guidance into `body['system']` at instruction priority while documenting legacy quoted-only framing).
- **Remote prompt/flag cache drift detection.** `guidance.check_remote_caches()` (also called during `refresh_readings()`) hashes prompt-bearing keys from `~/.claude.json` (feature flags and model caches, never credentials or emails) and `~/.codex/models_cache.json` (`etag`, `client_version`, and per-model prompt fields). When a previously observed digest shifts, `/guidance` and `guidance.news()` alert until acknowledged (`guidance.acknowledge_remote_cache()`).

### Not covered

- choosing which vendor blocks a common text replaces;
- a position for a common text other than the end of the system text.

## The panel

The list on the left is in groups, in this order:

1. Common · sent to every CLI
2. Variables
3. tare · role guidance
4. tare · auxiliary prompts
5. tare · protocol texts (read-only)
6. Claude Code
7. Codex
8. AGY

A heading cannot be selected. Under each CLI's heading are the version its texts were read from, how and when they
were read, and its blocks in the order the CLI sends them.

A text you changed is marked as the Files pane (F8) marks a changed file: its name in colour and one bold letter
after it.

| Mark | Meaning |
| --- | --- |
| `M` | your choice: your text, or a block tare leaves out that you send again |
| `T` | left out by tare's default |
| `D` | removed |
| `C` | the default changed under your edit |
| `U` | a block the CLI started sending that you have not reviewed |
| grey | not in the latest reading |

The panel's first line repeats this key.

When you open the panel right after starting the TUI, tare may still be reading the CLIs. Each CLI's group then
shows its heading and the line "Being read now", and fills in by itself when the reading is done. tare's own
groups can be used at once, and nothing you have typed or selected is lost when the list fills in.

## The three layers

| Layer | Written by | In the panel | Default | When a change applies |
| --- | --- | --- | --- | --- |
| Role guidance: the prompt capsules of `relay/prompt_capsules.json` (each role's text, and the texts added to the role text or the first message) | tare | edit, Save | tare's default | new sessions; a session already running keeps the text it started with |
| Blocks a vendor CLI adds on its own, read from the installed CLI | the vendor | Remove, and Save a replacement where the CLI allows it | the vendor's default | new sessions (frozen at session start in `frozen_vendor_guidance`; off-session calls read the live choice) |
| tare's transport protocol texts for each CLI | tare | read-only | n/a | n/a |

An edited role text changes the version and the SHA-256 that the session records for its role guidance: the
version gets `-edited`, for example `2-edited`. Saving an empty text, or the default text unchanged, means the
default. **Reset everything** deletes the file.

## Reading what each CLI adds

Each time the TUI opens, tare reads in the background what each CLI adds on its own right now. The reading never
holds up the TUI. The result is kept in `<storage>/serve/vendor-guidance.json`. The panel's first line says which
CLI version each text was read from, how, and when.

There are two kinds of reading:

- **Without tokens, at every start.** For Claude Code, Codex and AGY.
- **With one small real call, once per CLI version.** For Claude Code only, when the installed version differs
  from that of the last real reading. The call goes to Claude Code's cheapest ready route (Claude Haiku) at low
  effort, costs a few hundred tokens, and records which model ran it so the panel shows it beside the version. If it
  fails, for example because a quota is spent, the panel keeps the last reading and says the real call could not be
  made. tare tries again at the next start, never more than once per start.

What each reading does for each CLI:

- **Claude Code, without tokens.** tare starts the CLI with its usual settings, but points it at a recorder on
  this machine instead of Anthropic's servers.
  - The CLI's login token goes only to that recorder, so it never leaves the computer, and nothing reaches the
    provider.
  - The recorder keeps the request's body, not its headers, and refuses the request, so the CLI stops at once. It
    takes about two seconds.
- **Claude Code, real call.** The real call makes one small request, and tare's add-on records every block as it
  is sent.
  - Some blocks Claude Code adds only to a real call. On 2.1.322+ that was the reminder of how many tokens are
    left (`total_tokens_reminder`).
  - The panel marks those blocks "Seen only in a real call" (naming the model used). Removing `total_tokens_reminder`
    uses Claude Code's official `CLAUDE_CODE_TOTAL_TOKENS_REMINDER=off` env switch without turning on hooks; replacing
    it or changing other blocks uses the add-on.
- **Codex, without tokens.** tare asks Codex to show what it would send (`codex debug prompt-input`); nothing is
  sent.
  - It does this as tare's real call would: with the skills installed on this machine, but without your login or
    your Codex settings file.
  - On Codex 0.166.0 every block matched what a real call sent. It takes about a second.
- **AGY, without tokens.** tare starts AGY with its usual settings in Gemini API-key mode (isolated temporary home
  and synthetic key), pointed at a recorder on this machine (`GOOGLE_GEMINI_BASE_URL` on `127.0.0.1`) that refuses
  every request.
  - Nothing leaves the computer, no tokens are spent, and no conversation is written to your AGY history.
  - It finds the frames around tare's text, a block with your local time, a block about the model selection, and
    the tools AGY adds — matching a real call block for block (and confirming saved AGY permission rules are not sent
    to the model).
  - None of them can be changed.
- **AGY, until the first reading succeeds.** The panel shows what AGY 1.5.7 sent on 2026-11-12, marked as such.

Values that belong to your machine or to the day, such as your email, folders, dates, times, token counts and model
names, are shown as placeholders like `<account email>`. That way two readings of the same CLI version match.

When you edit a Claude Code block, keep the placeholders where you want the real values: your text is sent
with the values Claude Code wrote in that same block, so "Today is `<date>`." reaches the model with the real
date. A placeholder whose value is not in that block is sent as written.

When a block's text changes between readings, the panel keeps the earlier text and shows the difference. Only the
previous text is kept; there is no archive of older ones. If a CLI cannot be read, the panel keeps the last reading
and says so.

Some blocks come and go between calls. Claude Code's reminder of the tokens left, for example, was in five real
readings and missing from a sixth. So a block missing from the newest reading stays in the list, in grey, with when
and on which CLI version it was last seen. You can still remove or replace it as before. Only one entry per
distinct block is kept, so the list stays short.

## What each CLI allows

- **Claude Code.** Context blocks (`context:…`, such as the account email) can be removed. Attachments
  (`attachment:…`, such as the environment, model and date blocks, or the frame around the context) can be
  removed or replaced. System blocks, the text around the blocks and tool descriptions can only be read. A block
  type a newer Claude Code adds appears by itself, with the controls of its kind.
- **Claude Code's hooks.** Removing `attachment:total_tokens_reminder` uses Claude Code's official
  `CLAUDE_CODE_TOTAL_TOKENS_REMINDER=off` env switch and does not turn hooks on when it is the only Claude choice.
  Other Claude choices travel through a small add-on that only works while Claude Code's hooks are on. For some calls
  tare normally keeps them off: summaries, and calls that offer the model no tools, such as the heads-up notes.
  **While a mod-backed Claude choice is saved, tare turns the hooks on for those calls too.** That also runs the hooks
  of the plugins built into Claude Code (on 2.1.322: agents-md, telemetry, privacy, plugin-authoring), which already
  run on every Claude call that offers tools.
- **Claude Code versions.** A Claude Code older than 2.1.322 refuses a choice.
- **Codex.** The skills list, the sandbox and escalation rules, the collaboration mode and the environment block
  can be removed. None can be replaced. tare leaves the skills list out by default (above). Before the first call with a removal on a new Codex version, tare checks
  with Codex's own `debug prompt-input` that the block really goes away. If it does not, the call is refused.
- **AGY.** Its blocks can only be read.

A choice that a CLI cannot honour is refused before anything is sent (`CLI_GUIDANCE_UNSUPPORTED`). It is never
silently ignored. How the Kernel reads each CLI and applies each control is in the Kernel's
`docs/VENDOR_GUIDANCE.md`.

## When a default changes under your choice

A saved choice records the default it was made against, with its SHA-256. Defaults can change under it: a CLI
update can rewrite a vendor block, and a tare update can rewrite a role text. In that case the item shows as
**changed underneath**, the panel shows the difference between the default you approved and the new one, and you
decide:

- **Keep mine.** Your version stays, now approved against the new default.
- **Use the new default.** Your choice goes.
- **Edit and Save.** Your new text is approved against the new default.

Until you decide, tare keeps sending your version, so no vendor text you did not approve goes out in its place.

A block a CLI starts sending that you have never seen shows as **new**. It goes out as the CLI writes it until you
choose otherwise. When a reading finds a changed or a new text, the TUI says so once in its status line and points
to `/guidance`.

- **Strict guidance profile (`strict_guidance` / `TARE_STRICT_GUIDANCE=1`):** When enabled, Claude Code mod-backed
  choices run a zero-token loopback preflight (`CLI_GUIDANCE_UNPROVED` before dispatch if blocks survive) and require
  per-call `guidance-proof/*.json` hook attestation (`CLI_GUIDANCE_UNVERIFIED` if hooks fail open); Codex enforces
  HTTP-only transport (`CLI_TRANSPORT_UNVERIFIED` if any `responses_*websocket*` flag stays enabled); and saved
  sessions record `guidance_lineage` across `resume` and compaction, failing closed with
  `strict_guidance_lineage_drifted` if `/guidance` changed since session start unless explicitly resumed with
  `approve_guidance_drift=True`.
- **Real reading spend accounting:** Every real Claude Code reading records its normalized token usage into
  `provider-spend.jsonl` (`provider_spend.record_receipt()`, logged as an API-equivalent row on subscriptions) and
  surfaces a `Guidance reading` row inside `/usage`.

## Limits

- In default mode (`strict_guidance=False`), Claude Code mods record `mod_hook_proof` passively without blocking
  replies if a hook fails open; enable `TARE_STRICT_GUIDANCE=1` (or `strict_guidance: true` in session config) for
  fail-closed preflight and per-call verification.
- While a Claude choice is saved, Claude Code's built-in plugins run their hooks on every Claude call (see above).
- The Claude reading without tokens misses blocks that only a real call carries; the real call, once per version,
  finds them. Neither shows the system lines Claude Code puts before tare's text to the add-on, so those come from
  the reading without tokens.
- AGY is read from its own record of a real call, by the tags in its text. An AGY version that changes those tags
  cannot be read until tare learns them; what AGY sends but does not keep in that record cannot be seen.
- A real reading is made on a subscription route; its API-equivalent usage is recorded in `provider-spend.jsonl`
  (without adding paid API dollars) and shown in `/usage`. The raw tokens stay kept with the reading too.
- If `guidance.json` holds a choice this version of tare cannot apply, calls to that CLI stop with "Open
  /guidance and choose "Reset everything"". That button deletes the file.
- Whatever a provider adds on its own servers cannot be seen.

## Command line (`tare guidance`)

Inspect or reset guidance from any terminal without opening the TUI:

- `tare guidance status [--json]`: shows guidance file state, strict mode, customization counts, latest CLI readings, and drift alerts.
- `tare guidance show [ITEM_ID] [--group GROUP] [--changed] [--json]`: lists items with their mark (`M`/`T`/`D`/`C`/`U`/`-`) or prints one item's full text and metadata.
- `tare guidance reset <ITEM_ID> | --all`: resets one item or every defaultable choice back to defaults (preserving your own variables and custom common texts).

## Out of scope

None of these are built:

- a check before dispatch that inspects Claude's final request outside strict mode (`TARE_STRICT_GUIDANCE=1`);
- an archive of every old vendor text;
- a "read again" button (a reading happens when the TUI opens);
- a real reading more often than once per CLI version, or for Codex (its reading without tokens matched a real
  call);
- blocking a new block by default;
- editing tare's transport protocol texts, or the fixed sentences `run_session` adds around the role guidance (both are shown read-only in `/guidance`);
- changing any default.
