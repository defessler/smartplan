# smartplan §B deep reference — Copilot CLI economics & standing levers

> Facts verified 2026-07-06, last re-swept 2026-12-03. Re-check trigger
> 2026-12-14: Copilot retires Fable 5, Haiku 4.5 (kept on individual
> annual plans), Gemini 3.8 Flash, Gemini 4 Argon, Grok 4.6 and Kimi K3
> (changelog 2026-11-13), then MAI-Code-1.1-Flash on 2026-12-18. The
> 2026-11-16 retirements (Opus 4.8, Opus 5, GPT-5.6 Terra) and Opus 4.8
> fast's on 2026-11-30 have landed. GPT-6.1 Terra (1 / 5, every paid plan) is the same-family step
> on plain Pro, where 6.1 Sol isn't included.

Load this only on Copilot CLI — for dispatch mechanics beyond flow.md §B's
summary, budget decisions, fan-out sizing, or repo setup.

## Contents

- The five levers (most reliable first)
- AI-credit economics (billing changed 2026-06-01)
- Context tiers (docs, 2026-09-15)
- Per-seat model control isn't guaranteed here (checked 2026-08-05)
- Dispatch engine — task tool vs /fleet (updated 2026-07-09)
- Command naming — plugin sp, executor hidden (why it's set up this way)
- Marketplace install vs project-local — they don't merge
- Standing levers (set once, help every session)
- Testing against Copilot cheaply (the probe-cost playbook, 2026-07-12)
- Running real UE5 work cheaply on Copilot (not just probing, 2026-07-12)

## The five levers (most reliable first)

| # | Lever | How |
| --- | --- | --- |
| 1 | Cheap default | `/fleet` subagents use a low-cost model by default — native. |
| 2 | Agent frontmatter | `model:` on the seven shipped `.github/agents/` profiles — slug form (`claude-opus-5` / family alias `opus`), or a display name since 1.0.24 (untested for a model the build doesn't list). Since v1.0.83 an ordered `models:` list takes the first plan-reachable model. Each list leads with the newest version of its line (`model-classes.md` § How to edit). `model:` stays the older-build fallback. `modelPolicy: required` refuses substitution. Effort comes from `subagents.agents.<name>.effortLevel`, since dispatch ignores `reasoningEffort`. Pins can be silently downgraded (§ Per-seat model control), so never mix Auto with tiered dispatch. |
| 3 | `/subagents` | Sets default and per-agent subagent models in-session (alias `/agents`). |
| 4 | NL directive | Name agents inline: `use @smartplan-planner to plan, then @smartplan-implementer per item, then @smartplan-verifier`. |
| 5 | Scoped pins | `/model --session` pins model/effort for this session only (v1.0.72). **`/model plan` pins a plan-mode-only model (v1.0.74) — the native analog of §A's `opusplan`:** plan on Opus, revert automatically on exit; captures the core rule with zero dispatch machinery. |

## AI-credit economics (billing changed 2026-06-01)

Token-metered AI credits (1 credit = $0.01). Monthly allowances: Pro 1,500 /
Pro+ 7,000 / Max 20,000 per user, of which 500 / 3,100 / 10,000 is a
variable flex share that can move. All reset 00:00 UTC on the 1st.
Business 1,900 and Enterprise 3,900 per user, pooled, since the promo
ended 2026-09-01 (plans data, 2026-09-15).
**Subagent tokens bill**, so tiering the fan-out is the bill.

Copilot bills Anthropic's list rates, so `model-classes.md`'s Anthropic rows
are the Copilot rows too (models-and-pricing, re-checked 2026-08-12).
Three SKUs list at $10/$50: "Claude Fable 5", Fable 5.1 (cache read $0.25)
and GPT-6 Astra (>272K $20/$75, the table's top). Fable 5.2 (GA
2026-11-09) and GPT-6.2 Astra (GA 2026-11-17) list at $8/$40. The Fables
are planning-only. Copilot retired Opus 4.8 fast on 2026-11-30, the day
Anthropic removed it.

**soft caps (public preview, CLI 1.0.66+ / SDK 1.0.5+):** `/limits`
(interactive), `--max-ai-credits` (programmatic). An in-flight response
finishes first. A cap can't be set under 30 credits (1.0.67). GitHub's
docs disagree on scope: the CLI reference resets a cap each user message,
the session-limit how-to spans the session. A `-p` run is one message
either way. Use them to lean on budget pressure, not just watch `/usage`.
**Caveat (T25, 2026-07-12): caps are visible to the
model and can suppress skill loading** — a capped session skipped
`/smartplan` citing "limited credits". Cap leaves, not a skill-driven
orchestrator. (`-p` doesn't expand skill slash-commands. Headless
sessions still get the descriptions, and one-context tasks run inline off
them, T30. Whether a fan-out task loads flow.md headless is untested.)
**Caveat (T28, 2026-07-21): junctioned companion skills
whose target lies OUTSIDE the project root are unreadable** — the
sandbox denies reads through the junction (13.2 cr sunk). Trust the
checkout with `--add-dir
<checkout>` (or the trusted-directories config) in any project that got
`install-project.ps1` junctions.

Default subagent concurrency is per plan: Free 2, Pro/Pro+ 4, Max 8,
Business 16, Enterprise and usage-based billing 32, depth 6 (CLI
reference, read 2026-09-22). It doesn't say which row a Pro user on
usage-based billing gets, and the env-var table says 32, depth 4.
The `subagents.*` knobs (`maxConcurrency` cap 32, `maxDepth` cap 256,
`disabledSubagents`) live in `~/.copilot/settings.json` or `/settings`,
the first two honored only on usage-based billing. Size waves to the row.

**`/usage` has a real ceiling — session-level only, confirmed 2026-07-08.**
GitHub's own CLI reference documents it as "session usage metrics and
statistics, including per-model token totals" — there is no skill,
subagent, plugin, or MCP-server attribution *under `/usage` itself*, unlike
Claude Code's `/usage`. Don't let a session import Claude Code's
`/usage`-attribution language here.
CLI 1.0.85 added per-model AI-credit rows, still with no skill or
subagent attribution. From 1.0.97 it shows billed credits.

**Live-tested 2026-07-09:** `/context` under `/experimental` shows
per-source attribution (skills, subagents, MCP servers, plugins), and
`/statusline`'s `ai-credits`/`ai-used` options give live spend. Check
`/context` first. The fallback is `run-state.md`'s rows (routed-tier
*intent*, not bill-confirmed landing).

**Headless metering is native now (measured T30):** `-p` runs print an
`AI Credits` footer, and `~/.copilot/session-store.db`'s
`assistant_usage_events` table carries per-request nano-AIU (1e9 = one
credit), so per-session spend is measurable without `/usage`.

Plan gating: Opus 4.8, Opus 5 (GA 2026-07-24), Opus 5.5 (GA 2026-09-22), Fable 5, Fable 5.1 (GA 2026-09-01) and Fable 5.2 (GA 2026-11-09, off by default on Business and Enterprise) are documented Pro+/Max. A gate has moved under a live account before (T30), so verify it. The
Fables retain data by default for Anthropic's safety classifiers. Other
Claude models stay zero-data-retention (plans footnote, 2026-09-15).
**Re-derived 2026-09-15 from `github/docs`
`model-supported-plans.yml`:** plain Pro excludes GPT-5.6 Sol,
every GPT-6 Sol and Astra, GPT-5.4 nano, Gemini 4 Argon, Carbon and Neon, and
every Opus and Fable SKU (re-read 2026-12-03).
It reaches everything else on the roster, including Terra, GPT-6 Luna,
GPT-5.3-Codex, Kimi K3, Sonnet 5.5, the Gemini Flashes and the Groks
(re-read 2026-09-29).

**Cross-vendor model economics.** Copilot exposes Anthropic, OpenAI,
Google, xAI, Moonshot and Microsoft models. Grok 4.7 is GA on every paid
plan at xAI list 2 / 6 (US clusters, read 2026-10-20). Grok 4.5 retired
2026-10-19 per the changelog, though the docs pages still list it GA.
Grok 4.6 is GA on every paid plan including plain Pro, at 2 / 6 (read
2026-11-02).

Seat verdicts (author direction 2026-09-23: GPT-6 first, extreme savings):

**Luna ceiling.** Luna does as much of the work as it can (author,
2026-11-03). The session runs `gpt-6-luna`, never Auto, and every
subagent runs Luna: `@smartplan-scout`, `-implementer-cheap` and
`-verifier-cheap`, each pinned `[gpt-6-luna]` alone. Nothing above Luna
is ever dispatched.

- **A Luna session** works inline and sends a fresh Luna verifier.
  Luna measures Mechanical (AA 38.1), so that verifier runs scripted
  acceptance and returns UNKNOWN on judgment. Where the work wants more
  (a never-Cheap leaf, a fail-twice target, a judgment verify), it
  writes the brief or report in full, offers a pricier session, and
  carries on.
- **A pricier session** (a Sol, Astra, Sonnet or Opus the user chose)
  is in charge, not a coder. It plans, briefs Luna subagents, and
  verifies every Luna diff itself.
  Note: on CLI 1.0.105 only Luna is known to load this skill cleanly
  on a coding task. Sol stopped on `content_filter` in 15 of 18 runs
  and Astra in 1 of 1 (T48, T49, 2026-11-04). The block rises with the
  reference list but also hit a one-file list. Sonnet 5.5 never called
  the skill from `/smartplan`. Sol's 3 clean runs did the work itself
  and sent no Luna leaf. So recommend a Luna session on Copilot.
- **The other profiles** (planner `[gpt-6.2-sol, gpt-6.1-sol, gpt-6-sol]`,
  Mid, Reserve `[gpt-6.2-astra, gpt-6-astra, claude-opus-5.5]`, verifier
  `gemini-4-hydrogen`) stay for a user who calls one by hand. An Unreal
  review needs no seat of its own: smartreview detects the project. The skill
  never does. Fable gets no seat.
- **Measured against it:** on T46 Haiku 5.5 passed semver2 3 of 3 where
  Luna missed a case each time, and a Mid seat that always handed off
  to Luna cost 45% more for the same score. Luna-first is the author's
  call over both.
- **Effort lives in `~/.copilot/settings.json`, not the seat file.** CLI
  1.0.88 ignores a seat's `reasoningEffort` and runs subagents at the
  session's, unless `subagents.agents.<name>.effortLevel` pins one (probed
  2026-09-23). The repo's `.github/copilot/settings.json` ignores every
  `subagents.*` key. **Rule: each paid seat runs the cheapest effort whose
  measured AA index still meets its class**, from AA's cost per index
  task: Sol `low` on both Sol seats (6.1 Sol 42.1, $0.13), verifier Gemini `medium` (39.8, $0.93). The Reserve keeps Astra `xhigh`
  (59.6% TB4, $2.31, against Opus 5.5 max at $5.98). The session runs Luna
  at `medium`: on T42 and T43's coding tasks it matched `max` (44 to 44,
  45 to 45.3) at under a third of the credits, though AA's TB4 still
  favours max (12.6% to 2.5%). The Cheap verifier runs `low`. Keep the
  CLI at 1.0.90+: an older build falls back to GPT-6 Sol, which measures
  33.9 at `low`, under class.
- **Read the SKU first** (`gh api copilot_internal/user`). On Free, every
  pinned slug is refused, Luna included, and `-p` runs Auto, so nothing
  measured there is a seat result.
- Pro+ probes served every slug above but `gpt-6.2-astra` (session store,
  last `gpt-6.2-sol` on 1.0.120, 2026-12-03). T42 measured the older
  Reserve and verifier models. T46 the Cheap and Mid ones. GPT-6.2 Sol is untrialed as a
  planner (T43 planned on GPT-6 Sol). The
  rubber-duck critic has no PASS/FAIL protocol and doesn't replace smartcheck.
`copilot help config` prints a per-build static list that needs no login
or paid plan. Availability comes from the authenticated server catalog,
and the `/model` picker also shows server models the build doesn't list.
So a slug is live once a build names it or a paid-plan probe dispatches
it. The static list isn't proof alone: 1.0.105 still prints six slugs
GitHub retired on 2026-10-19 (read 2026-10-20). Stable 1.0.94 names
`claude-haiku-5.5`, 1.0.98 `gemini-4-argon`, 1.0.106 GPT-6.1 Terra and
1.0.109 Fable 5.2. 1.0.120 (2026-12-03) names every seat's slug, both
GPT-6.2 models, and Gemini 4 Carbon (GA 2026-11-10) and Neon (GA 2026-11-18). All three
Geminis are Pro+ up, unprobed and not seats. Argon and Carbon bill $4/$20
from 2026-12-01, Neon $3/$15.

**The cost ceiling (`routing.md` § The cost ceiling) binds pinned seats
too.** With the session pinned — never Auto, where the incumbent is
unknown and pins are ignored — no initial leaf pick prices above the
session's own model. The profile set above is priced for that, and
anything above the session seat (Strong verifier,
Opus planner, a never-Cheap leaf forced to the Mid seat on a Luna session)
is the plan-gate ask, not a silent default.

**Long-context surcharge.** The OpenAI and xAI SKUs charge one, and so does
Claude Haiku 5.5 (>100K $0.50/$2.50 · Sol >272K $8/$30 · Terra >272K $4/$18 · Luna >200K
$0.40/$1.80 · GPT-6 and 6.1 Sol >272K $4/$15 · GPT-6 Luna >272K
$0.20/$0.75 · Grok >200K $4/$12, 2026-09-22) — price big-context leaves
and verifies off that column. The GPT-5.5 and GPT-5.4 rows went with
their 2026-10-19 retirements.

**Roster watch (re-read 2026-09-30).** New SKUs, prices and landing dates
live in `model-classes.md`. Business/Enterprise get new GA models by
default since the 2026-08-26 policy. Trust the changelog's 2026-10-19
batch over GitHub's retirement table, which lacked it at the 2026-09-22
read.

**Auto model selection, the honest retreat candidate (re-checked
2026-08-05, tiers added 2026-09-20):** Auto has been **GA since 2026-04-17
across all plans** and routes on *evaluated task complexity*
(changelog 2026-04-17, auto-model-selection). **Three
user-selectable Auto tiers landed with the 2026-09-14 docs change —
Efficiency, Balance, Intelligence** — in VS Code, Copilot CLI and the
Copilot App, as a complexity dial. Since 2026-10-28 the
CLI, VS Code, the app and JetBrains show Copilot Fusion in the picker in
place of Auto, and github.com, Visual Studio and GitHub Mobile do from
2026-11-17. Fusion Standard is on every plan, High and Max on Pro+ and
up. It bills each model it uses, at 30% off on paid plans through
2026-12-31. The 10% Auto discount now covers Chat and cloud agent only.
Auto won't pick a model the plan excludes. **GPT-5.3-Codex is the base and
the LTS last resort** on Business and Enterprise. CLI Auto's pool (GPT-6
Astra from 2026-09-16) lists Gemini 3.8 Flash as Included (live table, read
2026-10-20), until it leaves Copilot 2026-12-14. Description-level
routing is smartplan's stated surviving value, and here it's first-party
now. What's left for us is the regime gate and the verify floor. Routing
runs "along natural cache boundaries" so it stays cache-safe, though
that's the page's rationale rather than a worded guarantee. Split guidance:
**inline/fast-path sessions → Auto is the sensible default, and the fair
control to measure against.** On individual plans Auto can also route to
codenamed evaluation models, so record or disable that
setting for a control arm. Sessions *dispatching a tiered wave* still pin
explicit models (under Auto a subagent inherits the resolved session model
whatever its pin says, per the CLI reference, read 2026-09-15).

**Verify on credits:** the default verify ladder here is `check.md`'s
credit-billed default — script stage first, model pass batched + sampled
(T22: one batched model verify alone was 83% of the entire inline arm).

## Context tiers (docs, 2026-09-15)

Default tier (picker, 2026-08-06): every Claude model here is **264K**, and
so are the Geminis. GPT-5.6 Sol/Terra get **400K**. Luna and Grok 4.5 get
**328K** (Grok 4.5 has retired. Grok 4.7's tier is unread). More room than
a Claude seat means a cross-family seat: context, not tiering. Reasoning
reads Medium everywhere except **Kimi K3 (High)**. Most also offer a
**selectable 1M tier** (`--context long_context`).

## Per-seat model control isn't guaranteed here (checked 2026-08-05)

§A is honest about Claude Code's #43869. Copilot's version runs the other
way, and it's two separate reports:

- **copilot-cli#2758** (open, opened 2026-04-16). When the session model has
  a lower cost multiplier, sub-agent model overrides get downgraded to the
  session model, via both `.agent.md` frontmatter and a `task()` call. The
  CLI logs it: `Downgrading subagent model
  from "claude-sonnet-4.6" (1x) to session model "gpt-4.1" (0x)`. This repo's
  own `.github/agents/*.agent.md` pins are subject to it.
- **copilot-cli#3824** (closed 2026-06-17, one day after opening, with no
  visible resolution note). Sub-agent types map to their own models
  independent of the session model, and a server-side treatment arm can route
  a sub-agent to a different model family. Nothing tells you which model
  ran. **Closed isn't evidence of fixed**, so treat the mismatch
  class as live until a run with a pinned session model shows otherwise.

So per-seat model control on Copilot CLI is **not currently guaranteed**. Pin
the seats anyway, as the only statement of intent we have,
and report a routed tier as intent rather than bill-confirmed landing. The
verify floor doesn't depend on the pins landing. Never mix Auto with tiered
dispatch.

## Dispatch engine — `task` tool vs `/fleet` (updated 2026-07-09)

After the step-2 plan gate, fan the leaves out yourself — **don't ask the
human to activate anything.** Use Copilot's built-in
**`task` tool** (`task(agent_type=…)`): several `task` calls in one
turn **run in parallel**, bounded by the subagent *concurrency*
limit (per plan, § AI-credit economics, distinct from the
*depth* limit). A maintainer calls this the *agent-driven equivalent of
`/fleet`* (copilot-cli#3568). <!-- claim:copilot-task-tool-parallel-dispatch --> The plugin agents in `.github/agents/`
(`@smartplan-planner` / `@smartplan-implementer` / `@smartplan-implementer-cheap` /
`@smartplan-implementer-reserve` / `@smartplan-verifier` / `-verifier-cheap` / `@smartplan-scout`) register as
`task` subagents — name them per leaf. **None carries
`disable-model-invocation`:** since v1.0.74 Copilot enforces it by hiding
the agent from `task` too (probe 2026-09-23, CLI 1.0.83: "Unknown
agent_type"), which had left all seven undispatchable. So the concurrent
wave works and the core rule holds (*never ask the user to
invoke anything*). The Luna ceiling, not the field, keeps the dear seats out.

Built-in defaults (CLI reference, read 2026-10-20): `task` runs
gpt-5.6-luna, falling back to claude-haiku-4.5. `explore` runs
gpt-5.6-luna. code-review, general-purpose and security-review run
claude-sonnet-4.6. `tools` defaults to `["*"]`, which
includes `task`, so a dispatched agent can dispatch. At the depth limit
the innermost can't. **Live probe 2026-10-13, CLI 1.0.93, session store
confirmed:** a Luna session dispatched
`smartplan-implementer` (gpt-6.1-sol, low), which dispatched
`smartplan-scout` (gpt-6-luna). The nested child ran at `low`, its
parent's effort, not the session's `medium`. `~/.copilot/agents` here
junctions to `.github/agents`, and a same-named agent loaded by
`--add-dir` lost to it. A trial seat needs its own name. 1.0.96
`/add-dir` grants sandbox access. 1.0.97 adds agent-scoped hooks.
Stable is 1.0.120 (read 2026-12-03).

**What still needs a human is `/fleet`** — the heavier *orchestrated* engine
on the same task machinery (decompose → manage dependencies → background run
→ validate → synthesize; its validation is NOT a substitute for
`smartcheck`). The model **can't** self-trigger `/fleet` (three human triggers:
typed, autopilot after `/plan`/Shift+Tab, or the `--fleet` launch flag,
which also runs headless under `-p`). Treat it as an
**optional** upgrade for a big background wave, offered in passing, never
blocked on.

The serial path is single-agent auto-inference, which delegates to *one*
agent and can pick a seat by description. The older `infer` key is retired,
though the CLI reference's table still lists it. Concurrency comes from the
`task` tool. Monitor with `/tasks`.

## Command naming — plugin `sp`, executor hidden (why it's set up this way)

On a marketplace install Copilot always namespaces commands as
`<plugin>:<skill>`. There is **no bare form, no plugin default-command, and
no command alias** — a skill has exactly one name, shown bare when
project-local and namespaced when plugin-installed. The `:` prefix is the
**`plugin.json` `name` field** (not the directory, not the marketplace
name), and the `/` menu is **plain alphabetical with no ordering/priority
knob.** *(Re-verified 2026-07-22 against docs.github.com's CLI plugin reference.)* Two things are designed around that:

1. The plugin package is named **`sp`**, not `smartplan`, so the entry point
   reads `/sp:smartplan` instead of `smartplan:smartplan`.
   The skill dirs stay `smart*`, so a **project-local checkout still
   invokes the branded bare `/smartplan`** (from `.claude/skills`, the only
   project skill tree this repo ships).
2. `smartexec` — a machine payload, never a
   human `/`-command — carries **`user-invocable: false`**, which drops it
   from the `/` menu while leaving it model-invocable (copilot-cli#3095).
   Since v1.0.74 (2026-07-23) `disable-model-invocation` is enforced
   too (a live bug before then), so the payload also stays out of
   auto-invocation. Since `exec` < `plan` it was the only skill sorting
   *above* `smartplan`, so hiding it makes `smartplan` the top pick and
   `/sp`+Enter lands on it.

Diagnostic: `copilot skill list` (confirm the exact flag with `--help`;
machine output may be `--output-format=json`, printing each skill's resolved
`source`/`path`). A true bare `/smartplan` from a marketplace install is
**not** achievable — only a project-local checkout yields it. (Both paths
serve `.claude/skills` directly, so uncommitted edits are live at once in
project-local use.)

## Marketplace install vs project-local — they don't merge

Plugin skills load at the **lowest** priority slot. `.github/skills` and
`.claude/skills` are **project-level** locations, not plugin ones. A
project-local skill of the same name silently wins and the plugin copy never
loads, with no warning, so a marketplace install plus a project-local
checkout is not additive. Pick one. (Verified 2026-07-22, docs.github.com
Copilot CLI plugin reference.)

## Standing levers (set once, help every session)

- **Repo instructions:** Copilot reads `.github/copilot-instructions.md`,
  root/nested `AGENTS.md`, **and `CLAUDE.md`** (add-custom-instructions
  docs, checked 2026-07-24 — a Claude-Code-shaped repo's standing context
  carries over for free), plus path-scoped `NAME.instructions.md` under
  `.github/instructions/` with `applyTo:` globs. Encode the non-negotiables
  (verification-before-done, smallest-diff, tiering defaults) there so they
  hold when no skill fires. A custom agent dispatched as a subagent gets
  none of them unless it sets `include-custom-instructions: true` (CLI
  1.0.86, default false).
- **Hooks:** fully documented at docs.github.com's hooks-reference
  (checked 2026-07-24): JSON under `.github/hooks/` (repo),
  `~/.copilot/hooks/` (user), or inline in the settings files. 14 events
  including `preToolUse` — the one **fail-closed** event, where a crash
  or any non-zero exit denies (a timeout fails open) — and `agentStop`, where an
  always-blocking hook force-ends after 8 consecutive blocks
  (`stop_hook_active` flag, v1.0.72). The §A enforcement-hook pattern ports
  directly. A smartcheck-before-done gate belongs on `agentStop`/
  `preToolUse`.
- **Claude Code hooks run here too.** <!-- claim:hook-bash-missing-2026-10-08 --> In a trusted folder Copilot runs a
  repo's `.claude/settings.json` hooks (`PreToolUse` matches `task` as
  `Agent` or `Task`) and loads `.claude/agents/`, where same-named
  `.github/agents/` seats win. A non-zero exit there denies every
  dispatch, which is why the enforcement hook's command exits 0 when its
  script is missing (`docs/enforcement-hook.md`).
- **Reasoning effort:** `--effort none|minimal|low|medium|high|xhigh|max` tunes depth
  separately from model. Drop effort on mechanical fan-outs before dropping
  model tier. `--effort` and `~/.copilot/settings.json`'s `effortLevel`
  (low to xhigh) are session-wide. Per-seat effort lives in
  `subagents.agents.<name>.effortLevel` (above), since dispatch ignores a
  seat's `reasoningEffort`.

## Testing against Copilot cheaply (the probe-cost playbook, 2026-07-12)

Copilot is where costs are *observable*, so it stays the primary test
target. Levers for cutting probe spend, in order of measured impact:

1. **Script/oracle grading first** — precomputed hidden oracles grade at
   zero credits. Model verifiers only where judgment is the question
   (T8–T13 standard).
2. **Batch verification** — one context per ~3 same-class leaves: 32% of
   per-leaf verify cost (T10), FAIL-isolation proven (T11).
3. **Only the leaves under test bill** — when the *verifier* is the
   subject, script-write the leaves (T11: a full seeded-FAIL batch probe
   for 7.1 cr total).
4. **`--resume` for same-seat repairs** — a repair belongs to the
   executor's own context, and resuming rides the warm cache
   instead of paying a fresh 75–160k cold context. Never for verifiers
   (independence requires fresh context).
5. **`/limits` / `--max-ai-credits` caps on probe sessions** — bound the
   runaway-repair tail (a single uncapped inline repair once burned 167
   cr, T9). Caps can't go under 30 cr. They bound that tail, not a
   normal 1 to 13 cr leaf.
6. **Minimal probe workspace** — dispatch context is ~40% of a Copilot
   dispatch's bill (cache reads of the session tree). Probes that don't
   need the full skill tree should run from a stripped directory.
7. **Cheapest-capable probe models** — mechanism probes don't need top
   tiers. GPT-6 Luna, the ceiling model, is the
   probe workhorse (T43, T46). Record its probe outcomes (`routing.md` §
   Seat eligibility).

## Running real UE5 work cheaply on Copilot (not just probing, 2026-07-12)

This is for *doing* Unreal work, where the bill is dominated by engine
context and a forced-high verify tier. Levers, most impactful first:

1. **Cross-family verify, on price, not because Opus is gated.** A UE5
   gameplay leaf forces an Opus-comparable verify
   (`cpp-gamedev-check.md`). Route it to the **Gemini 4 Hydrogen**
   cross-family verifier (`gemini-4-hydrogen`) per `check.md`. It's
   decorrelated on the shared-blind-spot categories UE5 lives in, and it
   dodges the gate. **Its predecessor 3.8 Flash caught 13 of 16 seeded C++
   defects on T42, level with GPT-5.6 Terra. Hydrogen is unmeasured.**
   C++ UB leaves still take a Strong verifier (`check.md`). Holds whether
   or not your Opus pin lands.
2. **Context discipline is the other ~40%.** Engine headers,
   `*.generated.h` and large TUs reload on each cold subagent cache (5 min
   on Claude seats, 30 min at OpenAI from GPT-5.6, pass-through undocumented).
   Scope each brief to the
   touched TU plus the *minimal* engine surface. Never hand a leaf a whole
   module. Keep the cached prefix stable across a wave (`caching.md`).
   The CLI's C++ language server indexes the whole codebase by default
   from 2026-09-22. Symbol lookups may undercut grep-and-read on engine
   headers (unmeasured). The first UE5 index build costs time and memory.
3. **Batch-verify gameplay leaves.** ~3 same-profile leaves share one
   verifier context (`check.md`) at 32% of per-leaf verify cost, and the
   engine-context load is paid once.
4. **Drop effort before model** where the seat has a dial: a mechanical UE5
   stub runs low-effort at its floor before a pricier model, but keep the
   *verify* at strength (that is where UE5 bugs hide).
5. **Route lone stubs Mid, not Cheap** (`routing.md` hard-floor #4): a lone
   UE5 stub's forced Mid+ verify out-costs the Cheap saving. Cheap-tier UE5
   pays only on *wide* scaffolding waves.

**Attribution discipline for any UE5 cost claim.** Even with per-model
rows (CLI 1.0.85+), `/usage` has no skill or context attribution. The
credits a wave "cost" blend skill + engine-context
overhead with the work itself. For a defensible number, run the measured
leaf in a **minimal workspace** and cross-check `/context` under
`/experimental` (§ `/usage` ceiling above) so the figure excludes
skill/context overhead. Otherwise a UE5 cost is an aggregate
with an asterisk. (Measured across T17's three verify arms.)
