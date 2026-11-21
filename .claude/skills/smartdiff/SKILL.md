---
name: smartdiff
description: Render this session's changes (git or Perforce), or only the agent's own edits read from its session record, as a self-contained HTML diff review with per-file intent notes. Unreal Blueprint assets get a semantic diff of graphs, nodes, wires, variables and defaults. Use when asked to review, export, or show the session diff.
---

# smartdiff — session diff review, Blueprints included

One self-contained HTML page per change set: split or unified view,
intraline highlights, per-file intent notes, Rider-style dark palette
(green added, blue modified, grey removed). Unreal Blueprints, which a
text diff calls "binary", get a semantic diff. Python stdlib only. No
network requests.

## Procedure

`<work>` is a scratch folder outside the repo (or ignored by it), so
`git add -N .` doesn't pick up outputs.

```
- [ ] 1. Diff captured to <work>/session.diff
- [ ] 2. Blueprints exported (only if the change set touches .uasset)
- [ ] 3. Notes written to <work>/notes.json
- [ ] 4. Rendered
- [ ] 5. Reported path and totals
```

1. **Capture the diff** into `<work>/session.diff`:
   - Git, on a copy of the index so yours isn't touched (`<work>` absolute):
     `cp "$(git rev-parse --git-path index)" <work>/idx && GIT_INDEX_FILE=<work>/idx git add -N . && GIT_INDEX_FILE=<work>/idx git diff HEAD -U5 --no-color --no-ext-diff --src-prefix=a/ --dst-prefix=b/ > <work>/session.diff`
     A repo with no commit has no `HEAD`. Commit once first.
   - Perforce, all opened files: `p4 diff -du5 > <work>/session.diff`
   - Perforce, one changelist:
     `p4 -F %depotFile% opened -c <CL> | p4 -x - diff -du5 > <work>/session.diff`
   - Files opened for add aren't in `p4 diff` output. Append each with
     `git diff --no-index -U5 /dev/null <localPath> >> <work>/session.diff`
   - Perforce, a shelved changelist:
     `p4 describe -S -du5 <CL> > <work>/session.diff`

2. **Export Blueprints** when any `.uasset` changed:
   `python <this skill dir>/scripts/bp_prepare.py --project <Game.uproject> --out <work>/bp --run`
   Add `--p4` (and `-c <CL>`) for Perforce, and `--shelved` for a
   shelved CL (automatic when the CL has nothing opened). `--run` is
   Windows-only. Elsewhere, run the command the script prints. It lists
   changed assets, pulls each old revision (git `HEAD`, smudging Git LFS
   pointers, p4 `#have`, or the revision a shelf was based on), then runs `scripts/bp_export.py` in a headless
   `UnrealEditor-Cmd` to dump both revisions as T3D text. Expect 30 to 90
   seconds. It needs the engine the `.uproject` names (launcher install,
   or pass `--editor`) and a C++ project's editor binaries built. Read
   `<work>/bp/export.log` when an asset isn't compared.
   - The old revision (and a shelved new one) is staged under
     `Content/__SmartDiffOld/` while it loads (the engine won't load a
     package outside a content root), then removed. Close the editor
     first so it doesn't pick up the staged copy. If the run is killed,
     delete that folder.
   - Don't text-diff the T3D exports yourself. They're megabytes of
     path noise. Step 4's `--blueprints` reads them.
   - Levels (`.umap`) are skipped. Materials, Sound Cues and other graph
     assets get a graph diff. Other types show their class name.

3. **Write `<work>/notes.json`**: a `_summary` of what the change set
   does and why (2 to 3 sentences), then one or two sentences per file on
   intent, keyed by file name or path suffix. Say why, not what. Skip
   obvious files.

4. **Render**:
   `python <this skill dir>/scripts/diffview.py <work>/session.diff --notes <work>/notes.json --title "<short change-set title>" -o <work>/session-diff.html`
   Add `--blueprints <work>/bp` when step 2 ran, and
   `--review <report>` to show smartreview's findings on their lines.

5. **Report** the output path and the totals the script prints, assets
   not compared included. Don't open the file unless asked.

## Agent-only mode

Use this when the tree mixes the agent's edits with other changes, or
for one message's work. It rebuilds each change from the session record
(the file before each edit plus the patch the tool applied), never from
live files, and finds the running session itself:

`python <this skill dir>/scripts/trail.py --messages 1 --out <work>/trail`

`--messages N` covers the last N human messages before the newest,
`--whole-session` all of them. Each file shows once, as its final
diff, so render one page for the range, never one per prompt. Add
`--notes` and `--review` as above. Exit 2 means
partial: a shell command ran, some evidence didn't check out, or a file
changed between two agent edits. The page marks that file. Say so when
reporting. Scope flags, evidence and outputs:
`references/trail.md`.

When the report's `assets` is above 0, an MCP tool (Aethyr) saved
Unreal assets in the range. Add `--export-assets` for their Blueprint
diff, and close the editor first, as in step 2.

## What the Blueprint diff shows

Nodes match by `NodeGuid`. A pasted node pairs with the one it
replaced. With reroutes collapsed, only a changed endpoint is a new
wire. Per graph it lists node and wire (`Node.pin → Node.pin`) changes,
pin defaults and properties, with values on added or removed items.
Moves, new routes and pastes collapse to counts. Above the
graphs: variables (matched by `VarGuid`, so a rename reads as a rename),
components and other subobjects, Blueprint settings, class defaults.
Compiler-generated graphs are filtered out.

Each graph is drawn at the saved node positions: added green, removed a
dashed red ghost, changed blue, moved dotted grey (hover for its old
place), a new route dotted. Box sizes are estimates. Big graphs open
on the change. Drag to pan, scroll to zoom. **Before** and **After**
show either side alone.

## The page

`j` and `k` step through files, `n` and `p` through review comments,
`v` switches split and unified, `b`, `f` or the chevron hides the file
list, `e` and `c` expand and collapse every file, `a` expands every run
of omitted lines. Expanding needs whole
files: trail mode has them, and `diffview.py --git-context <repo>` reads
them from git. Theme defaults to dark. Choices persist per browser.

## Family fit and tiering

`smartdiff` is an **optional** companion seat, like `smartreview`, outside
the tiering loop. It pairs with `smartreview` (render, then review) and
`smartwiki` (the same change for a non-engineer audience).

Tiering (see `smartroute`): run inline when the change set fits one
context. Capture, export and render are free scripts. The notes are the
judgment step and fit **Mid**, or the seat that wrote the change.

## Changelog

the repo's commit log (source repo only, so a path and not a
link) — kept out of the shipped plugin to keep this body lean.
