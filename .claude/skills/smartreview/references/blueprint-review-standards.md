# Blueprint review standards

The checklist for a Blueprint asset in an Unreal change set. The C++ doc's
Unreal procedure sends every `.uasset` here, so a review never has to guess
which checklist applies:

- A C++ file (`.h`, `.cpp` and the rest) takes `cpp-review-standards.md`,
  every row.
- An asset takes this doc. None of the C++ rows apply to it, and none of
  these apply to a C++ file.
- A level (`.umap`) isn't read yet. It goes under Ambiguous as not reviewed.

These rows count toward the driver's one `Checklist:` tally, once per asset.

## Contents

- Before the first row
- Citing a finding
- Checklist
- What the evidence can't show
- A review reads, and builds nothing
- MCP tools from the workspace root
- Report

## Before the first row

1. **Run the context pack.** From the project folder, outside the folder
   it writes to:
   - A Perforce changelist:
     `python <this skill dir>/scripts/ue_context.py --out <work>/ctx --p4 -c <CL>`.
     It reads the shelf when nothing in the changelist is opened here, so a
     pending changelist from another workspace works too. `--shelved` reads
     the shelf even when files are opened.
   - Git, the working tree against `HEAD`: leave out `--p4 -c <CL>`.

   It writes `<work>/ctx/context.md`, which you read first. It holds the
   engine version, the `.uproject` and `.uplugin` files, each changed
   module's `Build.cs`, the `[CoreRedirects]`, the changed C++ functions
   with their callers, and the checklist each file takes. For every changed
   asset it runs smartdiff with no editor and no manual export, and writes
   the semantic diff two ways: `bp-evidence.json`, every change named by
   graph and node, and `review.html`, the page to read it on.
2. **Check the base.** Each asset's `Base` and `Current` name the two
   revisions compared. A shelf compares the revision it was shelved against
   with the shelved file. An opened file compares `#have` with the
   workspace file. A `needs resolve` gap means the base isn't the one the
   change was made against. Say so, and list the asset under Ambiguous.
3. **Read the gaps.** An asset the pack didn't compare, a level, and an
   asset class with no reader are not reviewed. Each goes under Ambiguous
   with the reason the pack gives, and counts in the report's
   `not reviewed`.

## Citing a finding

An asset has no lines. Cite where the evidence puts the change:

```
<asset path> · <graph> · <node>
```

- `<node>` is the node's object name from `bp-evidence.json`
  (`K2Node_CallFunction_3`). Each change there also carries its NodeGuid
  and its title as the editor shows it. Add the title after the citation
  when it helps a reader find the node.
- A variable, a component or a default has no node. Cite its section and
  name: `<asset> · Variables · Health`, `<asset> · Class defaults ·
  bReplicates`.
- A wire cites the node it runs into, and names both ends in the text
  (`K2Node_Event_0.then → K2Node_IfThenElse_0.execute`).

smartdiff's `--review` reads these rows and shows each one on its asset,
with its graph and node.

**Say whether you saw it.** End each finding's text with `(observed)` or
`(not verified: <why>)`.

- **Observed** means the evidence shows it: a node, wire, pin or default
  that differs between the two revisions read from their files.
- **Not verified** is a concern the files can't settle. What another asset
  does with a changed event at runtime, a value a level overrides, or
  whether the Blueprint still compiles are examples.

A BREAKING row is always observed and names the path that triggers it,
the driver's reproduce-before-you-file rule. A concern you couldn't verify
goes under Ambiguous.

## Checklist

Mark each row PASS, FAIL or N/A for each asset. N/A is for a row whose
thing the asset doesn't have (no replicated variables, no latent nodes).
The last column is where a FAIL goes.

| # | Look for | A FAIL files as |
|---|---|---|
| BP1 | **Control flow.** An exec wire added, removed or moved to another node. A Branch whose condition changed. A Sequence whose outputs were reordered. A function that lost a Return path. | BREAKING when a path a player hits stops running or runs twice. PRACTICE otherwise. |
| BP2 | **Data flow.** A data pin wired to a different source. A pin's typed-in default that changed. A pin that was wired and isn't any more, so it reads its default with no warning. | BREAKING when a wrong value reaches gameplay, networking or a save. PRACTICE otherwise. |
| BP3 | **Disconnected and disabled nodes.** A node with nothing wired into its exec pin, which never runs. A node set to Disabled, or to Development Only, which is gone from a Shipping build. | BREAKING when shipped behavior depends on a Development Only node. PRACTICE otherwise. |
| BP4 | **Defaults.** A changed default on a variable, a component or the class defaults. A replicated, `SaveGame` or config value first. Compare against the base revision, never against what looks reasonable. A better default is still a behavior change. | BREAKING when it breaks saved data or desyncs clients. PRACTICE when the change set doesn't say it's intended. |
| BP5 | **Latent and delegate behavior.** Delay, a Timeline, an async load or a Move To that outlives its actor, or fires again before it finishes. A Bind or Assign with no matching Unbind. A bound custom event renamed or deleted. | BREAKING on a crash, a double fire or a lost callback on a reachable path. PRACTICE otherwise. |
| BP6 | **Replication and authority.** A variable whose replication changed (`PropertyFlags`, `RepNotifyFunc`, `ReplicationCondition`). Gameplay state changed without a Has Authority check. A Run on Server event that trusts what the client sent. A Multicast called from a client. | BREAKING for a desync or a server event a client can abuse. PRACTICE otherwise. |
| BP7 | **Hard asset references.** A hard object or class variable or pin that points at a heavy asset, like a level, a large mesh or sound bank, or another Blueprint with its own chain. A Cast to a Blueprint class, which is a hard reference too. They all load with this asset. | PRACTICE. BREAKING only when it makes a load cycle, or breaks a memory budget the project states. |
| BP8 | **Renamed or removed bindings.** A variable, function, event, event dispatcher or input action renamed or removed while something still names it. `context.md` lists each one with what still names it: C++ that finds it by string (`FindFunction`, `BindUFunction`), other assets' name tables, an input mapping, an animation notify. A rename with no `[CoreRedirects]` entry breaks every saved reference to it. | BREAKING when a caller still names it and no redirect covers it. The call fails at runtime, often silently. |
| BP9 | **Tick and per-frame cost.** Tick switched on (`bCanEverTick`, `bStartWithTickEnabled`). Work on Event Tick that an event could drive. Get All Actors Of Class, or a loop over a large array, every frame. | PRACTICE. |
| BP10 | **Casts and validity.** A Cast whose failure pin is unwired where the object can be another class. An object used without Is Valid after a Delay or another latent node, when it may have been destroyed. | BREAKING when reading None changes gameplay or save state on a reachable path. PRACTICE otherwise. |
| BP11 | **Construction Script.** Spawning, a heavy loop or a load in the Construction Script. It runs in the editor every time the actor moves, as well as at spawn. | PRACTICE. |

Sweep BP1, BP2, BP5, BP6, BP8 and BP10 in the breaking hunt, before the
rest. They're where a Blueprint change ships broken.

## What the evidence can't show

- **Levels.** smartdiff doesn't read a `.umap`, so a Level Blueprint and
  the overrides on placed instances aren't seen.
- **Overrides elsewhere.** A child Blueprint or a placed instance can
  override a default this asset changed.
- **Runtime order.** When two latent paths race, the files show both
  paths, not which one finishes first.
- **Compile status.** Reading the files doesn't compile the Blueprint.
  Report it as not checked.

Each of these is `(not verified: ...)`, never a PASS.

## A review reads, and builds nothing

A review reads files. By default it doesn't build, compile, cook, sync,
resolve, start the editor, or save or resave an asset.

- `ue_context.py`, `bp_prepare.py` and `bp_read.py` read files and run
  only p4 and git commands that read. `ue_context.py` refuses any other
  verb of its own before it starts, and writes only under its `--out`
  folder, which can't be inside the project. For a Blueprint,
  `bp_prepare.py` also runs `p4 print -o` into that folder, and
  `git lfs smudge` on an LFS pointer, which can fetch the object into
  the repo's LFS cache.
- `bp_prepare.py --reader editor --run` starts a headless editor and
  stages files under `Content/__SmartDiffOld/`. It isn't part of a
  read-only review. Use it only when the user asks for it, and say in the
  report that it ran.
- The report's `Build:` line says what was checked. It reads
  `Build: not run` unless a build ran in this review, and then it names
  the command and its result. A clean diff doesn't mean it compiles.
- A defect a compiler would catch, with no build run, reads "won't
  compile (not built)". The C++ doc's § Severity map rule 1 still holds.

## MCP tools from the workspace root

An MCP server that talks to a running editor, like Aethyr, can answer what
the files can't: a node's live state, or who calls a function across the
whole project. A review has to be able to reach it from the folder it
runs in.

Aethyr's `aethyr-mcp setup` writes an `aethyr` entry into the project's
`.mcp.json`, with a command relative to the project.
<!-- claim:aethyr-mcp-setup-scope-1203 --> A harness reads
`.mcp.json` from the folder it starts in. A review started from a
workspace root above the project doesn't see that file, so Aethyr isn't
there. Any one of these fixes it:

- **Start the review in the project folder**, where `.mcp.json` is.
- **Install it for your user.** `aethyr-mcp setup --user-scope` writes
  the user-level configs instead, so every folder sees it.
- **Add it to the workspace root.** `aethyr-mcp config --client=<client>`
  prints an entry with the paths it found. Put it in the root's
  `.mcp.json`, and set `AETHYR_PROJECT` in its `env` block to the
  `.uproject`. The server otherwise picks the project from the folder it
  starts in, which is the root.
- <!-- claim:copilot-cli-mcp-sources-1203 -->
  **Copilot CLI, one session:** `copilot --additional-mcp-config @<file>`
  adds the entry without changing any config. Copilot also reads a
  workspace's `.github/mcp.json`, and `copilot mcp list` shows what it
  found. `copilot skill list`, run in the workspace, should list
  smartreview under Project skills.
- <!-- claim:cc-mcp-project-approval-1203 -->
  **Claude Code:** the client name is `claude-code`. A project's
  `.mcp.json` server waits for one approval, given in an interactive
  `claude` session. Until then `claude mcp list` shows it as pending.

In a review, use the server's read tools only. A tool that compiles,
saves or changes an asset breaks the rule above.

## Report

The driver's template, with the C++ doc's Unreal lines, plus:

- `Build: not run`, or the command that ran and its result.
- `Blueprint assets: <n> reviewed, <n> not reviewed`, and under Ambiguous
  each one not reviewed with its reason.
- Each asset finding cited as above, ending `(observed)` or
  `(not verified: <why>)`.

```
BREAKING — blocks the merge
  - Content/Doors/BP_Door.uasset · EventGraph · K2Node_CallFunction_3 — replication — OpenDoor now runs on every client, so a client opens the door for everyone (observed) → proposed
PRACTICE
  - Content/Doors/BP_Door.uasset · Variables · OpenSpeed — default 1.0 → 2.5 with no note in the change (observed) → proposed
```
