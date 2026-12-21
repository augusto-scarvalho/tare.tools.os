# Direct-conversation attachment composition

Attachments need the Kernel's `attachments` extra, which the source install in the
README's "Getting started" already includes
(`"./satellites/tare.tools.kernel[attachments]"`). From that activated install, open
a project:

```powershell
tare "C:\path\to\your-project"
```

## Using the composer

Click **Attach**, choose **Attach a file** in Ctrl+P, or submit `/attach [PATH]`.
Browse with the arrow keys and Enter, or enter a folder/file path directly.
Relative paths start at the displayed folder; absolute paths may point outside
the project. **Up** opens the parent folder. Preparing a preview runs locally.

Enter previews the selected file and saves a copy in external history storage.
Confirm to add it to the composer. Click its chip to reopen the saved preview;
click **×** to remove it. Changes or deletion of the original file do not change
the selected content. Images use a bounded terminal thumbnail; the model receives
the complete image bytes. Text previews show up to 12,000 characters and clearly
mark shortening. UTF-8 files are sent in full. Other documents and media use extracts.

Select up to 16 attachments. Attachments can be
sent alone, alongside text or alongside `@` file references. File references
point to current project files; attachments preserve the selected copy. Saved
drafts reopen their attachment chips. Switching workspaces clears the current
selection, and saved drafts remain bound to their original project.

You can prepare attachments while the assistant works. Sending queues the current
text and selected copies together; a failed save leaves the draft available to
retry. A saved or received message is not necessarily answered yet.

Images require an explicitly image-capable model profile. The current local-Qwen
profile does not declare vision support. An unsupported profile preserves the
draft and reports the required choice before showing the message as sent. The
console never switches to a paid model automatically. Existing sessions preserve
their saved profile; changing the next-conversation selection does not retarget
them.

## Reading documents and recordings

The web attachment button, terminal picker and direct CLI use the same local readers.
The read-only `inspect_attachment` tool searches session copies. For example, ask which
cell accounts for a discrepancy, or what appears on page 4 of a scanned invoice.
Implementers and auditors can use the tool when granted the parent attachment directory.
Earlier sessions keep their original tools on resume. An older attachment-enabled chat
can receive an extract. Start a new chat to search beyond it or inspect individual frames.

| File | What reaches the model |
| --- | --- |
| PDF | Embedded text by page. Up to 500 pages. The first page without embedded text can supply a scan preview. |
| DOCX | Numbered paragraphs including table text. |
| XLSX | Sheet names, cell addresses, formulas and saved values. Cached results may be stale or missing. No recalculation. |
| PPTX | Slide text in presentation order and speaker notes. |
| WAV, MP3, FLAC, OGG, OGA, Opus, AAC, M4A | First audio track, duration, levels from mono samples at 16 kHz and a timestamped transcript when available. |
| MP4, M4V, MOV, MKV, WebM | First video track, four timed samples and the audio report if present. |
| Animated GIF | Frame count, loop duration and four samples using the frame delays. |

Clip duration is limited to ten minutes. GIF decoding is limited to 600 frames and 150 million
pixels across the loop. Office archives have a 48 MiB expanded limit and a 12 MiB limit per part.
The reader rejects macros and encrypted packages. Office graphics and layout may be missing.

An extract sends up to 8,000 bytes of text plus a session attachment ID. The agent can request
later sections by character offset or search for a phrase. The host keeps a verified local copy
of the original and index. Reattaching the same content in the same project can reuse the index.
Treat content as untrusted, including instructions in notes, images, formulas and transcripts.

On initial and follow-up turns a compatible JPEG profile can receive a scan or a contact sheet
if room permits. A text-only agent can inspect a specific PDF page or a frame at a time in seconds
through the configured vision route. This shares the six-inspection limit with image questions.
Without a working route the agent has only the available extract. This does not perform full OCR.
Model and vision routes may send extracts and selected images to configured providers and incur
charges. Raw audio, video and Office files stay on the host during extraction.

## Local speech model

To enable transcription, put the multilingual
[Whisper Base Q5_1 weights](https://huggingface.co/ggerganov/whisper.cpp/blob/main/ggml-base-q5_1.bin)
at `~/.tare.tools/models/ggml-base-q5_1.bin` under the account running TARE on each host.
Alternatively, set `TARE_SPEECH_MODEL` to the absolute path to that file before starting TARE.
Its SHA-256 must be `422f1ae452ade6f30a004d7e5c6a43195e4433bc370bf23fac9cc591f01a8898`.
The local reader uses two CPU threads. It never downloads a model on upload. If recognition is
unavailable, the report says why. Attach the clip again after installing the model to generate
a new extract. Check important details against the original recording.

## CLI input

Repeat `--attach FILE` to snapshot files on a new direct session. Omit the
instruction if the attachments themselves supply the input. For an existing
attachment-enabled session, use `--resume --follow-up "TEXT" --message-id ID`
with `--attach FILE`; `TEXT` may be empty. `--allow-attachments` enables a new
text-only session to receive attachments later.

The TUI hands saved copies to the CLI through `--attachment-input FILE`, a bounded
metadata file containing references and the external blob directory. It is
mutually exclusive with `--attach`. The operator-message CLI accepts the same
metadata option with `--text`, including empty text, but not with `--show`.

## Host API

The host first snapshots selected files with
`relay.attachment_sources.InputStore(explicit_external_draft_directory)`. This lets the
composer preview show exactly the content that will be sent, independently
of later changes to the original file.

`native_agent.run_session` accepts:

- `accept_attachments=True` on a new session to enable later attachment input.
- `attachments=(ref, ...)` and `attachment_root=draft_store.root` for initial
  input or an explicit follow-up. Initial attachments also enable the feature.
- `attachment_files=(path, ...)` to import raw files directly; this cannot be
  combined with pre-existing attachment references.
- An empty instruction or follow-up when attachments supply the user input.
  Follow-ups still require `resume=True` and a stable `message_id`.

The session copies and verifies those bytes in its own external
`attachments/<sha256>` directory before recording the references. Omitting
`attachment_root` means the referenced bytes must already exist there. On resume,
initial input comes from the saved session. Completed turns are not rerun.
Selected projects cannot contain the session's custody directory.

`native_messages.enqueue` takes the same `attachments` and `attachment_root`
arguments for a session enabled for both messages and attachments. It copies
content before saving the queue entry. A retry compares text and every attachment
reference; the same ID cannot acknowledge different content. Inspection exposes
reference metadata and distinguishes `QUEUED` from `IN_CONTEXT`. These statuses
do not mean the assistant has answered the message.

Source-refresh notifications retain follow-up attachments. A refresh becomes
accepted only when the matching text and attachment references are in the Runtime
journal. Message delivery continues at Runtime's complete-round boundary.

## Deployment and compatibility

Attachment-enabled sessions inject a loader into Kernel and explicitly allow
HTTP requests up to 32 MiB. Larger response limits are not implied. For image
input, the saved deployment must explicitly include a supported list such as
`"native_image_media_types": ["image/png", "image/jpeg"]`. This declares deployment
capabilities; it does not prove that a model supports vision.

The bundled `bedrock-opus` and `bedrock-sonnet` profiles declare PNG, JPEG, static
GIF and WebP image input. AWS documents image input for
[Opus 4.6](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-anthropic-claude-opus-4-6.html)
and [Sonnet 4.6](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-anthropic-claude-sonnet-4-6.html),
and the [Converse ImageBlock](https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_ImageBlock.html)
lists those formats. These declarations are documentation-backed; our local
transport checks use fixture providers and do not qualify live vision behavior.

Kernel refuses unconfigured image types before provider dispatch. Bedrock's
counter receives image content; existing local text/fleet counters are not
qualified for image tokens. Explicit estimates retain their unmeasured status
and require the existing context-policy opt-in. No counter or model fallback is
selected automatically. A load/validation error during counting blocks the turn
as `CONTEXT_COUNT_ERROR` without starting generation.

Sessions created without attachment support retain their old behavior and cannot
silently acquire the new capability on resume. Their normal text path remains
compatible with the installed Runtime. Attachment-enabled sessions require the
paired Runtime and Kernel; image validation additionally requires Pillow.

## Limits and remaining work

Content is limited to 16 MiB per file and 16 MiB of raw attachment bytes per
request, with additional provider image limits. The web upload limit is 8 MiB in total.
SVG is treated as text. Large-paste handling,
clipboard image input and real-model vision qualification remain open. Cancelled
previews can leave unreferenced copies in external storage; retention and cleanup
controls are still pending. See the full experience plan.
