# Conversation continuity

The phone is a client. The project computer owns the working files, agent process and local
receipts. Being able to open another computer in the picker says nothing about whether it
has a current copy of that work. Each stage below has a separate release gate.

## 1. One computer, two interfaces — available

[Web and F1](WEB.md#continue-a-chat-on-the-same-computer) use the same conversation record and
agent receipts. Keep the existing host storage. No extra daemon, port or copy of the history
is needed. A browser can disconnect while the Web host runs. A process or machine crash
can still interrupt execution.

- Follow the outstanding request across draft saves and unsuccessful checks. Keep the prompt
  editable while another writer holds the turn. Stop and approval stay with the original driver.
- Show a saved answer only for the matching project, session and invocation. Web accepts the
  latest completed invocation in a supported single-project chat. A recovered answer can report
  failure. It proves neither delivery nor approval.
- Recheck on write. The conversation revision and writer lock protect the next checkpoint.
  Missing or conflicting evidence leaves the turn pending. Never infer completion from silence.

**Release test.** Start in the terminal, open on a phone, type while busy and send once the
answer arrives. Reopen in F1. Lose the final UI checkpoint, restart Web, then repeat the
follow-up request with the same ID. Require one answer and one provider call per test turn.
Also test a corrupt outcome, a newer invocation, a live writer and an unsent draft.

## 2. Move a chat deliberately — available

Use [Move this chat](WEB.md#move-a-chat) in the conversation sidebar. The project must be
available on both computers. Each side checks the other's configured HTTPS endpoint. A short-lived
offer lets the recipient fetch only the selected transfer. The browser does not carry the bundle.

1. Finish the turn at a confirmed boundary. Freeze writes on the source and record a
   transfer ID. An unresolved external effect blocks the move.
2. Match the repository and base commit. Stage the bounded conversation context, check results,
   tracked changes and explicitly included new files in an isolated destination worktree. Keep
   credentials, approvals, private machine state and excluded files on the source. Flag
   attachments and remind the user to check dependencies. Validate paths, case collisions,
   sizes and content hashes.
3. Rebuild a local session with the destination's permissions, model availability and budgets.
   Enable it only after the source records its release. Leave a read-only pointer on the source.
   Retrying the same transfer must give the same outcome. If acknowledgement is lost, check
   ownership before enabling either side.

**Release test.** Move an unfinished dashboard between Windows and Linux in both directions.
Require the same patch and checks, including a new asset. Disconnect at each step. Reject a
dirty target, mismatched base, missing input or conflicting filename without overwriting work.
A move needs both computers. It cannot rescue an offline source retroactively.

## 3. Survive a host outage — planned

Deliver access separately from execution. First let the phone open another verified Web host
when the preferred host is down. Preserve per-host identity checks. A single stable address
needs an independently available routing mechanism. Keep the individual links as a fallback.

For explicitly enabled projects, replicate verified checkpoints before a failure. Show the
latest replicated time and any work that may be missing. Only resume from an acknowledged
checkpoint with a matching workspace. Replicas remain read-only until an independent authority
can grant exclusive ownership and prevent the previous owner from acting. Two disconnected
computers and a timeout cannot establish that guarantee.

**Release test.** Isolate the owner during a file edit, model request and publication. Restore
both sides in different orders. Require at most one authorized executor, no duplicated charges
or publications and a visible hold for every uncertain effect. Reconcile external receipts
before retrying. If an operation cannot enforce ownership or confirm its result, pause it for
review. Never promise recovery of unsaved tokens, processes or changes beyond the checkpoint.

## Design references

[Codex handoff](https://learn.chatgpt.com/docs/remote-connections) informed explicit transfer.
[OpenCode Web](https://opencode.ai/docs/cli/web/) and
[Antigravity Remote Control](https://antigravity.google/docs/remote-control/?tab=cli) informed
the separation of client and host. [Claude Code self-hosted environments](https://code.claude.com/docs/en/self-hosted-environments)
informed the distinction between a durable session and a replaceable executor.
