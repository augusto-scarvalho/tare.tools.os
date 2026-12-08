# The shared local GPU

One or more GPUs on the GPU node (`<gpu-node>`, reached over Tailscale) serve three kinds of work: the local text
models, through the node's model gateway; image jobs (ComfyUI); and heavy jobs such as training, image batches and
benchmarks. On a single-GPU node they take turns; on a multi-GPU node each GPU has its own lock so disjoint workloads
can run in parallel. The node keeps the lock(s) and queues; tare reads them, decides whether to wait or to go to
another model, and records what happened.

## Who goes first

- **Image and heavy jobs first.** A text request gives the GPU up within 5 s to an image job that holds it or waits
  for it; the gateway then refuses text with `503 gpu_busy`. A running training step is never interrupted.
- **Text keeps the GPU for 20 s after each request** (idle grace), so an agent's next call does not reload the model;
  an image job waiting longer than 5 minutes ends that grace.
- **Text runs one request at a time**, smallest waiting request first.

## Heavy work on the GPU: the `gpu` command on the node

Never run heavy GPU work directly: it would take the GPU from text and image jobs without the queue knowing.
On the node (from another machine prefix `ssh <gpu-node> "wsl -e bash -lc '...'"`; `gpu hold` needs `ssh -t`):

- `gpu status`: who holds the GPU, what runs, who waits, and a late marker.
- `gpu run --task <name> -- <command>`: waits for its turn, runs, releases. The task name learns its usual duration
  (median of its last ten runs); `status` marks a run past 1.5 times that as late. The only cutoff is
  `--kill-after 2h`.
- `gpu hold --reason "<why>" 30m`: an interactive shell holding the GPU, the time is mandatory; leaving the shell
  returns it.

## Multiple local GPUs

When a node has two or more GPUs (identical or mixed-capacity), each GPU gets its own lock file (`--gpu-locks`):

- **Concurrent text models:** The gateway keeps one resident backend slot per disjoint GPU set, so models assigned to
  different GPUs serve requests simultaneously without evicting one another. A multi-GPU model spans its declared GPUs
  and acquires their locks in canonical order.
- **Scoped yields:** A `gpu run --gpu <id>` job or a standard single-GPU ComfyUI workflow locks and yields only its
  target GPU, leaving local text models on every other GPU online.
- **Automatic multi-GPU ComfyUI offload:** Managed ComfyUI assigns one chosen GPU as its primary device (`cuda:0`) and
  can expose secondary GPU(s) (`cuda:1+`) for oversized diffusion or video workflows (for example via `ComfyUI-MultiGPU`
  / `DisTorch2`). Ordinary workflows lock only the primary GPU; workflows referencing multi-GPU/offload nodes or
  `cuda:1+` automatically lock and yield all configured GPUs atomically, then flush active CUDA caches and release
  every lock on completion.

See [`node/docs/SHARED_GPU.md#multi-gpu-nodes`](../../node/docs/SHARED_GPU.md#multi-gpu-nodes) for `--gpu-locks`,
`CUDA_VISIBLE_DEVICES` rules, `gpu --gpu` usage, ComfyUI offload setup, and generic systemd drop-in templates.

## What tare does when the GPU is taken

- **Nothing waits for a busy GPU.** A local route whose GPU an image job holds is skipped and the next route of tare's
  tiers takes the work at once: a conversation, its explorers and the implementers it delegates (a Work's units).
  A call refused mid-session
  (`HTTP_503` with `busy_reason` `gpu_busy`, `gpu_lease_timeout` or `gpu_lease_cancelled` in its receipt) costs no
  pause before the next route.
- **You decide the fallback.** Explorers fall back to the overflow explorer of `/delegation overflow` (the judge
  picks the tier). A conversation and its implementers follow tare auto's tiers: three nested floors of
  intelligence, at least cheap, at least middling and at least frontier, each holding the implementer routes of the
  role table that "Models per role" in `/routes` leaves on for the conversation (coordinator) or the implementer
  whose class reaches the floor, the cheapest sufficient route first (an allowance in surplus, then free, flat,
  free credit and pay-per-token, the class nearest the floor first inside each); a start takes the first floor,
  which holds every route (one with no class comes last in it), and a failure raises the floor one tier. The
  fleet's default local model leads the first floor.
  A list you write in the Order tab of `/routes` (one tier per line; saved to `<storage>/serve/routing.json`, an
  empty box or "tare's defaults" goes back to the floors) replaces them;
  a unit tries the coordinator's chosen route first and, when its GPU is busy, the policy's next routes.
- **Leaving the GPU to others:** `/local-gpu off` in a chat (or `/local-gpu off default` for the machine) keeps tare
  off the local models; `--no-local-models` does the same for one run.
- **Looking:** `tare gpu status` shows the holder, the queue and, when the node sends it, the estimated wait
  (`--json` for the raw status). When a `tare serve` turn leaves the local model for this, the chat says so
  ("local GPU busy (...), back in about 4 min; moving to the next route"), and `tare gpu report [--days 7]`
  sums the sessions that went to another route because of it, per route, with their tokens and known cost.

## An allowance that lapses is used first

A subscription window or an API credit that renews does not carry over what is left, so tare uses it before cheaper
routes, but only while it is in surplus: what is left, as a fraction, is greater than the fraction of the window still
to run (23% left with 14% of the week to go; once use catches up with the pace the priority ends, so the allowance is
spread, not burned). Every window that limits the route's model must be in surplus. In automatic role selection the
term sits after the `--prefer_*` preference and the same-family and other-vendor rules and before the cost tier; in
tare auto it orders the routes of the tier already chosen and never moves work to another tier. An implementer a
conversation delegates (a unit) tries, on any account, the routes of the kind `--prefer_*` names, then those in
surplus, then tare's implementer ladder, cheapest tier first: with nothing in surplus and the GPU free, a hosted
conversation's unit starts on the local model. Among routes in surplus, the one whose allowance lapses first goes
first (a week ending today before a credit ending next week); the larger lead decides only between two that lapse
together. The planner follows the same rule among the routes the routing profile leaves on for it, after the class (frontier first, or the class you chose for it in `/routes` > Order). Pins, `--*_only`,
a route the routing profile switches off and your own auditor list are untouched. The readings are those of
`tare quota`; the Max plan's monthly API credit has no API, so state it: `tare quota --set anthropic-api 100 --renews 14`
(the balance now, the day of the month it renews, and a third number if each cycle brings a different grant).
The TUI redoes the quota reading in the background at each demand (never waiting for it, at most once a minute), so
the turn after it judges a fresh reading. `tare quota` marks each window or credit "in surplus" (a route is used first when every window that limits its model is) and `tare setup --auto-show ROLE` names the allowance.

## Initial tare auto choice

New **tare auto** native conversations and the first ordinary `tare serve` chat turn share one initial
choice helper. It first checks the owner's configured policy routes for machine/chat opt-outs, installed
profiles and credentials, account quota blocks, and current shared GPU leases/reservations. A resident model
is not GPU ownership: image/heavy work holding or waiting, and another client's reservation, exclude local
routes. Availability is checked again after assessment, before dispatch; the gateway still makes the final
lease admission decision.

When hosted JEV is configured (`TYPESAFE_API_KEY`, including the existing credential vault) and permitted by
machine decision-model settings, tare asks the existing cheap hosted choice worker once, with a 3-second
transport timeout and no routing retry. It sends the **full user request** and eligible tiers described by
configured model identity, transport, context/output limits and profile source evidence. No local judge is
loaded, and no frontier model is called to classify. The serialized UTF-8 assessment is bounded to 6,000 bytes,
including descriptions; oversized requests bypass JEV rather than losing requirements to truncation.
The request text is sent to TypeSafe when JEV is used.

JEV may suggest only an eligible policy tier, not an arbitrary model. Custom tiers keep their actual profile
identities: a tier number is not a universal model-quality score. Routes within a tier and the subsequent
fallback ladder retain owner order. A single eligible tier skips the paid assessment. If the suggested
ladder disappears during assessment, tare retries the full configured policy deterministically, including
earlier available tiers, and records the fallback reason. Malformed/nonfinite or extreme future quota reset
timestamps retain a bounded quota exclusion rather than crashing or blocking forever.
Missing/disabled JEV, timeout/failure, abstention, or invalid/incomplete
probabilities keep the deterministic first-available policy choice. `TARE_JEV_SHADOW=off`, the existing
all-judges-off switch, also disables this assessment. Probabilities are advice, **not calibrated correctness**,
execution permission, or a guarantee of task success. There is no scheduler, persistent ranking service,
per-tool classification, or electricity-price optimization.

The saved deployment's `native_auto_selection.decision` records the source (`policy` or `hosted_jev`), selected
tier, reason, JEV model/input-token usage when reported, and availability exclusions; serve also saves the
selection with its chat session entry. The receipt contains neither raw request text nor credentials.
The initial decision does not pay for an additional shadow classification. Existing observational shadows
elsewhere are unchanged. Explicit deployments, resume, provider continuations, successor sessions and follow-up
turns do not invoke initial routing; their existing saved profile, history and cache identity remain in use.

Offline regression coverage is in `tests/test_jev_initial_routing.py`, `tests/test_tare_auto.py`, and
`tests/test_serve_agent.py`; it uses fixture transports/profiles/lease observations, not providers or a live GPU.

## Which routes automatic routing may use: the routing profile

`/routes` sets the order of each role's routes. The routing profile sets which routes automatic routing may use
for each role. It does not change the order. tare ships a default, and the profile keeps only your differences
from it (key `routing_profile` in this machine's `environment.json`, which the TUI, the CLI and `tare serve`
share). A model that appears later follows the default, and an update of tare's default keeps your entries. For
now the default is the routes each role uses today, so the profile can only switch routes off; an "on" entry
undoes a broader "off". One exception: an "on" naming a local model's route itself grants it that role (below). The
**Models per role** tab of `/routes` edits it ([below](#the-models-per-role-tab-of-routes)).

- **You grant roles to local models; tare never does.** Every local model in use here (`tare setup --local-models`:
  a shipped profile the first gateway publishes and uses, or the generic profile tare setup wrote) has a row in the
  role table, built at load and never saved. Only the roles `relay/role_deployments.json` gives it are on
  (`local-qwen`: implementer and explorer, planner and auditor under `--local_only`); for any other role it is off
  until you grant it: a tick in the Models per role tab, or `tare setup --auto ROLE:ROUTE_ID=on` with the route's
  own id. A grant admits that local route for that role in any mode, not only `--local_only`; under
  `--prefer_local` a granted planner or auditor is not sent outside. An "off" of the same route still wins, and a
  broader "on" (`*@local`) grants nothing. Only a route of the `local` source can be granted a role: an "on" for a
  hosted or reseller route still only undoes an "off". A grant is consent: a pin-only local row granted a role is
  used for it. A generic profile states its model; with no roster record its vendor is `Local` and its bias domain
  its own model id, so two different local models audit each other as the same vendor (not independent) and a model
  never audits itself. A granted planner that declares no reasoning level runs at its own default; one that declares
  levels keeps the rule (high or above). A granted model with no class goes after every route with one for that role,
  and such models among themselves in the order the tab shows them; a board that places one ranks it as any route.

The conversation has a role of its own, `coordinator`: the model you talk to when tare auto starts or moves a
conversation (the TUI's, a `tare serve` chat, `tare-copilot`). The implementer entries no longer decide
conversations; they decide implementer sessions and the units a conversation delegates. Before this, unticking a
route for implementer also kept tare auto from opening a conversation with it; if you relied on that, switch it off
for coordinator as well (`tare setup --auto coordinator:PATTERN=off`, or Coordinator in the tab and "Copy from
Implementer", one step). With no coordinator entries, a conversation is routed as with no profile.

- **Only your own choices pass it.** These still start a route that is off:
  - the model you pick (the picker's concrete model for a conversation or a flow, or a route you name with
    `--deployment` or `--native-deployment`), for the role it runs in;
  - a provider switch you review in the TUI;
  - a role pin (`--implementer`, `--auditor`, ...) of that route, for that role (an auditor pin also covers plan
    reviews, and an implementer pin a conversation on tare auto); an automatic path takes a pinned route as the
    backstop does, it does not skip it;
  - `--coordinator`, for the conversation;
  - the explorer and overflow explorer you set in `/delegation`, as routes: a launch restriction that leaves them in
    place keeps them yours.

  A Work that pauses before its implementer starts (`--wait-before-implement`) remembers which implementer you
  named, so its resume in a later process starts that route, and only that one, as yours. A flow or plan review retried in a later
  process (`--retry-review`) does not: pin the route to run it.

  Everything else is automatic and skips the route: tare auto's tiers and the escalation to a next tier, the role
  tables, the planner, auditor, vision, researcher and heads-up lists, a saved `routing.json` (the order file does
  not switch a route back on), a challenger sampled by `/delegation`, a route the coordinator names for a unit's
  implementer, a plan or a search (the coordinator is a model, so its choice is not yours), the conversation's own
  model when a unit falls back to it (it was picked for the conversation, not as implementer), and a planner
  reviewing its own plan when no independent reviewer is left (that is plan-auditor work). A choice is for one
  route in one role: picking a model for the conversation or pinning it as planner does not make it your auditor.
  The relay mesh's chairs have no choice of yours: the profile decides for its implementer, planner, auditor and
  plan-auditor chairs (a chair that is off is skipped like an exhausted one); its bookkeeper and overseer are not
  roles of the profile. The mesh's planner starts its CLI without naming a model, so the CLI runs whatever it is set
  to: any entry that switches a model off for `planner` on that CLI (or on every source) refuses it, because tare
  cannot tell which model would run. A command you set yourself in `RELAY_PLAN_AUDIT_CMD` or `RELAY_CODE_AUDIT_CMD`
  is your command, not a route: the profile does not read it.
- **Two layers.** Each automatic path skips a route that is off and takes the next one, and says why (below).
  Behind them, every new start of a role checks again where it starts (a session, a Work's implementer, or a
  vision, heads-up, research, `tare explore` or `tare-copilot` call, an edited last message included): a start the
  user did not choose is refused with
  `SWITCHED_OFF_FOR_ROLE`, so a path that forgot to skip refuses loudly instead of running the route. A session
  that already started goes on: a follow-up turn or a resumed session keeps its route. A fresh session is a new
  start and is checked: after an edited earlier message, a mode change, a spent budget or an escalation,
  `tare serve` moves the chat to the next route that is on.
- **Rules come first.** A provider declined in setup, a route not yet proven here (`NOT_QUALIFIED_PIN_ONLY`), an
  older model (`OLDER_MODEL`), an auditor of the same family, a missing credential or a spent quota keep their own
  reasons. An "on" entry never makes such a route usable.
- **A proof lifts `NOT_QUALIFIED_PIN_ONLY` for a known line.** `tare setup --prove ROUTE` makes one minimal call and,
  when it answers, one short role check: an implementer session (at most 6 calls and 5 minutes, at the route's own
  effort) on a throwaway folder it then deletes, told to read `value.txt`, change 41 to 42 and deliver. tare, not a
  model, judges it: it passes when the session delivered and the file reads 42; otherwise the proof fails and says
  whether the session did not finish (its status and reason) or delivered without changing the file. Only the
  result is kept, never the reply. Once both passed on this machine, that route, if its endpoint serves its vendor's
  own model (it has a line), is used automatically for the roles its row lists; a failed role check leaves it
  pin-only. Proving a model's CLI route does not lift its API route. A route with no line (a reseller's) stays
  pin-only unless it mirrors a model another row already serves automatically: the same author in the roster and the
  same id once each catalogue's decoration is off (Bedrock's `us.zai.glm-5.3` is OpenRouter's `z-ai/glm-5.3`; a
  Flash, Pro, preview or dated id is another model). Then a proof makes it automatic for the roles both rows have, as
  that row's reserve (tied up to the kind of billing, it goes after it). A proof recorded before the role check
  existed still counts.
- **A newer version needs no release of tare.** When a vendor's CLI lists a new version of a known line (Codex lists
  `gpt-6.2-sol`, and discovery writes `codex-cli-gpt-6-2-sol`; for Claude Code, discovery writes
  `claude-fable-5-3-cli` when the `fable` alias resolves to it, see [model picker](MODEL_PICKER.md)), the route gets its role row when tare loads the role
  table: a copy of the row of the newest version of that line on the same source (same endpoint and protocol; here
  `codex-cli-gpt-6-1-sol`), with the same roles and cost tier, pin only. So it can be pinned at once, shows `!` in the
  matrix and can be proven; after a proof it is used automatically and becomes its line's newest version, so the
  older one counts one class lower. Only a route of the vendor's own CLI or API gets one, never a reseller's or a
  local model, and only when no row names it: a row written in `relay/role_deployments.json` always wins. Nothing is
  written to a file.
- **A skipped route says why:** `SWITCHED_OFF_FOR_ROLE` and the entry, in tare auto's skipped routes, in a role
  table's candidates and in "No route can start", with how to switch it on (`tare setup --auto ROLE:ENTRY=on`) or
  pin it, so the coordinator can tell you. A role left with no route behaves as when none is available: no auditor
  means the change is not audited, no coordinator means tare auto cannot start a conversation and no implementer
  that it cannot start an implementer session (both `tare_auto_no_route_available`), and a plan whose planner
  is off for `plan-auditor`, with no independent reviewer left, is blocked before any model call
  (`ROUTE_BLOCKED`, "No eligible plan-auditor").

An entry is `MODEL@SOURCE` or a route id. tare reads a route by what it is, never by what its model's name
resembles:

| Entry | Matches |
|---|---|
| `claude/fable@api` | Claude Fable on Anthropic's API, every version, a new one included |
| `claude/fable-5.2@api` | only Claude Fable 5.2 there |
| `claude/*@claude-code` | every Claude line on Claude Code |
| `*@openrouter` | every route on OpenRouter |
| `openrouter-muse-wonder` | that one route, a route with no line, by the id `tare models` shows |

- A route has a line only where its endpoint is the vendor's own: the vendor's CLI or API, Codex Direct for
  OpenAI, or AGY serving Google's or Anthropic's model (`agy-claude-opus-5-5-cli` is `claude/opus-5.5@agy`, at
  every effort). A reseller, a custom endpoint or a local model has no line, even when its model is called
  `claude-fable-5-2`: name it by its route id or by `*@SOURCE`.
- `MODEL` is `*`, a vendor (`claude/*`), a line as `relay/model_lines.json` names it (`claude/opus`, `gpt/sol`,
  `gemini/argon`) or a line and version (`gpt/sol-6.1`; at most three parts of at most four digits).
- A route with a line is named only by `MODEL@SOURCE`, so one entry covers every route id of it on a source
  (`claude-cli` and `claude-opus-5-5-cli` both run Claude Opus 5.5 on Claude Code): `tare setup --auto` refuses a
  route id for such a route and prints the entries to use. A route id saved for one anyway is read as its version
  on its source, and `tare setup` says so.
- A route id names exactly one route, the one tare resolves it to (`local-qwen` and `qwen38-gsq` name the same
  route), and never another route that runs a model of the same name: two gateways that both serve `default` are
  two routes, and `default-high` is a third. `auto`, `tare-auto` and `local-default` are names of automatic
  routing, not routes: `tare setup` refuses them and ignores a saved one. A name that becomes a route when it
  runs is checked as the route it became: `local-default` as the fleet's default route, `local-auto` as Swift
  Flash-Next when the host is idle and as its own route otherwise, `auto` and tare auto as each candidate they
  take.
- `SOURCE` is `*` or one of `claude-code`, `codex` (the Codex CLI and Codex Direct: one ChatGPT plan), `agy`,
  `opencode-sub`, `opencode-api`, `api` (only a vendor's own API: Anthropic, OpenAI, Google), `openrouter`,
  `bedrock`, `local`, `other-api` (any other endpoint paid per token).
- The most specific entry wins: a route id, then a version, a line, a vendor, `*`; at each of these a named
  source beats `*`. When "on" and "off" tie, "off" wins. Two entries tare reads the same
  (`claude/fable-05.2@api` and `claude/fable-5.2@api`) are one: setting one replaces the other.
- Roles: `coordinator` (the conversation tare auto starts or moves: the TUI's, `tare serve` chats and their forks,
  mode changes and escalations, `tare-copilot`), `implementer` (tare auto's tiers for an implementer session, the
  role table, Work units and the units a conversation delegates, the fallback to the conversation's own model
  included), `explorer`, `planner`, `plan-auditor`, `auditor`, `researcher`, `vision`, `heads_up`. An implementer
  pin still covers a conversation on tare auto (its tiers are then that one route).
- An entry tare cannot read is ignored and named by `tare setup`; it never stops routing.

```
tare setup --auto auditor:claude/*@*=off --auto auditor:claude/opus@api=on   # audits: of Claude, only Opus on the API
tare setup --auto auditor:claude/opus@api=default                           # back to tare's default
tare setup --auto-reset auditor                                             # forget one role's entries
tare setup --auto-reset                                                     # forget the whole profile
tare setup --auto-show auditor                                              # what the role considers, and why not now
```

`--auto-show` prints one row per route the role considers, checked without a live probe:

```
auditor: the routes automatic routing considers (tare setup --auto auditor:PATTERN=on|off|default)
  route                  line@source                   profile                        now
  codex-cli-gpt-6-1-sol  gpt/sol-6.1@codex             on                             usable
  claude-opus-5-5-cli    claude/opus-5.5@claude-code   off (claude/opus@claude-code)  usable
  claude-api-opus-5-5    claude/opus-5.5@api           on                             CREDENTIAL_UNAVAILABLE
  claude-fable-5-2-cli   claude/fable-5.2@claude-code  on                             NOT_QUALIFIED_PIN_ONLY
```

`tare models --role ROLE` shows the same state in its "Automatic for ROLE" column.

### The Models per role tab of `/routes`

The second tab of `/routes` edits the same profile. Pick a role (it opens on Coordinator, "the model you talk to,
when tare auto starts the conversation"); each row is a model line by its name (Claude
Fable), grouped by vendor, and a route with no line is a row of its own under Other, by its catalogue label or id;
each column is a source (Claude Code, Codex, AGY, OpenCode sub, OpenCode API, Vendor API, OpenRouter, Bedrock,
Local, Other API) that has a route for that role here. Vendor API is the model owner's own API (Anthropic for
Claude, OpenAI for GPT, Google for Gemini); OpenRouter, Bedrock and the OpenCode API are resellers of the same
models, each a column of its own, so the origin and a reseller can be switched separately. The search finds a row by its name or its technical name
(`claude/fable`), which the status line shows. Space, Enter or a click on the selected cell ticks it. Nothing is
written until Save, and Esc asks once before it discards unsaved changes. On a cell whose route is `!` for `NOT_QUALIFIED_PIN_ONLY` and has a model line, or mirrors a model another route already serves automatically, `p` (or the Prove button) asks to confirm one minimal real call and one short task per route, naming each route and its cost line, and then makes them: the same proof as `tare setup --prove ROUTE` (or `tare prove all` / `tare prove all --dry-run` in bulk, and `P` / Prove all in `/routes`, after one confirmation listing every pending route's cost line), kept in the setup (never the reply), after which the route is automatic where ticked on (a mirror as a reserve after the route it mirrors). A route that answers but fails the short task stays pin only, and the status line says why. Unsaved ticks stay, and Save keeps the proofs. The file Save writes is the one the
equivalent `tare setup --auto` commands write.

The rows, like `--auto-show`, are the routes the role's automatic path considers, each checked as the paths that
reach it check it, under that role (so `--prefer_local` and the other launch restrictions read as at run time), and
read again each time the tab is shown or the Order tab saves: coordinator and implementer the Implementer list you
saved in the Order tab (none: the fleet's default local model), planner the list you saved there if any
(availability), and all three their role table (the rules that rank it, qualification and older models included; the
coordinator on the implementer rows); explorer its
role table; auditor and plan-auditor your auditor routes when "Use my auditor routes" is chosen in the Order tab,
and their role table otherwise, never both; researcher its list (availability and the research tool's own
admission), the implementer tiers (the `/research` link summary) and the Codex web search helper; vision and
heads-up their list, an empty saved list read as their writer reads it. A route one path takes is usable even when
another path refuses it.

| Cell | Means |
|---|---|
| `[x]` | on |
| `[ ]` | off by you |
| `!` after it | not usable now: a rule above the profile (not set up, `NOT_QUALIFIED_PIN_ONLY`, `OLDER_MODEL`, a missing credential, a spent quota) decides, and the status line says which. The tick stays yours: you can tick it on or off and Save keeps it, but a tick does not override the rule ("on, but not used automatically now") |
| `~` after it | a version entry differs from the line's |
| `.` | not carried by that source: nothing to tick |
| `n/a` | that source carries it, but not for this role: nothing to tick |

- Unticking writes `off` for the line on that source; ticking it back removes the entry. An `on` is written only to
  undo a broader `off`, or as a grant: a local model is a row of every role, `[ ]` where its row does not give the
  role, and a tick there writes an `on` with its route id ("granted by you"); unticking removes it. Ticking a cell also removes the version entries of that line on that source for that role,
  and the status line names them before you save.
- Bulk actions for the role: a vendor or a source on or off (`claude/*@*`, `*@openrouter`), subscriptions only
  (`opencode-api`, `api`, `openrouter`, `bedrock` and `other-api` off), copy another role's entries, and tare's
  defaults for the role. "Off" is one broad entry, and the entries inside it go. "On" removes the entries inside
  it, then writes an `on` for each line there that a broader entry still keeps off (after `*@api` off, "Anthropic:
  every model on" writes `claude/opus@api` and the other Claude lines on the API), never one that changes nothing.
  Afterwards every cell of the vendor or source reads as asked.
- The status line says only what the ticks show, for the role shown and for every role with unsaved edits, whichever
  role is shown. From the ticks alone: no route ticked on for a role, and what then happens ("No route is ticked on
  for Auditor: the change is not audited"; for Coordinator, tare auto cannot start a conversation and stops before
  any model call with "tare_auto_no_route_available: No route can start.", while the model you pick still starts
  one); and, judged by the rule every audit selection uses
  (`landing_policy.independence`), an implementer ticked on that every auditor ticked on would be refused for, of
  its own model or line ("No auditor ticked on may audit implementer X (same model or line): its changes are not
  audited."), or that only auditors of its own vendor would audit ("Every auditor ticked on for X is of the same
  vendor: its audits run, labelled not independent."); an auditor of another vendor ticked on leaves no line, and an
  identity tare cannot tell raises none. As advice: routes ticked on, none of them usable now, and why. No line says
  that a route will or will not run.
- Save writes only the roles edited in the tab, over the file as it is then, holding the file from its read to its
  write under an OS lock that `tare setup --auto` and `--auto-reset` also take, so neither overwrites the other; an
  entry another shell saved for another role stays. When a role edited here also changed in the file since the tab
  opened, nothing is written: the status line says so, the edits stay on screen, and Reload reads the file again,
  dropping them. The other writers of `environment.json` (`tare setup`'s other choices, the Setup panel) do not take
  the lock yet.
- Entries no cell stands for (`*@*`, a vendor, a version, a line on every source, a line or route the role no longer
  has, an entry tare cannot read) are listed under the table, as written and as plain text; Enter or a click removes
  one.

## Reserving the GPU for a bench or a long run

From this machine, without ssh (contract `gpu-lease/2`; the node needs its API token, see
[`node/docs/SHARED_GPU.md`](../../node/docs/SHARED_GPU.md)):

- Save the node's token once: `tare setup --credential TARE_GPU_TOKEN` (the value from the node's
  `~/.local/state/tare-qualified-models/api-token`, read from stdin, kept in the vault).
- `tare gpu run <name> 2h [--gpu gpu0|gpu1|gpu0,gpu1|all] -- <command>`: reserves the GPU(s) for text up to the time
  given (at most 4 h), runs the command and releases it when the command ends. Only the tare sessions the command
  starts use the reserved GPU(s): they carry the reservation's secret (`TARE_GPU_RESERVATION`, sent only to local
  routes). Your other conversations, the Copilot and every other client get "reserved" on overlapping GPUs and take
  their next route at once, like for a busy GPU; on multi-GPU nodes, models assigned to unreserved GPUs stay free.
- `tare gpu hold <name> 2h [--gpu gpu0|gpu1|gpu0,gpu1|all]`: the same without a command, until the time ends or Ctrl-C.
  Omitting `--gpu` reserves all configured GPUs on a multi-GPU node (or the sole GPU on a single-GPU node).
- `--wait 30m` keeps trying while the GPU is taken (a training job is never cut for a reservation); without it, one
  try. The reservation renews itself every ttl/3; if the node ends it, tare says so and the command goes on with a
  shared GPU.

## Lease qualification: `res-ip-d`

This bounded experiment uses the actual shared GPU lease protocol (`gpu-lease/2`) in disposable Linux state,
with real flock, processes and loopback HTTP. It runs no GPU workload, downloads no models and changes no
installed service. Process death/restart is exercised; the operator's machine is not rebooted.

| Boundary | Required behavior |
|---|---|
| Concurrent admission | Recheck under the existing admission lock; preserve the first grant and refuse the contender. |
| Storage | Commit the restart fence before acquiring the GPU; unavailable/corrupt state refuses without holding it. |
| TTL and maximum duration | Missing renewal expires the reservation; renewal cannot extend its original maximum. |
| Revocation | Old IDs/secrets/fences cannot change a successor; admitted work keeps exclusion until completion. |
| Owner death/restart | Kernel lock is released, stale metadata grants nothing, and the same state yields a larger fence. |
| Cancellation | A local cancelled/dead waiter leaves the queue. A disconnected remote holder loses its reservation through TTL; local cancellation is not remote cleanup acknowledgement. |
| Kernel client | One loss notification; leaving a lost reservation cannot release its successor. |

Node owns this resource's lock and reservation; the pinned Kernel client consumes the protocol and OS chooses
when to reserve or reroute. Kernel's `WorkspaceLease` is a pinned Git workspace descriptor, not a TTL resource
reservation. This reconciles `res-ip-d` with TCP-06 without claiming Genesis activation, global deadlock freedom
or a replacement for its multi-agent authority protocol. TCP-06 keeps its own recorded obligations.

## Which models the node serves

The fleet is yours. The node ships tare.tools' catalog: the models we qualified, with what each does well. Your fleet
picks from it, adds your own models (only the weights' path on the node; the backend's arguments if you want) and
sets the default, which tare auto runs locally (the `local-default` route of `/routes`; tare's measured profile
when the default is a catalog model, a generic one when it is yours). The catalog's models are listed first.

- `/fleet` in the TUI: check catalog models, one line per own model (`name /path/to/weights.gguf -c 32768`), the
  default; Save changes the node at once.
- `tare fleet` shows the catalog and the fleet; `tare fleet add|remove <id>...`, `tare fleet default <id>`,
  `tare fleet own <name> <path> [-- <args>]`. Both use the node token of `tare gpu` and refresh this machine's view.
- On the node it is `~/.config/tare-node/fleet.json`, which updates never touch
  ([`node/docs/QUALIFIED_MODEL_FLEET.md`](../../node/docs/QUALIFIED_MODEL_FLEET.md)).

## Where the pieces live

- The contract between the node and tare, `gpu-lease/1` and `/2`: the kernel's `docs/GPU_LEASE_CONTRACT.md`.
- The node's service (gateway, lock and queue, `gpu` command, ComfyUI hook, reservations, its installer):
  [`node/`](../../node/README.md) (`docs/SHARED_GPU.md` there). The node runs an installed version of it
  (`~/.venvs/tare-node`), not a checkout; tare.tools.local-labs keeps the experiments and the qualification evidence
  the fleet registry cites.
