# Project permissions in the TUI

For normal coding requests, ask in the conversation. Before anything is
implemented, tare shows the planner's whole plan in an **Implement this plan?**
dialog: its summary, steps, files, checks, what it must achieve and what the
planner left uncertain, scrollable. It offers **Implement this plan**, **Change the plan** and
**Deny**; when the plan's files still need edit access, it also offers
**Implement, always allow edits here**, so one dialog covers both questions. **Change the plan**
implements nothing: the coordinator is told you want changes, with what you
typed in the line above the buttons (or it asks you what to change), and the
revised plan is shown again before anything is implemented. An approval is remembered for that
plan: corrections of the same task under the same plan do not ask again, and a new plan asks again.

**Before implementing** in `/permissions` chooses this. **Show me the plan and
ask** shows every new plan, even in a project that already allows
edits. **Go straight on** implements without showing the plan, as tare did
before: if the plan needs edit access the project does not allow yet, an inline
question offers **Allow for this task**, **Always allow in this project** or
**Deny**, showing the affected files and checks.

The choice has two levels in the same panel. **My default, every project** is
yours, set once for every project; until you set it, it is **Show me the plan and
ask**. **Before implementing** is the selected project's: **Use my default** (it
names what your default is now, and it is what a project shows until you choose
for it), or one of the two choices above, which then holds for that project
whatever your default says. A new project follows your default. Both apply at
once, also to open conversations.

Either way, approval continues the same plan and conversation and covers that
task's corrections; a new plan or other files ask again. The worker waits without inference while you decide; a
denial starts no implementer and is not requested again in that user turn. The wait does not spend the turn's
time: its time limit stops while the dialog is open and resumes, with the same time left, when you answer.

Without an interactive frontend (`tare serve`, headless and scripted runs)
nobody can be shown the plan, so nothing changes there: a plan whose files are
already allowed is implemented, and one that needs edit access is refused.

Remembering grants project file changes and checks; it does not enable arbitrary
commands, disable sandbox policy or adopt project instructions. Existing edit or
commands/yolo policy avoids another edit prompt. The coordinator's prompt, tools,
configuration and history stay unchanged. Explicit native `/session` tools keep
their saved scope.

Open `/permissions`, **Settings → Project permissions**, or **Project permissions**
in the command palette. The panel shows the selected project's saved defaults,
the current conversation's actual permissions, and its recorded project instructions.

## Choose defaults for new conversations

| Mode | Allowed tools |
| --- | --- |
| Read only | Read files, list folders and search project text |
| Edit files | Reading plus edits within the selected paths |
| Edit + system commands | Scoped file tools plus commands: in the sandbox with an **Action review**, otherwise the terminal tools for `/session` tasks (below) |

**Before implementing** and **My default, every project** (above) are saved with
the same **Save** but are read each time a plan is about to be implemented, so
they also reach open conversations. Your default is kept beside the project
defaults, in `<storage>/console/project-permissions/defaults.json`.

Enter one project-relative file or directory per line. Use `.` for the whole
project; for example, `src` and `docs` permit edits inside those directories.
Globs, parent traversal and `.git` paths are refused. Reading remains available
across the project. Unknown projects initially use **Read only**, no edit paths,
and quarantined project instructions. Explicitly saved permissions remain available.

Click **Save for new conversations** to persist a change. Editing the form or
opening the panel does not save anything. Closing after a successful save also
updates the current conversation's controls if execution has not started.
Starting a new conversation, opening another project, or reopening the TUI loads
that project's defaults. Reopening a saved draft retains its selected settings. The panel labels those
pending settings separately from the defaults, so its next message does not
appear to have permissions it will not use.

Defaults are stored outside the project, separately for each project and control
root. Stale saves are refused until Refresh. An unreadable preferences file is
preserved and prevents a new direct session from starting; existing saved sessions
can still resume with their original settings.

## Saved conversations retain their permissions

The **Effective permissions** section reads the saved session's role, admitted
tools, edit paths, terminal setting and named checks. Changing project defaults
does not modify that session. Resume uses its saved configuration, without
repeating new-session scope arguments.

**Action review** can be set to **Automatic: Codex or Tare + Jev** when protected
commands are enabled. Codex CLI execution uses native Auto-review and its sandbox;
other connections use Jev and Tare MXC, with an additional Tare review only when
Jev requests one. Configure the Jev key in Setup, Helpers. This is action approval;
the independent Work auditor still checks the delivery separately.

Whatever the review, a protected command cannot read the project's secrets: `.env`
files (not `.env.example` and other samples), `.ssh`, `.aws`, `.npmrc`, `.pypirc`
and similar credential files and folders, at any depth and in granted folders. It
gets `Permission denied`, so a test that reads `.env` fails there; when that is
the only kind of failure, the check is reported as inconclusive
(`ISOLATION_SECRET_DENIED`), not as broken code. While such a
command runs, you cannot rename, move or delete the folders above one that lies
inside an editable folder (`services` and `services/api` for `services/api/.env`
when the whole project is editable). A project with
more than 32 of them refuses protected commands until you move some out
([Conversation roles](CONVERSATION_ROLES.md) says what you see and the limits).

For delegated implementation and named checks, the current saved project review
policy applies even in an older conversation. The coordinator's saved prompt,
tools, history and edit scope stay unchanged. Direct saved agent sessions and
explicit Work runs retain their own policy. Automatic routing currently requires
Windows; a missing service or sandbox refuses the action.

With **Action review** set to **None: terminal on this machine, no sandbox**,
`/session` tasks (and `tare agent --terminal`) get the terminal tools, which run
commands directly on this machine as you: with network access, your files and
credentials in reach, no sandbox and no review. It is the mode for when you are
present and trust the model; for a `/session` task **Effective permissions** says
`System commands: Terminal on this machine, not sandboxed, not reviewed`, and each
command shows as **Unsandboxed command** in the activity. The main conversation
never gets this terminal: its coordinator and the workers it starts edit files and
run the configured checks, and the panel says `System commands: Not in this chat`.
Choose an Action review instead to run commands inside the sandbox. Configured
checks are different: they run in the sandbox in every mode ([below](#checks-run-in-the-sandbox)).

A local model never gets this terminal, in local-only mode or when a session's
model is local in any other mode. Such a session runs without the terminal tools
and still reads and edits within its write scope; its first reply and the model
itself are told why, and **Effective permissions** says
`System commands: None for a local model`. A session saved with the terminal
before this rule cannot be resumed on a local model: start a new conversation or
continue it on a cloud or CLI model.

Configured checks remain a separate new-session field. Flows
retain their own scopes and do not take permissions from these direct-conversation
defaults.

## Checks run in the sandbox

Every check tare runs for a model's work runs in the Windows sandbox (on Linux, in
bubblewrap: [the Linux sandbox](LINUX_SANDBOX.md)), in every mode
(**Read only** and **Edit files** included), not only with an **Action review**: the
coordinator's `check`, an implementer's or auditor's `verify`, the checks of a unit
before and after its implementer, the session's own checks before a change is
applied, and a Work run's verification. A check there has no network (loopback
included), reads only the project, its runtimes and granted folders, writes only the
plan's edit paths and its own scratch, and cannot read secret files. No model reviews
these checks and none of your review budget is spent: tare registered them, no model
typed them. A project with an **Action review** keeps its own policy for them.

That scratch is a private folder that is also the check's profile: its `HOME`,
`USERPROFILE`, temporary folders and, on Windows, `APPDATA` (inside the sandbox Windows
gives it its own `LOCALAPPDATA` too). tare deletes it when the check run, unit, Work
attempt or session turn that made it ends, together with a candidate's pytest
temporary folder. So a check starts with an empty profile: a tool that needs something
from your `AppData` or home folder (a cache, a global configuration, a login) does not
find it there.

A check can need what the sandbox denies: a test that starts a server on
`127.0.0.1`, or one that reads `.env`. When every failure of a check is such a
denial, tare does not call it a failure; it asks **Run this check outside the
sandbox?**, naming what was blocked, the check and its exact command, and that
outside the sandbox the program can use the network and read your files. The
dialog starts on **Do not run it**; the other answers are **Run it outside the
sandbox this turn** (for every check the sandbox blocks until the turn ends) and
**Always run this project's blocked checks outside it**. A yes reruns that check
outside the sandbox and its receipt says so, and why. A no leaves it unjudged, and a
change it checks is not applied on its strength. The turn's clock stops while you
decide. An ordinary failing test asks nothing: it is a failure.

Whatever runs the tests (`unittest`, `node --test`, jest, `cargo test`, not only
pytest), a check that fails and prints a line showing that the sandbox blocked
something during it asks the same question, but stays **failed**: a refused
network connection (`[WinError 10013]`, `connect EACCES`, Rust's `code: 10013`),
a failed name lookup (`getaddrinfo failed`, `ENOTFOUND`, cargo's `Could not
resolve host`), a permission error on a secret file or on a file outside the
folders checks may read (Rust's `PermissionDenied` or `os error 5`, which name
no file), Node's `lstat 'C:\'`, or rustup's `could not choose a version`. The
dialog says the check failed, what was blocked, and shows that line of its
output. A yes reruns it outside the sandbox and that run decides, green or red;
a no keeps it failed, and the model is told the failure may come from the
sandbox rather than from its code. A model could print such a line on purpose;
it still only reaches the question, which starts on **Do not run it** and shows
the exact command.

Measured on Windows 11 (2026-11-13): **Node checks run in the sandbox**
(`node --test`, `npm test`, a script; CommonJS or ES modules, with a flat
`node_modules`). Node reads the drive's root folder to load any script, which the
sandbox denies, so tare starts it there with `--preserve-symlinks
--preserve-symlinks-main` (in `NODE_OPTIONS`), which skips that read. A project
whose `node_modules` holds links (pnpm, `npm link`, workspaces) does not get
them, because its packages find their dependencies through the links' real
folders: its Node checks still fail on the drive's root folder and ask, as does
a Node older than 12, which rejects those options. **`cargo test`** builds and
runs a crate with no dependencies in the sandbox; a crate with dependencies
cannot fetch them there, so it asks. A Godot project's scripts run there (measured
2026-11-14, Godot 4.7.2: `--headless -s tests/smoke.gd`, its `user://` files in the
private `APPDATA`); its `--import` does not, because Godot's editor needs more than the
256 MiB a process may use in the sandbox, and fails (exit 3221225477) without asking.

**A check or command is judged by its activity, not by a clock.** One that writes
output or uses CPU time keeps running, however long it takes. One that shows
neither for 5 minutes is stalled. In the TUI's conversation tare then asks
**Keep waiting for this check?** (or this command), says how long it has run and
how long it has been silent, and stops nothing by itself: **Keep waiting** (asked
again only after another 5 silent minutes), **Stop it** (the check stays
unjudged), or, for a sandboxed check of a project without command protection,
**Stop it and run it outside the sandbox**. A test that waits for a connection the
sandbox refused (a `node --test` file whose server stays open after the sandbox
refused the test's own connection to it) waits silently like this; the dialog
does not claim that is the cause. Where nobody can be asked (`tare serve`, `tare
agent` without the TUI, Work runs) tare stops a stalled check or command and
says it showed no activity, and stops any other after 2 hours, saying it was
still running; `--unlimited time` removes those 2 hours (a Work run's candidate
verification follows the same rule). A check that reaches a
limit is unjudged and no longer asks whether to run it outside the sandbox: a
limit is no sign of a sandbox block.

**Always** is saved for the project on this machine (every frontend, `tare serve`
and Work runs included) and shown in `/permissions` as **Run checks the sandbox
blocks outside it, without asking**; clear the box and **Save** to be asked again.
**Always** never applies to checks of a local model's work (local-only mode,
`--prefer_local`, or a local implementer): those are asked about each turn, the
dialog offers only **Run it outside the sandbox this turn** and **Do not run it**,
and without the TUI they do not run outside.
Without the TUI (`tare serve`, headless runs, Work runs) nobody can be asked: such a
check stays unjudged unless the project has **Always**.

**A check that already fails before any change** is asked about before the
implementer starts. tare runs a unit's checks on the unchanged project first; when
one is red there (after any sandbox question above settled), the TUI's conversation
asks **Implement with a check that already fails?**, names the checks and shows
their output, before any model call of the implementer:

- **Continue: this change must make it pass**: as before. If it still fails after
  the change, nothing is applied, and the result says it already failed before.
- **Continue without this check**: for this change only, tare leaves it out of the
  checks it runs after the change and of the implementer's checks, and judges the
  change by the others. The result names it (`checks_set_aside`, and "not judged
  by ..., which already failed before the change (the user's decision)"), and the
  audit is told. The project's other checks still run before the change is applied;
  the one set aside does not, so a new failure inside it would go unseen. Not
  offered when no other check would remain.
- **Stop** (also Escape): no implementer starts and nothing is spent on one; the
  result names the checks that already failed, and the coordinator tells you.

The dialog starts on **Stop**, unless every failing check is a test the plan itself
names (a request to fix what an existing test catches): then it says so and starts
on **Continue**, so a reflex Enter goes on to the fix. One answer holds for the rest of the turn while the
same checks fail; a new turn, or other failing checks, asks again, and nothing is
saved for the project. **Continue without** stays with the change it was given for:
a correction the auditor asks for, a recheck or a resumed worker judges that kept
change without the same checks, in a later turn too, and is not asked again. Nobody is asked where no one can be (`tare serve`, Work runs): the unit runs
as before. Nor is it asked when the only failing checks are tests the plan writes
(a new test fails until it is written), or on a retained candidate, whose checks
already ran on a change.

A project whose checks cannot run in the sandbox at all (more than 32 secret files
or nested repositories, folders more than 32 levels deep, a check program that is
not found) gets the same question for each check, with that reason, rather than
losing its checks or running them outside silently.

Where the system has no sandbox (macOS, Windows without the process sandbox, Linux
where bubblewrap cannot start its sandbox), checks of a hosted model run as before,
as you, and each receipt says **not isolated: no sandbox on this system**; so does
**Effective permissions**, and on Linux it adds **Why there is no sandbox:** with
what is missing ([the Linux sandbox](LINUX_SANDBOX.md)). In a
**Read only** project tare asks before running a check there. A local model is not
used as implementer on such a system: it runs only where its checks are isolated.

## Vendor inference CLIs

Official vendor inference CLIs (`cli://claude`, `cli://codex`, `cli://agy`) run
with two transport defenses on top of each CLI's own toolless/read-only switches
and boundary hooks:

- **Strict environment scrubbing**: every vendor CLI call (including version,
  capability, guidance, vision, and quota probes) receives only an explicit
  safe baseline environment, stripping ambient cloud, VCS, package-registry,
  database, provider-override, and cross-vendor variables on every platform.
- **OS transport sandbox (`TARE_VENDOR_CLI_SANDBOX=auto|required|off`)**:
  - On **Windows (`windows-mxc`, `public-egress`)**, the CLI can read OS/runtime
    roots and write only to its ephemeral request directory and its own vendor
    state folder; user credential folders (`.ssh`, `.aws`, `.gnupg`, `.kube`,
    `.docker`, `.npmrc`, `.pypirc`, `.netrc`, `_netrc`, `.git-credentials`) and
    the other vendors' state folders are explicitly denied, and kernel WFP rules
    block loopback, RFC 1918 LAN, link-local/IMDS, and Tailscale/CGNAT
    (`100.64.0.0/10`) egress while allowing public vendor HTTPS endpoints.
    Non-interactive Windows sessions where Win32 DLL initialization inside MXC
    fails (`0xC0000142`) are detected automatically.
  - On **Linux (`linux-bwrap`, `host-egress`)**, bubblewrap isolates the CLI in
    user/PID/IPC namespaces with `--cap-drop ALL`, `--disable-userns`,
    `--remount-ro /`, seccomp BPF (`AF_VSOCK`/`io_uring`/foreign-arch blocked),
    `prlimit`, strict mount allowlists, and mode-000 credential/cross-vendor
    masks while retaining host network egress for HTTPS API inference.

In `auto` mode (default), tare uses the OS sandbox whenever the real host probe
succeeds and records honest status in `/permissions`, `tare doctor --native`,
and each call's `cli_confinement` receipt. Set `TARE_VENDOR_CLI_SANDBOX=required`
to fail closed (`CLI_SANDBOX_UNAVAILABLE`) if the OS sandbox is unavailable, or
`off` to disable the OS wrapper (environment scrubbing still applies). OS
process confinement wraps `VendorCliClient` inference calls; auxiliary CLI
helpers (model discovery, login/quota checks, and vision `see()`) use strict
environment scrubbing, and vision CLI helpers refuse unsandboxed execution when
`TARE_VENDOR_CLI_SANDBOX=required`.

## Project instructions

The panel shows the absolute project and root `AGENTS.md` path, SHA-256 (or
observed absence), reviewed text, and the saved conversation snapshot when present.
Opening or closing it adopts nothing. Instruction adoption and edit/command
permissions are separate choices; editing in quarantine is allowed with explicit
write scope.

Choose root adoption explicitly; nested discovery is a separate checkbox, off by
default. Save revalidates the preview shown on screen and the preferences revision.
If the file changed, Refresh and review it again in the same panel before saving.
An invalid preview disables adoption but still allows saving while ignoring
instructions.

The checkbox trusts the repository's `AGENTS.md`, not one copy of it. In a Git
checkout the trust covers every worktree of that repository (they share its common
Git directory), and a session loads the root `AGENTS.md` as committed: a merge or
pull that changes it needs no new review. An uncommitted change to it (modified,
staged, deleted or untracked, as an agent's edit would be) is not loaded; the
committed version is, and a new conversation's welcome says so. Saving the panel
with the box checked reviews that edit and loads it while it stays as reviewed.
Agents commit and merge here too, so a committed change
is no review: while the last commit that changed `AGENTS.md` is under seven days old,
every new conversation's welcome names it (commit, subject, lines added and removed).
Unchecking it in any worktree untrusts the repository in all of them. Outside Git
the reviewed bytes are pinned as before (an absent file is pinned as absent), so a
change needs a new review. Policies saved as `adopted` keep their pin until saved again.

New conversations remain quarantined until explicit adoption, including when
older saved preferences supply edit permissions. Legacy configurations/sessions
without an admission field are labeled legacy and retain their original contract.
Defaults saved from a resumed conversation never modify that session. New pending
conversations and drafts transport the entire selected admission policy; switching
projects loads that project's defaults.

With nested discovery explicitly enabled, mediated file access observes ancestor
`AGENTS.md` files only along the accessed subtree. Deeper rules apply there; no
recursive scan or whole-tree security attestation is performed. Observations and
absences are pinned in saved sessions. Changed adopted root or nested observations
can block resume: restore the original files or review and start a new conversation.
Refresh does not rewrite a saved session's instruction snapshots. Child explorers
remain read-only and cannot expand the parent's instruction consent in quarantine.

Root preview is limited to 16 KiB. Nested discovery is bounded by the existing
16 KiB/file, 24,000 encoded bytes, 256 locations and 64 nested folders/path limits.
Invalid, unreadable, linked or oversized sources are refused, not silently adopted.
Commands/checks can access arbitrary paths outside mediated discovery and require
separate authorization; instructions do not grant tools or override the operator.

## Explicit skill snapshots

Open Skills, review the path, SHA-256, byte size and full text, then Add to draft.
Add revalidates the hash. The draft contains JSON with the complete selected text,
project, path, hash and size, not an instruction to reread mutable `SKILL.md` later.
Changing the file after Add does not change that draft snapshot. Auxiliary files,
scripts and dependencies remain data and need the existing permissions.

Skill reads allow up to 32 KiB and inspect at most 128 entries per location; the
combined draft, including JSON overhead, is limited to **16 KiB UTF-8**. Add refuses
errors or oversize atomically, preserving the prior draft, without truncation or
LLM summarization. A skill never authorizes commands or checks.

## CLI equivalent

Command review, classifier and isolation selections also apply to newly started
managed Work runs. The Work's declared target paths define its write scope;
project defaults do not broaden that descriptor. Saved conversations and Work
runs keep their original policy on resume. Protected Work currently supports
one local Windows execution repository and named noninteractive checks.

Specify writable paths when starting an implementer session:

```bash
tare agent --root /path/to/project --role implementer \
  --write-path src --write-path docs --instruction "Update the API documentation"
```

`--write-path` is repeatable and only applies to a new implementer session. It
cannot be combined with `--config` or repeated on resume. The CLI does not load
TUI project defaults implicitly; use explicit CLI options or a configuration.
CLI sessions default to read-only. Explicitly choosing `--role implementer`
retains the CLI's existing whole-project `.` write scope when no `--write-path`
is supplied; use the path options to narrow it. Instruction adoption remains separate.

Use the same controls in the installed TUI or, from a source install, through
`tare` in the activated environment. The installed version follows the
normal product release and update process.
