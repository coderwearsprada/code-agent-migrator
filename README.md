# code-agent-migrator

A single-file Python script that migrates settings and custom configuration
between [Claude Code](https://claude.com/claude-code) (`~/.claude`),
[Codex CLI](https://github.com/openai/codex) (`~/.codex`),
[Cursor](https://cursor.com) (`~/.cursor`),
[opencode](https://opencode.ai) (`~/.config/opencode`),
[pi](https://pi.dev) (`~/.pi/agent`), and
[agentty](https://agentty.xyz) (`~/.agentty`), in any pairwise direction —
with an upfront backup of every file it will touch and a `--restore`
command to undo a run.

Requires Python 3.9+. No third-party dependencies. On 3.11+ it uses the
stdlib `tomllib`; on 3.9/3.10 it falls back to a small bundled TOML reader
covering the subset Codex's `config.toml` uses.

**Compatibility review: 2026-12-19.** Upstream release notes, schemas and
configuration docs were checked against the following versions. Validation
uses synthetic migration fixtures; it does not launch every upstream app.

| Tool | Reviewed release / configuration reference |
|---|---|
| Claude Code | [2.1.353](https://github.com/anthropics/claude-code/releases/tag/v2.1.353), [settings reference](https://code.claude.com/docs/en/settings-reference) |
| Codex CLI | [0.179.0](https://github.com/openai/codex/releases/tag/rust-v0.179.0), [tagged config schema](https://github.com/openai/codex/blob/rust-v0.179.0/codex-rs/core/config.schema.json) |
| Cursor | [current changelog](https://cursor.com/changelog) and [Grok Build compatibility scanners](https://docs.grok.com/build/settings/reference); the `cursor` target retains `.cursor` files and the legacy CLI JSON format |
| opencode | [2.6.4](https://opencode.ai/changelog), [V1/V2 configuration compatibility](https://opencode.ai/docs/migrate-v1/) |
| pi | [1.10.0](https://github.com/earendil-works/pi/releases/tag/v1.10.0), [settings reference](https://github.com/earendil-works/pi/blob/v1.10.0/packages/coding-agent/docs/settings.md) |
| agentty | [0.25.0](https://github.com/agentty-xyz/agentty/releases/tag/v0.25.0), [model catalog](https://github.com/agentty-xyz/agentty/blob/v0.25.0/crates/ag-session/src/agent.rs) |

This refresh reads OpenCode V2 MCP servers and ordered permission rules,
keeps existing V2 structures when merging, carries Claude's saved effort
for explicit model IDs, recognizes Codex's `priority` service tier, and
updates agentty's Claude/Gemini catalog and Google backend name. Disabled
OpenCode servers and agents are skipped with a report entry.

Unknown settings are reported for manual review. Cursor's CLI has merged
into Grok Build: its native `~/.grok/config.toml` and `.grok/config.toml`
are outside the `cursor` target. Grok Build's compatibility scanners read
`.cursor` rules, skills, agents, MCP and hooks by default; migrating the
legacy CLI model JSON does **not** set Grok Build's native model default.

> Codex CLI ships its own interactive `/import` command (0.145 imports
> from both Claude Code and Cursor). This migrator remains useful for the
> remaining directions, for scriptable/non-interactive runs, and for the
> backup + restore safety net.

## Usage

```bash
# Any pairwise direction between {claude, codex, cursor, opencode, pi, agentty}.
python3 migrate.py --from claude --to codex
python3 migrate.py --from cursor --to claude
python3 migrate.py --from codex  --to cursor
python3 migrate.py --from claude --to opencode
python3 migrate.py --from opencode --to codex
python3 migrate.py --from pi --to claude
python3 migrate.py --from claude --to agentty   # model/effort/fast-mode → agentty's project defaults
python3 migrate.py --from agentty --to codex

# Project-level instead of user-level (also accepts --scope both)
python3 migrate.py --from claude --to cursor --scope project

# Explicit paths (overrides --scope)
python3 migrate.py --from claude --to cursor \
    --claude-dir /path/to/.claude --cursor-dir /path/to/.cursor

# Preview without writing anything
python3 migrate.py --from claude --to cursor --dry-run

# Revert the most recent migration (or pass a specific backup directory)
python3 migrate.py --restore
python3 migrate.py --restore /path/to/backups/pre-migrate-YYYYMMDD-HHMMSS
```

### Flags

| Flag | Meaning |
|---|---|
| `--from {claude,codex,cursor,opencode,pi,agentty}` / `--to {claude,codex,cursor,opencode,pi,agentty}` | Source and destination tools. Required unless `--restore` is given. |
| `--restore [BACKUP_DIR]` | Reverse a previous migration. Omit to use the latest backup found under any tool's backups dir. |
| `--scope {user,project,both}` | Which config scope(s) to migrate (default: `user`). |
| `--claude-dir PATH` / `--codex-dir PATH` / `--cursor-dir PATH` / `--opencode-dir PATH` / `--pi-dir PATH` / `--agentty-dir PATH` | Explicit config dirs; overrides `--scope`. For agentty this is its data root (default `$AGENTTY_ROOT` or `~/.agentty`). |
| `--dry-run` | Print the plan and report, write nothing. |
| `--merge` / `--overwrite` | Merge into existing destination files where sensible (default), or replace outright. Backups happen either way. |
| `--no-backup` | Skip the upfront backup (and disable `--restore` for this run). Not recommended. |
| `--no-interactive` | Don't prompt for Tier B confirmations; combine with `--apply-lossy`/`--skip-lossy`. |
| `--apply-lossy=IDS` / `--skip-lossy=IDS` | Comma-separated Tier B option IDs (or `all`). IDs: `permissions`, `sandbox`, `rules`, `hooks`, `codex_hooks`, `notify`, `agents`, `profiles`, `agents_cursor`, `hooks_cursor`, `cursor_hooks`, `permissions_opencode`, `opencode_permissions`, `rules_opencode`, `opencode_rules`, `agents_opencode`. Unknown IDs (including retired ones) warn and are ignored. |

After each run the script writes `MIGRATION_REPORT.md` at the destination,
split into: migrated cleanly (Tier A), migrated with loss (Tier B, user-
confirmed), skipped by user choice, and not translated (no equivalent).

## What gets translated

### Tier A — clean, always applied

**Skills (every direction)**

Every tool except agentty (which has no skills of its own — see below)
speaks the same open [Agent Skills](https://agentskills.io)
format, so `skills/<name>/` directories copy verbatim — SKILL.md,
frontmatter, and bundled assets included. Codex's tool-managed
`skills/.system/` is excluded, opencode's legacy singular `skill/` dir is
read (the plural is written), and pi's bare `skills/*.md` files become
`<name>/SKILL.md` dirs (pi 0.84+ only counts a bare file as a skill when
its frontmatter carries a `description`, so undecorated files are skipped
with a note; a missing `name` is synthesized from the filename). Codex,
Cursor, opencode and pi all also discover the vendor-neutral
`~/.agents/skills/`, and Cursor, opencode and pi read `.claude/skills` /
`.codex/skills` in place; this migrator still writes to each tool's own
`skills/` dir, which every tested version reads, and notes when the
destination would have found the source dir anyway.

**Claude Code ↔ Codex CLI**

| Claude Code                            | Codex CLI                                  |
|----------------------------------------|--------------------------------------------|
| `CLAUDE.md`                            | `AGENTS.md`                                |
| `commands/*.md` (`description`, `argument-hint` as native frontmatter) | `prompts/*.md` |
| `settings.json:model`                  | `config.toml:model`                        |
| `.mcp.json` / `~/.claude.json`: `mcpServers` (stdio + HTTP) | `config.toml:[mcp_servers.*]` |
| `settings.json:env`                    | `config.toml:[shell_environment_policy] set` |
| `settings.json:effortLevel` / startup-model `modelSettings` effort | `config.toml:model_reasoning_effort`       |
| `settings.json:fastMode`               | `config.toml:service_tier = "fast"` + `[features] fast_mode` |
| `outputStyle` file contents *(c→x only)*  | fenced block inside `AGENTS.md`         |
| `AGENTS.md` read natively, or imported by an existing `CLAUDE.md` *(project x→c)* | `AGENTS.md` |
| fenced block inside `CLAUDE.md` *(x→c only)* | `config.toml:developer_instructions` (legacy `instructions` too) |
| `agents/*.md` *(x→c: from `.codex/agents/*.toml`)* | `agents/*.toml`               |

Claude's saved `modelSettings[canonical-id].effortLevel` overrides the
same file's default; `settings.local.json` takes precedence over
`settings.json`. Explicit model IDs, dated IDs and `[1m]` suffixes are
matched. Model aliases and provider-specific IDs that cannot be resolved
without Claude's catalog, effort caps and other per-model fields are
reported for manual review. Only the startup model's saved effort maps to
the destination default.

**Cursor ↔ Claude / Codex**

| Cursor                                 | Claude Code              | Codex CLI                   |
|----------------------------------------|--------------------------|-----------------------------|
| `<root>/mcp.json:mcpServers`           | `.mcp.json` / `~/.claude.json`: `mcpServers` | `config.toml:[mcp_servers.*]` |
| `.cursor/rules/*.mdc` + `.cursorrules` | `.claude/rules/*.md`     | `AGENTS.md`                 |
| `cli-config.json` model + `effort` parameter | `settings.json:model` + `effortLevel` | `config.toml:model` + `model_reasoning_effort` |
| `agents/*.md` *(cursor→claude only; Tier B the other way)* | `agents/*.md` | — (Cursor reads `.codex/agents/*.toml` in place) |
| `skills/<name>/SKILL.md` with `disable-model-invocation` *(into cursor)* | ← `commands/*.md` | ← `prompts/*.md` |

Cursor user scope (`~/.cursor`) has global MCP, skills, agents, hooks, and
the CLI config — Cursor has no user-level rules file. The CLI config
(`cli-config.json`, Cursor CLI 2026.09.x) stores the model as a
`ModelDetails` object plus a `selectedModel` pick and per-model
`modelParameters`; the migrator writes that shape (a bare string fails the
CLI's schema check, which resets the file and its permission allowlist) and
carries a low/medium/high `effort` parameter both ways. Project-scope rules
go to/from `<project>/.cursor/`. The legacy `.cursorrules` (plain markdown
at project root) is read on the way out and re-emitted as a single
`.cursor/rules/_cursorrules_legacy.mdc` on the way in. Cursor rule
frontmatter maps to native Claude rule frontmatter (`globs` → `paths`),
with a small migrator metadata comment for Cursor-only fields such as
`alwaysApply`.

**opencode ↔ Claude / Codex / Cursor**

| opencode                               | Maps to |
|----------------------------------------|---------|
| `AGENTS.md` (global or project)        | `CLAUDE.md` / `AGENTS.md` / cursor rules. opencode reads project `AGENTS.md` and even `CLAUDE.md` natively, so same-file cases become a report note instead of a copy. |
| `opencode.json:model` (`provider/model`) | `settings.json:model` / `config.toml:model` / `cli-config.json:model` — the provider prefix is added from the source tool (`anthropic/`, `openai/`) or stripped on the way out, with a note when the provider doesn't match the destination. |
| `opencode.json:mcp` (`local` argv / `remote` url) | `mcpServers` (stdio/http) / `[mcp_servers.*]` |
| `commands/*.md` (`description`)        | Claude `commands/`, Codex `prompts/`, Cursor slash-invocable skills. `argument-hint` rides in a migrator:meta comment; opencode's `agent`/`model`/`subtask` keys are dropped with notes. |
| `agents/*.md` (`description`, `mode`, `model`) | Claude/Cursor subagent markdown or Codex agent TOML — Tier A out of opencode; claude→opencode is Tier B (`agents_opencode`) since Claude's `tools`/`hooks`/`memory` fields don't carry. |

opencode's config is read from `opencode.json`/`opencode.jsonc` (comments
and trailing commas handled); the migrator always writes plain
`opencode.json`. Both V1 `mcp.<name>` and V2 `mcp.servers.<name>` are read,
with native V2 entries winning name conflicts. Disabled servers are
skipped; `cwd`, OAuth, and catalog/execution timeouts are reported for
manual review. MCP writes retain an existing V2 `servers` map and its
other servers and global options. New or overwritten configs use V1
syntax, which OpenCode 2 continues to support.

Tier B permissions read both V1 `permission` and V2 ordered `permissions`
(`shell`/`subagent` actions). A native array takes precedence over the
legacy map, including an empty array. Merging into a native array retains
existing rules and appends translated rules; new configs use V1 syntax.
Last-match-wins order differs from destination rule precedence, so review
the translated rules. Wildcard action names, shell patterns containing
`?` or internal `*`, and per-path edit maps need manual migration.

Singular legacy dirs (`agent/`, `command/`, `skill/`) are read; plural
canonical dirs are written. Disabled agent definitions are skipped.
Agent model `#variant` suffixes are removed and reported, since variant
names can refer to arbitrary provider settings.

**pi ↔ everything**

| pi (`~/.pi/agent`, project `.pi/`)     | Maps to |
|----------------------------------------|---------|
| `AGENTS.md` (or `AGENTS.override.md`)  | `CLAUDE.md` / `AGENTS.md` / cursor rules. pi reads AGENTS.md *and* CLAUDE.md natively, so same-file project cases become a report note. pi 0.84+ loads `AGENTS.override.md` *instead of* AGENTS.md when both sit in one directory, so the override is what leaves pi, and an override at the destination is flagged as shadowing what was written. |
| `prompts/*.md` (`description`, `argument-hint`) | Claude `commands/`, Codex `prompts/` (verbatim — the formats are identical), Cursor slash-invocable skills, opencode `commands/`. |
| `mcp.json:mcpServers` (user `~/.pi/agent`, project `.pi/`) | `mcpServers` / `[mcp_servers.*]` / Cursor `mcp.json` / opencode `mcp` — stdio and streamable HTTP, both ways (pi 0.99+). |
| `settings.json:defaultProvider` + `defaultModel` | `settings.json:model` / `config.toml:model` / `cli-config.json:model` / opencode's `provider/model` — the provider field makes this the cleanest model mapping of any pair; cross-provider moves get a review note. |
| `settings.json:defaultThinkingLevel` (+ `modelThinkingLevels` for the startup model) | `effortLevel` / `model_reasoning_effort` / Cursor `effort` parameter. pi ↔ Codex is 1:1 (`off`↔`none`, `minimal`…`xhigh`, `max`↔`max`); toward Claude, `max` maps down to `xhigh` with a note and `off` is reported. A `modelThinkingLevels` entry for the startup model wins over `defaultThinkingLevel` (as in pi); entries for other models are reported. Templates using pi's `${1:-default}` shell substitutions are flagged on the way out. |

pi gained MCP in 0.99 (`mcpServers` in the Claude shape: stdio
`command`/`args`/`env` or streamable-HTTP `url`/`headers`), so servers
transfer in both directions. pi rejects SSE, and its own `exposure`,
`toolExposure`, `description`, `oauth` and `auth` fields are dropped with
a note on the way out — as are project entries that only override a
user-level server's enabled state. pi still deliberately has **no
subagents and no hooks** (extensions are TypeScript code). Migrating *to*
pi reports those source features as not translated — subagents point at
the `pi-subagents` community package — instead of silently dropping them.
Every pi pair is Tier A only: there are no pi Tier B options to confirm.

**agentty ↔ everything**

[agentty](https://agentty.xyz) orchestrates CLI backends and a native harness:
it runs Codex, Claude Code and Antigravity CLI as *backends*
inside per-session git worktrees, and those CLI backends read their own config
(`~/.codex`, `~/.claude`, `AGENTS.md`/`CLAUDE.md`/`GEMINI.md`). The
migration surface is the per-project Smart-role model defaults it keeps in
SQLite (`~/.agentty/db/agentty.db`, or under `$AGENTTY_ROOT`): for each of
its Smart/Fast/Review roles a backend ("agent"), a model id, a reasoning
level (`low`…`max`) and a speed (`normal`/`fast`).

| agentty (`project_setting` rows)       | Maps to |
|----------------------------------------|---------|
| `DefaultSmartAgent` + `DefaultSmartModel` | `settings.json:model` / `config.toml:model` / `cli-config.json:model` / opencode's `provider/model` / pi's `defaultProvider` + `defaultModel`. The backend names the provider (`claude`→`anthropic`, `codex`→`openai`, `gemini`/`antigravity`→`google`; new Google selections use `antigravity`); into agentty the backend comes from the source tool, the opencode/pi provider, or the model-id prefix for Cursor. A model outside agentty 0.25's CLI catalog is written but flagged (agentty falls back to its default). |
| `DefaultSmartReasoningLevel`           | `effortLevel` (`max` collapses to `xhigh`) / `model_reasoning_effort` and pi's thinking level (1:1 — all five tiers exist; Codex `ultra` comes in as `max`, `minimal` as `low`, and `none`/`off` are reported) / Cursor's `effort` parameter (`xhigh`/`max` → `high`). opencode has no knob. |
| `DefaultSmartSpeedMode`                | `fastMode: true` / `service_tier = "fast"` + `[features] fast_mode` — only when the backend matches the destination. Cursor, opencode and pi have no fast-mode setting. |
| `<project>/AGENTS.md`                  | Read by the Codex and Antigravity backends; the Claude backend reads `CLAUDE.md`. At project scope `claude → agentty` writes `AGENTS.md` from `CLAUDE.md` (+ rules/outputStyle, like `claude → codex`), `agentty → claude` leaves `AGENTS.md` for Claude Code to read natively, and every other pair is a same-file note. |

Rows are keyed by registered project, so `--scope project` targets the
project containing the current directory and `--scope user` targets
agentty's active project (the report names it); a project agentty hasn't
opened yet is reported, not created. The Fast and Review roles,
`DefaultResponseStyle`, launch configurations, theme and orchestration
settings have no counterpart and are listed as not translated. Skills,
slash commands, MCP servers, hooks, subagents and permissions are never
agentty settings: coming from Claude Code or Codex they already apply
(agentty launches that CLI with its own config) and the report says so in
one note; coming from Cursor, opencode or pi they are reported with a
pointer to migrate `--to claude`/`--to codex` instead. The migrator
refuses to write while agentty is running (it probes agentty's instance
lock), backs up `agentty.db` and its WAL like any other file, and
checkpoints the database after writing so `--restore` can copy it back
byte-for-byte. Every agentty pair is Tier A only.

Notes:

- At project scope, Claude Code 2.1.277+ reads `AGENTS.md` itself when no
  `CLAUDE.md` exists, so codex/opencode/pi/agentty→claude leave the file
  alone and note it. When a `CLAUDE.md` already exists (or fenced
  `developer_instructions` have to land in one) it gets a single
  `@AGENTS.md` import instead, since a present `CLAUDE.md` shadows
  `AGENTS.md`.
- Fast mode is one knob on both sides: Claude Code's `fastMode: true`
  (`/fast`) and Codex's `service_tier = "fast"` + `[features] fast_mode`
  (`/fast`) map to each other. Codex `service_tier = "priority"` is also
  recognized as fast mode on export; other service tiers are reported.
- Cursor deprecated `.cursor/commands/` in favor of skills, so Claude
  slash commands and Codex prompts land in Cursor as skills with
  `disable-model-invocation: true` — still invocable from the `/` menu.
  `argument-hint` rides along in a `<!-- migrator:meta ... -->` comment.
- Codex prompts natively support `description` and `argument-hint`
  frontmatter now, so commands↔prompts round-trip through real
  frontmatter. Prompts migrated by older versions of this tool (meta
  comment instead of frontmatter) are still read. Other command
  frontmatter keys (`model`, `allowed-tools`, …) are dropped and logged.
- Codex `instructions` (TOML string) and Claude `outputStyle` files
  (markdown) are different shapes for similar things, so they're embedded
  inside the target's instruction document as a `<!-- migrator:begin ... -->`
  fenced block that the reverse direction can unwrap.
- MCP server transports: **stdio** transfers everywhere. **Streamable
  HTTP** (`url` + `headers`) also transfers everywhere — Codex stores it
  as `url`/`http_headers`. Legacy **SSE** and **WebSocket** servers
  transfer between Claude Code and Cursor but are skipped going to Codex,
  with a report note. Codex-only auth fields (`bearer_token_env_var`,
  `env_http_headers`) don't leave Codex.
- Effort levels (Claude `effortLevel` ↔ Codex `model_reasoning_effort`)
  share the `low`/`medium`/`high`/`xhigh` vocabulary and map 1:1. Codex's
  scale is wider (`none`, `minimal`, and since ~0.145 first-class `max`
  and `ultra` tiers): `minimal` maps to Claude `low`, `max`/`ultra`
  collapse to Claude `xhigh` with a report note, and `none` is reported
  as untranslatable. pi's `off…max` scale maps 1:1 with Codex
  (`off`↔`none`, `max`↔`max`; only Codex `ultra` collapses to pi `max`).
  The legacy Claude `max` alias (the pre-2.1 name for `xhigh`) maps to
  Codex `xhigh`. Cursor keeps effort as a per-model parameter in
  `cli-config.json` (`low`/`medium`/`high`): it rides along with the
  model in both directions, higher tiers collapse to `high` with a note,
  and `none`/`minimal`/`off` are reported. Cursor agent files use the
  `model[effort=…]` bracket syntax, which also maps — other bracket
  params like `context=`/`fast=` are flagged as dropped. agentty's
  `low`…`max` levels map like pi's: 1:1 with Codex and pi, `max`
  collapsing to Claude `xhigh` and Cursor `high`.
- At project scope, Cursor reads `AGENTS.md` natively, so codex→cursor
  leaves it in place and notes that instead of splitting it into rules.

### Tier B — lossy, user-confirmed

These don't have an exact equivalent on the destination side. The preflight
scan shows a one-line preview and rationale for each detected item and
lets you accept or skip per-item (interactively, or via
`--apply-lossy`/`--skip-lossy`). Options are grouped below by **source tool**.

#### From Claude Code (`--from claude`)

| Target | ID | Translation | Why lossy |
|---|---|---|---|
| Codex  | `permissions`     | `permissions.allow/deny/ask` → `sandbox_mode` + `approval_policy` + `rules/default.rules` | Overall posture collapses into coarse sandbox modes; `Bash(...)` rules become Starlark `prefix_rule()` entries (exact-match rules widen to prefix matches); `Write()` patterns become `writable_roots`; `WebFetch`/`WebSearch` deny becomes `network_access=false`. Codex 0.145+ auto-strips `allow` rules for protected commands (shells, interpreters, package runners) on first launch — the report flags any it may delete. |
| Codex  | `hooks`           | `hooks` → `.codex/hooks.json` + `Notification` → `notify` | Codex hooks share Claude's event names/shape, so command hooks on shared events (PreToolUse, PostToolUse, Stop, SessionEnd, …) translate near-verbatim, and `mcp_tool` hooks (Codex 0.15x, same `server`/`tool`/`input` shape) carry with a note to re-check `${…}` input templates. Other hook types (http, prompt, agent) and Claude-only events (FileChanged, …) are dropped. |
| Codex  | `agents`          | `agents/*.md` → `.codex/agents/*.toml` | Claude subagents become Codex custom agents. `name`, `description`, `model`, `effort`, and `permissionMode` (`plan` → `read-only`, `acceptEdits` → `workspace-write`) map to TOML; skills/tool lists become prompt guidance, and other Claude-only fields (`omitClaudeMd`, `memory`, `hooks`, …) are listed for manual review. |
| Cursor | `agents_cursor`   | `agents/*.md` → `.cursor/agents/*.md` | Cursor runs subagents natively (and reads `.claude/agents/` in place — this copy makes `.cursor/agents` canonical). `name`/`description`/`model` map; `effort` folds into Cursor's `model[effort=…]`; `background` → `is_background`; `permissionMode: readOnly/plan` → `readonly`. Claude-only fields (`tools`, `hooks`, `memory`, `skills`, …) are dropped with in-file notes. |
| Cursor | `hooks_cursor`    | `hooks` → `.cursor/hooks.json` | Cursor hooks use camelCase events and a flat shape. Command hooks on shared events (PostToolUseFailure included) translate, and plain tool-name matchers on the tool events carry into Cursor CLI 2026.10's `matcher` field (`Bash`→`Shell`, `Edit`→`Write`, `mcp__srv__tool`→`MCP:tool`); regex matchers, non-command hook types, and Claude-only events are dropped. |
| opencode | `permissions_opencode` | `permissions` → `opencode.json:permission` | Claude `Bash(cmd:*)` prefix rules become opencode glob patterns (`"cmd*"`); `Write`/`Read`/`WebFetch` wildcards become tool-level actions. The intent carries, but opencode is last-match-wins where Claude is most-specific-wins. |
| opencode | `agents_opencode` | `agents/*.md` → opencode `agents/*.md` | opencode runs subagents natively (`mode: subagent`). `name`/`description`/`model` map (provider-qualified); `readOnly`/`plan` permission modes become `permission: edit/bash deny`; Claude-only fields are dropped with in-file notes. |

#### From Codex CLI (`--from codex`)

| Target | ID | Translation | Why lossy |
|---|---|---|---|
| Claude | `sandbox`         | `sandbox_mode`/`approval_policy` → `permissions.allow`/`deny` | Coarse modes expanded into Claude wildcard patterns. Round-trip is semantic, not byte-identical. (Codex 0.15x retired `approval_policy = "untrusted"`; the migrator only ever emits `on-request`/`never`.) |
| Claude | `rules`           | `rules/*.rules` → `permissions` `Bash(...)` patterns | Starlark `prefix_rule()` entries map to `Bash(cmd:*)` allow/ask/deny rules (`allow`→allow, `prompt`→ask, `forbidden`→deny). Prefix semantics are approximated with `:*`; union pattern elements can't be translated. |
| Claude | `codex_hooks`     | `hooks.json` (and inline `[hooks]` in `config.toml`) → `settings.json:hooks` | Command and `mcp_tool` hooks on shared events translate near-verbatim; `commandWindows` variants, other hook types, and Codex-only events (`Interrupt`) are dropped. |
| Claude | `notify`          | `notify` argv → `hooks.Notification` | Becomes a single-command Claude hook with no matcher (a `/bin/sh -c` wrapper added by a previous claude→codex run is unwrapped). |
| Claude | `profiles`        | `<name>.config.toml` (and legacy `[profiles.*]`) → `~/.claude/profiles/NAME.settings.json` | Claude has no profile runtime; each profile is materialized as a standalone settings file you can copy over `settings.json` to activate. |
| opencode | `rules_opencode` | `rules/*.rules` → `opencode.json:permission.bash` | Codex prefix rules become opencode glob patterns (`allow`→allow, `prompt`→ask, `forbidden`→deny). Union pattern elements can't be translated. |

#### From Cursor (`--from cursor`)

| Target | ID | Translation | Why lossy |
|---|---|---|---|
| Claude | `cursor_hooks`    | `hooks.json` → `settings.json:hooks` | Command hooks on shared events translate (tool-type matchers become Claude tool-name matchers); Cursor prompt-type hooks, `failClosed`/`loop_limit`, and Cursor-only events (`beforeShellExecution`, MCP interception, tab hooks, `workspaceOpen`, …) are dropped. |

#### From opencode (`--from opencode`)

| Target | ID | Translation | Why lossy |
|---|---|---|---|
| Claude | `opencode_permissions` | `permission` / V2 `permissions` → `settings.json:permissions` | opencode glob patterns become Claude prefix rules; mid-pattern wildcards and per-path `edit` maps can't be translated. |
| Codex  | `opencode_rules`  | `permission.bash` / V2 `permissions` shell rules → `rules/default.rules` | opencode bash glob patterns become Codex `prefix_rule()` entries; mid-pattern wildcards can't be expressed as prefixes. |

Everything else cursor→claude and cursor→codex is clean Tier A: rules, MCP
servers, skills, subagents (to Claude), and the CLI default model (with its
effort parameter) translate directly, and rule frontmatter (`description`/`globs`/`alwaysApply`)
round-trips through native Claude rules plus a migrator metadata comment,
or through fenced metadata in `AGENTS.md` for Codex.

### Tier C — not translated

Every top-level settings key a direction doesn't consume is listed in
`MIGRATION_REPORT.md` — there is no hand-maintained allowlist to fall
behind a release — so you know what to recreate by hand. The notable ones:

- **Claude-only:** `statusLine`, `plugins/`, theme, `fallbackModel`,
  `availableModels`/`deniedModels`, `autoMode`, `maxEffortLevel`,
  unmatched `modelSettings` entries,
  `autoCompactWindow`, `timeFormat`/`timeZone`, `bashOutputMaxChars`,
  auto-memory settings, sandbox settings, the long tail of managed and
  TUI keys, slash-command `model`/`allowed-tools` frontmatter, subagent
  fields without a counterpart (`omitClaudeMd`, `autoCompactWindow`,
  `mcpServers`, `isolation`, …), and hook events with no counterpart on
  the destination. When migrating to Cursor, also: `permissions` (Cursor's
  CLI has its own allow/deny rule files — `~/.cursor/cli-config.json` /
  `.cursor/cli.json` — rebuild by hand), `env`, `outputStyle`.
- **Codex-only:** `model_provider(s)`, `shell_environment_policy`
  filters/include_only/exclude (only `set` maps), `web_search`, `features`
  other than `fast_mode`, `default_permissions` / named `[permissions.*]`
  profiles, `history`, `tui` settings, `hide_agent_reasoning`,
  `model_instructions_file`, `plan_mode_reasoning_effort`, `personality`
  (deprecated in 0.162 — `friendly`/`pragmatic` no longer select a style),
  `project_doc_*`, `project_root_markers`, `daybreak`, the
  `[agents]`/`[memories]`/`[apps]`/`[plugins]`/`[marketplaces]`/
  `[skills]`/`[otel]`/`[cloud]`/`[computer_use]`/`[browser_use]` tables,
  and the `Interrupt` hook event. When migrating to Cursor, also:
  `approval_policy`, `sandbox_mode`, `sandbox_workspace_write`,
  `shell_environment_policy`, `profiles`, `notify`.
- **Cursor-only:** Cursor IDE settings (`User/settings.json`),
  keybindings, extensions list, in-app global rules, plugins
  (`.cursor-plugin/` manifests differ from Claude plugins — reinstall from
  the marketplace), `permissions.json` MCP/terminal allowlists, and
  `cli-config.json` keys other than `model` — out of scope (IDE config,
  not agent config).
- **opencode-only:** `provider` blocks, `small_model`, `plugin` (plugins
  are TypeScript code, not translatable config — the reason Claude hooks
  also can't land in opencode), inline `agent`/`command` tables (the
  file-based agents and commands do migrate), `formatter`, `lsp`,
  `default_agent`, `shell`, `theme`/`keybinds`/`tui` (tui.json), `share`,
  `autoupdate`, `snapshot`, `compaction`, `instructions` file references
  (noted so you can copy the files).
- **pi-only:** `SYSTEM.md`/`APPEND_SYSTEM.md` (system-prompt replacement),
  `keybindings.json`, `models.json` (custom providers — may embed
  secrets), themes, `extensions/` (TypeScript code), the resource arrays
  (`skills`, `prompts`, `extensions`, `packages`, `themes` — copy those
  dirs by hand), MCP `exposure`/`toolExposure`/`oauth`/`auth`, and
  settings such as `steeringMode`, `compaction`, `codemode`,
  `thinkingBudgets`, `defaultTools`, `tuiMode`, and `modelThinkingLevels`
  entries for models other than the startup one.
- **agentty-only:** the native in-process harness (`DefaultHarnessModel`,
  provider credentials and environment configuration), Fast and Review role defaults,
  `DefaultResponseStyle`, `LaunchConfiguration`,
  `IncludeCoauthoredByAgentty`, theme, orchestration parallelism and
  auto-approve, and `.agentty/review-rules.json` (per-path review
  criteria — no other tool has them).

## What is never touched

The script ignores state, secrets, and caches on the source side, including:

- **Claude:** `.credentials.json`, `history.jsonl`, `sessions/`, `projects/`,
  `file-history/`, `cache/`, `paste-cache/`, `shell-snapshots/`,
  `telemetry/`, `mcp-needs-auth-cache.json`
- **Codex:** `auth.json`, `history.jsonl`, `sessions/`, `log/`,
  `version.json`, `*.sqlite*` state (memories, goals, logs),
  `skills/.system/` (tool-managed system skills)
- **Cursor:** the OS-specific user settings dir (`User/settings.json`,
  keybindings, extensions, workspace storage) — anywhere outside
  `<root>/mcp.json`, `<root>/rules/*.mdc`, `<root>/skills/`,
  `<root>/agents/`, `<root>/hooks.json`, and `cli-config.json:model`
- **opencode:** `~/.local/share/opencode/` (auth.json, mcp-auth.json,
  session storage, logs) and `~/.cache/opencode/` — everything outside
  `opencode.json[c]`, `AGENTS.md`, and the agents/commands/skills dirs
- **pi:** `~/.pi/agent/auth.json`, `mcp-auth.json`, `sessions/`,
  `trust.json`, and the `npm/`/`git/` package caches
- **agentty:** everything in `agentty.db` other than the targeted
  project's Smart-role `project_setting` rows (sessions, messages, usage,
  other projects), the `wt/` worktrees, `db/agentty.lock`, and the
  telemetry installation id

## How a migration runs

1. **Preflight scan** — detect Tier B translations applicable to your
   source and confirm each one. Tier A items are always applied.
2. **Plan pass** — walk the migration once without writing anything,
   collecting the complete list of destination files that will be touched.
3. **Backup** — copy every planned destination that already exists into
   `<dst>/backups/pre-migrate-<timestamp>/` (agentty's SQLite database
   and its WAL file included), preserving relative layout,
   and write a `manifest.json` that `--restore` later reads. Files the
   migration will *create* (vs. modify) are recorded as
   `existed_before: false` so restore can delete them on revert.
4. **Confirm** — show the list of planned changes plus the backup
   location and ask one final time.
5. **Apply** — write for real; produce `MIGRATION_REPORT.md` at the
   destination.

## Restoring a migration

`--restore` reverses a previous migration using the backup manifest: files
that existed before are copied back from the backup byte-for-byte, and
files the migration created are deleted.

```bash
python3 migrate.py --restore                    # latest backup found
python3 migrate.py --restore /path/to/backup    # specific run
python3 migrate.py --restore --dry-run          # preview only
```

## Tests

```bash
python3 -m unittest discover -s tests
```

174 tests, stdlib-only. They cover the TOML writer, JSONC stripping,
frontmatter and fenced-block round-trips, MCP normalization (stdio +
streamable HTTP + opencode local/remote + pi `mcp.json`), every Tier A
direction across all 30 tool pairs, skills tree copies (byte-identical round-trip, the
Codex system-skills exclusion, pi bare-file conversion), the slash-command
`description`/`argument-hint` round-trips (including through opencode and
pi), prefix-rule emission/parsing and its round-trips (Claude and
opencode), permission-map translation both ways, agent round-trips through
opencode, hooks translation to Codex and Cursor (mcp_tool hooks and inline
Codex `[hooks]` tables included), the Cursor CLI config model object and
effort parameter, pi thinking-level mapping (per-model overrides included),
`AGENTS.override.md` handling, bare-skill discovery rules and feature-gap
reporting, MDC frontmatter + legacy `.cursorrules`
parsing, every Tier B heuristic, the plan-mode contract, the
backup-then-restore round-trip, a full cursor→claude→cursor metadata
round-trip, Claude↔Codex fast mode, Cursor hook matchers both ways, the
catch-all key reporting, Claude Code's native `AGENTS.md` read, and
agentty: Smart-role writes into a real-schema SQLite fixture (active
project at user scope, cwd project at project scope), reads into all five
other tools, the unknown-model and unregistered-project cases, dry-run
and plan mode never touching the database, backup → write → restore on
the database, and the running-instance lock probe. Verified on Python 3.9
and 3.13. The generated Codex prefix rules were additionally validated
against the real `codex execpolicy check` tool.

## License

Apache License 2.0
