# Private web console

Open a project from a phone or another computer signed in with the host's Tailscale account. The host runs the agent, uses its own provider credentials and holds the same history as F1. Leave it awake with the web command running. Closing a browser tab leaves the turn running.

## Start on the host

Use a trusted single-user machine with Tailscale running, MagicDNS and HTTPS enabled. Check that port 443 has no existing Serve or Funnel route. Substitute the local project folders you want to offer.

```text
tailscale serve status
tare web --project "/path/to/project" --project "/path/to/another"
```

In another terminal on the same host, run the command printed at startup. For the default port it is

```text
tailscale serve --bg --https=443 http://127.0.0.1:8791
```

Open the printed HTTPS URL from a device on the same tailnet. Use the browser's Install or Add to Home Screen action if available. The web process runs in the foreground. Serve's background configuration survives a reboot, so arrange to restart the process at login if needed. To retire this route, run `tailscale serve --https=443 off` before stopping the process. Leave unrelated routes alone.

## Choose a project

Use the project button in the sidebar. Pick a recent project, star it to keep it in Favorites or browse a
shared folder. Selecting a folder shows its children. **Open here** switches the workspace. **New folder**
creates one empty directory. **New conversation** stays in the selected project.

`--project` shares one existing project. Repeat `--workspace` to also allow browsing, creating and opening
folders below a directory. For example, `tare web --project C:/projects/app --workspace C:/projects`.
A drive such as `C:/` can be a browsing root. This grants much wider access to personal data, so share the
smallest useful directory. Drive roots, the user's home and parents of the history store cannot be selected
as projects. The picker skips linked paths and known credential directories. Recent and favorite entries
never grant access on their own.

## Switch computers

Run the console and Serve on each participating computer. Add a short MagicDNS name with `--node`
on the host you open first. For example, `tare web --project . --node workstation --node studio:8443`.
If port 443 already serves another app, use `--https-port 8443` on the destination and its printed
Serve command. Check the port is unused first. Remove only that route with `tailscale serve --https=8443 off`.

Open the project picker and select the computer name. **Refresh** checks the named computers on your
account. Only a verified TARE endpoint can open a new tab. Projects, credentials and history stay on
their respective machines. Your original tab keeps its draft. Each link uses the destination's own
HTTPS identity check. Switching tabs does not transfer a chat.

## Move a chat

Both computers need to be online, running the updated Web console and listing each other
with `--node`. Open the project on both first. The receiving computer needs a clean
checkout at the same Git commit with the same origin (or no origin on either side).
Its shared workspace must allow an adjacent `_worktrees` directory.

1. Finish the current turn and clear any draft. Open the conversations sidebar and choose
   **Move this chat to another computer**.
2. Select the computer and checkout. Review the destination, file changes and recent chat.
   Select each new file you need. A file referenced by the last request must be available.
3. Choose **Move chat**. The destination opens a separate detached Git worktree. Continue
   there or open the received project in F1. Your next message starts a local session using
   that computer's model, permissions and limits. The move itself makes no model call.

The preview covers up to 12 recent messages (8 KiB of text), recorded check outcomes,
tracked working files and deletions. Staging choices and branches stay local. New files
are opt-in, including staged additions. The limit is 128 changed files and 5 MiB of selected
file data. Ignored files, attachments, tool logs, stored credentials and approvals stay
behind. Inspect the text and changes for sensitive content before sending. Detection of
credential names and common token formats cannot catch every secret. Reattach inputs,
install dependencies and rerun relevant checks on the destination as needed.

Only completed, single-project assistant chats qualify. Use ordinary files in repositories
without submodules, symlinks or custom Git filters. The source keeps its working files and
a read-only conversation. If connectivity drops, reopen the source. Use **Continue on**
when shown, otherwise retry the same move. A prepared worktree may remain after an
interruption. Leave it intact while retrying. The destination can open the chat only after
the source releases it. A lost acknowledgement cannot create a second chat.

## Protect a chat

Open Web on all three computers. Each must list both others under **Computers**. Use the
[same Git setup and limits as a move](#move-a-chat). Leave the Web services running.

1. In the sidebar of a finished chat, choose **Protect this chat**. Pick the standby, its
   clean checkout and a third computer to confirm outages.
2. Review the preview and select the new files to include. **Enable protection** authorizes
   future copies of recent messages, checks, tracked changes and those selected paths after
   confirmed turns. Other new files stay local. Check for sensitive content before enabling.
3. Check **Last copy** and the excluded file count. The standby must be online to send another
   message in Web or F1. Use **Stop protection** with both computers online to retire an
   unused copy before changing the Git base, file selection or destination.

If the original goes down, a previously connected browser can open another verified computer.
A draft stays in its tab. Use the offered link to open a separate tab. On the standby, see
**Recovery copies**. After [independent confirmation](CONVERSATION_RESILIENCE.md) the recovered
chat opens in a separate worktree. Send a message to start locally. Enable protection again
there if needed. If recovery is paused, reconnect the original and check the last action and
its receipts before retrying. An unprotected chat stays on its original computer.

## Work across devices

- Choose a project, then a recent conversation or **New conversation**. The model and reasoning controls apply to new conversations only. Attach up to eight supported files totaling 8 MiB with **+** and include a message.
- Reopen an existing conversation to see its history without starting a model. Send a follow-up or use **Resume** to continue an interrupted session without a new message. Use **Stop** to request cancellation. Earlier changes can remain.
- Read the plan, paths and checks before granting one-time approval. Use **Review** after a turn for recorded file edits and checks. Missing evidence does not imply success. Notifications are opt-in while the page stays connected. Browser drafts live only in the tab.
- Use the terminal for slash commands, unfinished terminal drafts, sessions with an unrestricted terminal, multi-project sessions and non-chat workflows. A desktop GUI check, a request to leave the sandbox or blanket command access cannot be granted here. Decline or stop and review locally.
- One web turn runs per project. Switch devices by reopening the conversation. Open a running Web chat in F1 to follow its reply without losing what you type while waiting.

### Continue a chat on the same computer

Open the same project and conversation on the computer that started it. **Running on host**
means another process still holds the conversation or session. The visible tab checks for the
answer. You can type while you wait. Handle approvals and cancellation where the turn started.

If the agent finished but the interface closed before saving the answer, Web can show the
verified reply. Opening the chat starts no model and changes no history. The next accepted
message or **Resume** saves the recovered reply first. Reopening in F1 also saves it.
**Unconfirmed** means the result could not be verified. Check the session in F1 on that host
before continuing. A saved terminal draft stays in the terminal.

The original computer and its storage must be available. See the
[continuity plan](CONVERSATION_RESILIENCE.md) for the boundaries of this release.

## Review files in a chat

When a reply names a media file in the open project, tap its path or thumbnail to enlarge an image
or use the browser player in the message. Previews read the current file from the project host.
Use a relative path like `assets/scene.mp4` or an absolute path inside the project. Quote paths with
spaces or use a Markdown link. Each reply can show up to eight distinct files. Images (PNG, JPEG,
GIF and WebP) are limited to 32 MiB each. Playback of MP4, M4V, MOV, WebM, MP3, M4A, WAV, FLAC,
OGG, OGA and Opus depends on browser codec support. External URLs and files outside the project
are not fetched. Previews do not send media to a model.
If a file is still being created, tap **Retry** or its path once it is ready. Only that preview
reloads, so other clips keep playing.

**+** sends a snapshot. Use UTF-8 text (including CSV, Markdown and source code) or still PNG, JPEG,
WebP and GIF images up to 16 million pixels each. SVG is read as text. For a model without image input,
TARE tries a vision route to describe the images. If no route succeeds, the model receives a notice.

You can also attach a PDF, DOCX, XLSX, PPTX, recording, video or animated GIF. Choose up to eight
files totalling 8 MiB. The host reads text, spreadsheet formulas and saved results, and slide notes.
Try “Which cell supports that total?” or “What changed at 00:12 in the recording?”

Speech transcription needs the [local speech model](NATIVE_ATTACHMENTS.md#local-speech-model)
on the selected computer. The host keeps the originals. Your selected model receives extracts
and may receive a scan preview or sampled frames. Focused page or frame questions use the
configured vision route. These routes can be remote. Samples may miss quick events and an
automatic transcript can mishear names or numbers.

Use **Files** to browse the current project. Expand folders on desktop or navigate one level at a time
on a phone. **Changes** shows visible Git changes since HEAD. **Diff** compares the selected file.
**Review** in the chat has a different scope, the edits and checks recorded for the last turn.
Previews are read-only and bounded to 256 KiB. Known credential paths, links and internal storage are
excluded. Other files can still contain secrets. Only open projects you trust.

**Add to chat** adds a project-relative reference to the draft. The agent can read the current file
with its tools. Choose up to 16 files. Remove a reference with its × button. For a snapshot from the
device running the browser, use the attachment button instead.

## Access and custody

Use [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve) on a dedicated HTTPS origin. The loopback listener trusts Serve's identity header. Local programs can forge proxy headers, so use a trusted host. A device allowed to act as the same user can read conversation content and launch work with the host's project permissions. Keep the tailnet access policy narrow. Tagged devices without a user identity and other accounts are denied. Never expose the backend through Funnel, a LAN listener or another proxy.

Each `--project` identifies one workspace. Project permissions, existing grants, provider routing, usage limits and charges still apply. The browser cannot supply a host path, shell command line, provider credential or permission policy to the launcher. Messages and attachments use native storage. The service worker does not cache conversations or provide offline execution.
