# Agent-only mode (`scripts/trail.py`)

`trail.py` exports only the agent's own edits, read from the session
record. It never reads live files, so a change made before the agent's
first edit to a file, or after its last, can't leak in. One made between
two agent edits can, and the run names it (see Partial results).

## Scope

The boundary is the newest human message, usually the export request.
In another session's record, read with `--session`, there's no export
request, so the boundary is the end of the record and the newest message
counts too. Messages are counted as human messages only. Tool results, subagent
prompts, harness reminders, settings commands like `/model` and your own
`!` shell commands don't count. A command that starts work, like
`/goal`, does.

| Flag | Covers |
| --- | --- |
| `--messages 1` (default) | the work done in answer to the message before the boundary |
| `--messages N` | the last N messages before the boundary |
| `--whole-session` | every message before the boundary |
| `--request-id <id>` | moves the boundary to an earlier message |
| `--list-messages` | prints the last 30 human messages with their ids |

## Which session

With no `--session`, it reads the session running it.

- **Copilot CLI**: the folder `~/.copilot/session-state/<id>` named by
  `COPILOT_AGENT_SESSION_ID`.
- **Claude Code**: the transcript named by `CLAUDE_CODE_SESSION_ID`
  under `~/.claude/projects/`, or under `CLAUDE_CONFIG_DIR` when set.
  Subagent transcripts beside it are read too, so a subagent's edits
  count toward the message that started it.
- A harness started inside the other inherits both ids. The most
  recently written transcript wins (the parent waits on a tool call).

Pass `--session <folder or .jsonl>` to read any other session. It counts
as another session unless its id is the one in the environment.

## Evidence

Each change is rebuilt from the pre-edit file plus the recorded patch.
Every removed and context line is checked against that before-image.
A mismatch is refused, never guessed at.

- **Copilot CLI**: before-images come from `rewind-file-snapshots`,
  hash-checked. Patches come from the `apply_patch`, `edit` and `create`
  results. Which tool runs depends on the model.
- **Claude Code**: before-images come from each Edit or Write result's
  `originalFile`, then the previous edit in the chain, then the newer of
  the agent's own last edit to that file anywhere in the session and
  the `file-history` backups. Each Edit is replayed from its recorded
  old and new strings, which keep tabs that `structuredPatch` writes as
  spaces. `structuredPatch` is the fallback.
- **Unreal assets an MCP tool saved** (Claude Code): Aethyr lists every
  package a call saved as `saved_packages` in the tool's result, with the
  SHA-1 and blob path of the file before and after. Both sides are copied
  from those blobs into `<output>/bp`, and each one is checked against its
  hash first. Only blobs in the project's `Saved/Aethyr/Changes/blobs` are
  read. A blob that's missing (pruned after 7 days), sits anywhere else or
  doesn't match is refused, and so is a package whose entry names no file.
  The range rule is the same as for files, the first save's
  before-image against the last save's after-image.

Each file is one comparison for the whole range: the file before the
first agent edit against the file after the last, however many messages
touched it. The page shows where the work ended up, never one diff per
prompt. A file that ends where it started is dropped.

## Partial results

The run exits 2 and lists a warning per gap when the record can't prove
a change:

- a shell command ran, even one that failed, so command-driven edits
  may be missing
- an MCP tool whose name says it writes, and whose input names a file,
  left no record of what it changed (Claude Code)
- a patch didn't match its before-image, a before-image is missing, or
  an edit record has the wrong shape
- a tool edited files with no supported evidence
- the person changed the agent's proposed edit before accepting it
- the file changed between two agent edits (a hand edit, a formatter).
  That change is inside the file's comparison, so check it by hand
- an asset's blob is missing, sits outside the blob store or fails its
  hash check, its entry names no file, or it was saved between two agent
  saves
- the headless editor didn't start, or was still running after 20
  minutes and was stopped

The page shows what was proved, and it marks each file that changed
between two agent edits with a banner. Treat the rest as unreviewed.
Exit 1 means no export, with the cause on stderr.

## Output

One timestamped folder under `--out`, by default `Saved/smartdiff/` in an
Unreal project and the system temp folder elsewhere:

- `<name>-before.<ext>` and `<name>-after.<ext>` for every change
- `agent-only.diff`, `comparisons.json` and its warnings
- `prompts.md` (the human messages in scope) and `transcript.md`
  (replies and tool calls, private reasoning left out)
- `index.html`, the same page `diffview.py` renders
- `bp/`, when an MCP tool saved Unreal assets: `manifest.json`, both
  sides of each asset, and what `bp_read.py` read from them, which puts
  the Blueprint diff on the page with no editor. A revision it can't
  read is a warning, and the run exits 2. `--reader editor` leaves the
  assets for `bp_export.py` instead, and `--export-assets` then runs it
  in a headless editor (Windows, 30 to 90 seconds, as in step 2 of the
  main procedure). Without `--export-assets` the page lists them as
  binary files. `--project` names the `.uproject` when it can't be found
  from the working folder or the files, and `--editor` names
  `UnrealEditor-Cmd.exe`. When the project was found only from a file a
  tool named, `--export-assets` warns before it starts the editor, since
  the export writes into and clears that project's `Content/__SmartDiffOld`.
  Levels are listed but not read

The page lists source files only and names what it left out.
`--all-files` adds docs and data.
`--notes` takes the same JSON as the main procedure, and `--review`
the same smartreview report, shown as comments on their lines. `--no-open` skips
opening the browser and `--no-html` skips the page.
