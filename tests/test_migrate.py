"""
Tests for migrate.py.

Run with:
    python3 -m unittest discover -s tests
    # or
    python3 tests/test_migrate.py

Uses only the standard library (matches the migrator's stdlib-only stance).
Works on Python 3.9+ (uses migrate.py's TOML reader fallback when stdlib
`tomllib` isn't available).
"""

from __future__ import annotations

import json
import io
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
import unittest.mock as mock
from pathlib import Path

# Make migrate.py importable when run from anywhere.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import migrate as m  # noqa: E402

# Use whichever TOML reader migrate.py chose (stdlib on 3.11+,
# hand-rolled fallback on 3.9/3.10). Both expose `.loads(text)`.
tomllib = m.tomllib


def make_ctx(src: Path, dst: Path, **overrides) -> m.Ctx:
    """Build a Ctx for tests. plan_mode=False, dry_run=False, backup=True by default."""
    defaults = dict(
        src_root=src,
        dst_root=dst,
        src_doc=None,
        dst_doc=None,
        dry_run=False,
        merge=True,
        backup=True,
        report=m.Report(direction="test"),
    )
    defaults.update(overrides)
    return m.Ctx(**defaults)


# ============================================================================
# Pure-function tests (no filesystem)
# ============================================================================

class TomlWriterTests(unittest.TestCase):
    """The migrator ships its own TOML writer (stdlib is read-only).
    Tests verify it produces output tomllib can parse back to the same dict."""

    def test_roundtrip_scalars(self):
        data = {"model": "gpt-5", "approval_policy": "never",
                "max_turns": 5, "verbose": True}
        self.assertEqual(tomllib.loads(m.render_toml(data)), data)

    def test_roundtrip_nested_tables(self):
        data = {
            "model": "gpt-5",
            "mcp_servers": {
                "foo": {"command": "fooserver", "args": ["--x"],
                        "env": {"K": "v"}},
            },
            "shell_environment_policy": {"set": {"A": "1", "B": "2"}},
        }
        self.assertEqual(tomllib.loads(m.render_toml(data)), data)

    def test_escapes_quotes_and_backslashes(self):
        data = {"path": 'C:\\Users\\me', "msg": 'said "hi"'}
        self.assertEqual(tomllib.loads(m.render_toml(data)), data)

    def test_array_of_strings(self):
        data = {"notify": ["/bin/echo", "ding", "dong"]}
        self.assertEqual(tomllib.loads(m.render_toml(data)), data)


class FrontmatterTests(unittest.TestCase):
    """YAML-like frontmatter parsing + the round-trip-able meta-comment encoding."""

    def test_strip_returns_body_and_dict(self):
        body, fm = m.strip_frontmatter("---\nfoo: bar\nbaz: 1\n---\nbody\n")
        self.assertEqual(body, "body\n")
        self.assertEqual(fm, {"foo": "bar", "baz": "1"})

    def test_strip_missing_returns_none_dict(self):
        body, fm = m.strip_frontmatter("no frontmatter here\n")
        self.assertIsNone(fm)
        self.assertEqual(body, "no frontmatter here\n")

    def test_meta_comment_roundtrip(self):
        fm = {"description": 'do a "thing" \\ safely', "argument-hint": "<arg>"}
        text = m.frontmatter_to_meta_comment(fm) + "rest\n"
        rest, parsed = m.meta_comment_to_frontmatter(text)
        self.assertEqual(rest, "rest\n")
        self.assertEqual(parsed, fm)

    def test_meta_comment_only_carries_supported_keys(self):
        # description + argument-hint round-trip; model + allowed-tools don't.
        fm = {"description": "d", "model": "opus", "allowed-tools": "Bash"}
        comment = m.frontmatter_to_meta_comment(fm)
        _, parsed = m.meta_comment_to_frontmatter(comment)
        self.assertEqual(parsed, {"description": "d"})
        self.assertNotIn("model", comment)
        self.assertNotIn("allowed-tools", comment)


class FencedBlockTests(unittest.TestCase):
    """Migrator uses <!-- migrator:begin/end --> fenced blocks to round-trip
    content like Codex `instructions` or Claude `outputStyle` files."""

    def test_encode_then_extract(self):
        text = "preamble\n" + m.fenced_block("outputStyle", "concise", "Be terse.")
        cleaned, body = m.extract_fenced(text, "outputStyle")
        self.assertEqual(body, "Be terse.")
        self.assertNotIn("migrator:begin", cleaned)

    def test_extract_missing_returns_none(self):
        cleaned, body = m.extract_fenced("nothing here", "outputStyle")
        self.assertIsNone(body)
        self.assertEqual(cleaned, "nothing here")

    def test_only_first_match_of_kind_returned(self):
        text = (m.fenced_block("k", "a", "first") +
                m.fenced_block("k", "b", "second"))
        _, body = m.extract_fenced(text, "k")
        self.assertEqual(body, "first")


class EffortMappingTests(unittest.TestCase):
    def test_xhigh_round_trips_one_to_one(self):
        # Both tools natively support `xhigh` (Claude Code 2.1+; Codex).
        self.assertEqual(m.EFFORT_C2X["xhigh"], "xhigh")
        self.assertEqual(m.EFFORT_X2C["xhigh"], "xhigh")
        self.assertEqual(m.EFFORT_C2X["low"], "low")

    def test_claude_legacy_max_maps_to_xhigh(self):
        # `max` is the pre-2.1 Claude name for today's `xhigh`.
        self.assertEqual(m.EFFORT_C2X["max"], "xhigh")
        self.assertEqual(m._codex_effort_to_claude("xhigh"), "xhigh")

    def test_codex_minimal_maps_to_low(self):
        # Codex `minimal` has no Claude equivalent; it collapses to `low`.
        self.assertEqual(m.EFFORT_X2C["minimal"], "low")
        self.assertEqual(m.EFFORT_X2C["high"], "high")
        self.assertEqual(m._codex_effort_to_claude("minimal"), "low")


class McpNormalizeTests(unittest.TestCase):
    def test_stdio_server_passes(self):
        report = m.Report("test")
        out = m._normalize_mcp_claude_to_codex(
            "foo", {"command": "x", "args": ["a"], "env": {"K": "v"}}, report)
        self.assertEqual(out, {"command": "x", "args": ["a"], "env": {"K": "v"}})

    def test_sse_server_skipped_with_report_note(self):
        report = m.Report("test")
        out = m._normalize_mcp_claude_to_codex(
            "foo", {"type": "sse", "url": "https://x"}, report)
        self.assertIsNone(out)
        self.assertTrue(any("sse" in s for s in report.skipped_unmappable))

    def test_command_missing_skipped(self):
        report = m.Report("test")
        out = m._normalize_mcp_claude_to_codex("foo", {}, report)
        self.assertIsNone(out)

    def test_codex_to_claude_injects_stdio_type(self):
        out = m._normalize_mcp_codex_to_claude({"command": "x", "args": ["a"]})
        self.assertEqual(out["type"], "stdio")
        self.assertEqual(out["command"], "x")


# ============================================================================
# Filesystem tests (real tmpdirs, no subprocesses)
# ============================================================================

class FsTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="migrate-test-"))
        self.src = self.tmp / "src"
        self.dst = self.tmp / "dst"
        self.src.mkdir()
        self.dst.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class CodexEffortTiersTests(FsTestBase):
    """Codex ~0.145 has first-class none/max/ultra tiers above/below the
    shared scale; Claude tops out at xhigh, pi has off…max."""

    def _codex_to_claude(self, effort):
        (self.src / "config.toml").write_text(
            f'model_reasoning_effort = "{effort}"\n')
        ctx = make_ctx(self.src, self.dst)
        m.tier_a_settings_codex_to_claude(ctx)
        p = self.dst / "settings.json"
        settings = json.loads(p.read_text()) if p.exists() else {}
        return settings, ctx

    def test_codex_max_and_ultra_collapse_to_xhigh_with_note(self):
        for effort in ("max", "ultra"):
            settings, ctx = self._codex_to_claude(effort)
            self.assertEqual(settings["effortLevel"], "xhigh")
            self.assertTrue(any("collapsed to xhigh" in n
                                for n in ctx.report.notes))

    def test_codex_none_effort_reported_not_dropped(self):
        settings, ctx = self._codex_to_claude("none")
        self.assertNotIn("effortLevel", settings)
        self.assertTrue(any("model_reasoning_effort" in s
                            for s in ctx.report.skipped_unmappable))

    def test_env_filters_reported_not_silently_ignored(self):
        # Codex 0.146+ keyed filters form; the migrator carries only `set`.
        (self.src / "config.toml").write_text(
            '[shell_environment_policy]\n'
            'set = { KEY = "v" }\n'
            'filters = { "AWS_*" = "exclude" }\n')
        ctx = make_ctx(self.src, self.dst)
        m.tier_a_settings_codex_to_claude(ctx)
        settings = json.loads((self.dst / "settings.json").read_text())
        self.assertEqual(settings["env"], {"KEY": "v"})
        self.assertTrue(any("filters" in s
                            for s in ctx.report.skipped_unmappable))

    def test_pi_max_and_off_round_trip_with_codex(self):
        # pi max ↔ codex max and pi off ↔ codex none are 1:1 now.
        self.assertEqual(m.PI_THINKING_TO_CODEX["max"], "max")
        self.assertEqual(m.PI_THINKING_TO_CODEX["off"], "none")
        self.assertEqual(m.CODEX_EFFORT_TO_PI["max"], "max")
        self.assertEqual(m.CODEX_EFFORT_TO_PI["none"], "off")
        self.assertEqual(m.CODEX_EFFORT_TO_PI["ultra"], "max")

    def test_codex_ultra_to_pi_max_with_note(self):
        (self.src / "config.toml").write_text(
            'model_reasoning_effort = "ultra"\n')
        ctx = make_ctx(self.src, self.dst)
        m.run_codex_to_pi(ctx, lossy_decisions={})
        settings = json.loads((self.dst / "settings.json").read_text())
        self.assertEqual(settings["defaultThinkingLevel"], "max")
        self.assertTrue(any("ultra" in n for n in ctx.report.notes))

    def test_session_end_hook_now_shared_with_codex(self):
        (self.src / "settings.json").write_text(json.dumps({
            "hooks": {"SessionEnd": [{"hooks": [
                {"type": "command", "command": "./bye.sh"}]}]},
        }))
        ctx = make_ctx(self.src, self.dst)
        m._apply_claude_notify_hook(ctx)
        hooks = json.loads((self.dst / "hooks.json").read_text())["hooks"]
        self.assertEqual(hooks["SessionEnd"][0]["hooks"][0]["command"],
                         "./bye.sh")

    def test_protected_allow_prefix_rules_are_warned(self):
        (self.src / "settings.json").write_text(json.dumps({
            "permissions": {"allow": ["Bash(npm run build:*)",
                                      "Bash(git status:*)"],
                            "deny": ["Bash(rm -rf:*)"]},
        }))
        ctx = make_ctx(self.src, self.dst)
        m._apply_claude_permissions(ctx)
        # npm is on Codex's protected-prefix list (allow rules get
        # stripped by its 0.145 one-time migration); git is not, and
        # protected DENY rules are fine.
        notes = " ".join(ctx.report.notes)
        self.assertIn("npm run build", notes)
        self.assertNotIn("git status", notes)
        self.assertNotIn("rm -rf", notes)



class TierASettingsClaudeToCodexTests(FsTestBase):
    def test_all_clean_fields_translate(self):
        (self.src / "settings.json").write_text(json.dumps({
            "model": "claude-opus",
            "mcpServers": {"foo": {"command": "fooserver", "args": ["--x"]}},
            "env": {"API_KEY": "secret"},
            "effortLevel": "max",  # legacy alias for xhigh
        }))
        ctx = make_ctx(self.src, self.dst)
        m.tier_a_settings_claude_to_codex(ctx)

        cfg = tomllib.loads((self.dst / "config.toml").read_text())
        self.assertEqual(cfg["model"], "claude-opus")
        self.assertEqual(cfg["mcp_servers"]["foo"]["command"], "fooserver")
        self.assertEqual(cfg["shell_environment_policy"]["set"]["API_KEY"], "secret")
        self.assertEqual(cfg["model_reasoning_effort"], "xhigh")

    def test_xhigh_effort_passes_through(self):
        # Claude Code 2.1+ and Codex share `xhigh`, so it maps 1:1.
        (self.src / "settings.json").write_text(json.dumps({"effortLevel": "xhigh"}))
        ctx = make_ctx(self.src, self.dst)
        m.tier_a_settings_claude_to_codex(ctx)
        cfg = tomllib.loads((self.dst / "config.toml").read_text())
        self.assertEqual(cfg["model_reasoning_effort"], "xhigh")

    def test_unmappable_keys_are_reported(self):
        (self.src / "settings.json").write_text(json.dumps({
            "statusLine": {"type": "command", "command": "echo hi"},
            "theme": "dark",
        }))
        ctx = make_ctx(self.src, self.dst)
        m.tier_a_settings_claude_to_codex(ctx)
        self.assertTrue(any("statusLine" in s for s in ctx.report.skipped_unmappable))
        self.assertTrue(any("theme" in s for s in ctx.report.skipped_unmappable))


class TierASettingsCodexToClaudeTests(FsTestBase):
    def test_all_clean_fields_translate(self):
        (self.src / "config.toml").write_text(
            'model = "gpt-5"\n'
            'model_reasoning_effort = "minimal"\n'
            '[mcp_servers.foo]\n'
            'command = "fooserver"\n'
            'args = ["--x"]\n'
            '[shell_environment_policy]\n'
            'set = { API_KEY = "secret" }\n'
        )
        ctx = make_ctx(self.src, self.dst)
        m.tier_a_settings_codex_to_claude(ctx)

        s = json.loads((self.dst / "settings.json").read_text())
        mcp = json.loads((self.dst / "mcp.json").read_text())
        self.assertEqual(s["model"], "gpt-5")
        self.assertEqual(mcp["mcpServers"]["foo"]["command"], "fooserver")
        self.assertEqual(mcp["mcpServers"]["foo"]["type"], "stdio")
        self.assertEqual(s["env"]["API_KEY"], "secret")
        self.assertEqual(s["effortLevel"], "low")

    def test_xhigh_effort_passes_through(self):
        # `xhigh` is a native Claude effortLevel (2.1+), so it survives the trip.
        (self.src / "config.toml").write_text(
            'model = "gpt-5"\nmodel_reasoning_effort = "xhigh"\n')
        ctx = make_ctx(self.src, self.dst)
        m.tier_a_settings_codex_to_claude(ctx)
        s = json.loads((self.dst / "settings.json").read_text())
        self.assertEqual(s["effortLevel"], "xhigh")

    def test_project_scope_mcp_writes_project_root_mcp_json(self):
        project = self.tmp / "project"
        codex = project / ".codex"
        claude = project / ".claude"
        codex.mkdir(parents=True)
        claude.mkdir()
        (codex / "config.toml").write_text(
            '[mcp_servers.foo]\ncommand = "fooserver"\n')

        ctx = make_ctx(
            codex, claude,
            src_doc=project / "AGENTS.md",
            dst_doc=project / "CLAUDE.md",
        )
        m.tier_a_settings_codex_to_claude(ctx)

        self.assertFalse((claude / "settings.json").exists())
        data = json.loads((project / ".mcp.json").read_text())
        self.assertEqual(data["mcpServers"]["foo"]["command"], "fooserver")

    def test_project_agents_md_import_is_used(self):
        project = self.tmp / "project"
        codex = project / ".codex"
        claude = project / ".claude"
        codex.mkdir(parents=True)
        claude.mkdir()
        (project / "AGENTS.md").write_text("# Existing Codex guide\n")

        ctx = make_ctx(
            codex, claude,
            src_doc=project / "AGENTS.md",
            dst_doc=project / "CLAUDE.md",
        )
        m.tier_a_docs_codex_to_claude(ctx)

        # Claude Code 2.1.277+ reads AGENTS.md itself when no CLAUDE.md
        # exists — nothing is written, the report says why.
        self.assertFalse((project / "CLAUDE.md").exists())
        self.assertTrue(any("natively" in n for n in ctx.report.notes))

        # An existing CLAUDE.md shadows AGENTS.md, so it gets the @import
        # (once — rerunning must not duplicate it).
        (project / "CLAUDE.md").write_text("# Mine\n")
        for _ in range(2):
            m.tier_a_docs_codex_to_claude(make_ctx(
                codex, claude, src_doc=project / "AGENTS.md",
                dst_doc=project / "CLAUDE.md"))
        self.assertEqual((project / "CLAUDE.md").read_text(),
                         "# Mine\n\n@AGENTS.md\n")

    def test_developer_instructions_force_claude_md_with_import(self):
        project = self.tmp / "project"
        codex = project / ".codex"
        codex.mkdir(parents=True)
        (project / "AGENTS.md").write_text("# Guide\n")
        (codex / "config.toml").write_text('developer_instructions = "Be terse."\n')
        ctx = make_ctx(codex, project / ".claude",
                       src_doc=project / "AGENTS.md",
                       dst_doc=project / "CLAUDE.md")
        m.tier_a_docs_codex_to_claude(ctx)
        text = (project / "CLAUDE.md").read_text()
        self.assertTrue(text.startswith("@AGENTS.md\n"))
        self.assertIn("Be terse.", text)


class CommandsRoundTripTests(FsTestBase):
    """Verify round-trip preservation of supported frontmatter keys."""

    def test_description_and_argument_hint_round_trip(self):
        cmds = self.src / "commands"
        cmds.mkdir()
        (cmds / "x.md").write_text(
            "---\ndescription: do things\nargument-hint: <x>\n---\nbody text\n")

        ctx_c2x = make_ctx(self.src, self.dst)
        m.tier_a_commands_to_prompts(ctx_c2x)

        # Now go back: dst (with prompts) → dst2 (which gets commands).
        dst2 = self.tmp / "dst2"
        dst2.mkdir()
        ctx_x2c = make_ctx(self.dst, dst2)
        m.tier_a_prompts_to_commands(ctx_x2c)

        result = (dst2 / "commands" / "x.md").read_text()
        body, fm = m.strip_frontmatter(result)
        self.assertEqual(fm, {"description": "do things", "argument-hint": "<x>"})
        self.assertEqual(body.strip(), "body text")

    def test_unsupported_frontmatter_keys_noted(self):
        cmds = self.src / "commands"
        cmds.mkdir()
        (cmds / "foo.md").write_text(
            "---\ndescription: D\nmodel: opus\nallowed-tools: Bash\n---\nbody\n")

        ctx = make_ctx(self.src, self.dst)
        m.tier_a_commands_to_prompts(ctx)

        # description becomes native Codex prompt frontmatter;
        # model + allowed-tools have no prompt equivalent.
        out = (self.dst / "prompts" / "foo.md").read_text()
        _, parsed = m.strip_frontmatter(out)
        self.assertEqual(parsed, {"description": "D"})
        self.assertNotIn("allowed-tools", out)
        self.assertTrue(any("model" in n and "allowed-tools" in n
                            for n in ctx.report.notes))

    def test_legacy_meta_comment_prompts_still_convert(self):
        # Prompts written by older migrator versions carry frontmatter in a
        # migrator:meta comment instead of native frontmatter.
        prompts = self.src / "prompts"
        prompts.mkdir()
        (prompts / "old.md").write_text(
            '<!-- migrator:meta json={"description": "legacy"} -->\nbody\n')
        ctx = make_ctx(self.src, self.dst)
        m.tier_a_prompts_to_commands(ctx)

        body, fm = m.strip_frontmatter(
            (self.dst / "commands" / "old.md").read_text())
        self.assertEqual(fm, {"description": "legacy"})
        self.assertEqual(body.strip(), "body")


class TierBPermissionsToSandboxTests(FsTestBase):
    """Verify the heuristic that maps Claude's per-tool patterns to Codex's
    coarse sandbox modes. Round-trip is not exact (lossy by design)."""

    def _run(self, permissions):
        (self.src / "settings.json").write_text(
            json.dumps({"permissions": permissions}))
        ctx = make_ctx(self.src, self.dst)
        m._apply_claude_permissions(ctx)
        return tomllib.loads((self.dst / "config.toml").read_text())

    def test_bash_star_with_no_deny_is_full_access(self):
        cfg = self._run({"allow": ["Bash(*)"]})
        self.assertEqual(cfg["approval_policy"], "never")
        self.assertEqual(cfg["sandbox_mode"], "danger-full-access")

    def test_reads_only_is_read_only_sandbox(self):
        cfg = self._run({"allow": ["Read(*)"]})
        self.assertEqual(cfg["sandbox_mode"], "read-only")

    def test_write_patterns_become_writable_roots(self):
        cfg = self._run({"allow": ["Read(*)", "Write(./src/**)",
                                   "Write(./tests/**)"]})
        roots = cfg["sandbox_workspace_write"]["writable_roots"]
        self.assertIn("./src", roots)
        self.assertIn("./tests", roots)

    def test_webfetch_deny_disables_network(self):
        cfg = self._run({"allow": ["Read(*)", "Write(./src/**)"],
                         "deny": ["WebFetch(*)"]})
        self.assertFalse(cfg["sandbox_workspace_write"]["network_access"])


class TierBSandboxToPermissionsTests(FsTestBase):
    def _run(self, toml_body):
        (self.src / "config.toml").write_text(toml_body)
        ctx = make_ctx(self.src, self.dst)
        m._apply_codex_sandbox(ctx)
        return json.loads((self.dst / "settings.json").read_text())

    def test_danger_full_expands_to_wildcards(self):
        s = self._run('sandbox_mode = "danger-full-access"\n')
        self.assertIn("Bash(*)", s["permissions"]["allow"])

    def test_read_only_denies_writes_and_bash(self):
        s = self._run('sandbox_mode = "read-only"\n')
        self.assertIn("Read(*)", s["permissions"]["allow"])
        self.assertIn("Write(*)", s["permissions"]["deny"])
        self.assertIn("Bash(*)", s["permissions"]["deny"])

    def test_workspace_write_with_roots_and_no_network(self):
        s = self._run(
            'sandbox_mode = "workspace-write"\n'
            '[sandbox_workspace_write]\n'
            'writable_roots = ["./src", "./tests"]\n'
            'network_access = false\n'
        )
        self.assertIn("Write(./src/**)", s["permissions"]["allow"])
        self.assertIn("Write(./tests/**)", s["permissions"]["allow"])
        self.assertIn("WebFetch(*)", s["permissions"]["deny"])


class PrefixRulesTests(FsTestBase):
    """Claude Bash() permission patterns ↔ Codex Starlark prefix rules."""

    def test_bash_rules_become_prefix_rules(self):
        (self.src / "settings.json").write_text(json.dumps({
            "permissions": {
                "allow": ["Bash(git commit:*)", "Bash(npm run build:*)",
                          "Read(*)"],
                "ask": ["Bash(git push:*)"],
                "deny": ["Bash(rm -rf:*)"],
            }
        }))
        ctx = make_ctx(self.src, self.dst)
        m._apply_claude_permissions(ctx)

        rules = (self.dst / "rules" / "default.rules").read_text()
        self.assertIn(
            'prefix_rule(pattern=["git", "commit"], decision="allow")', rules)
        self.assertIn(
            'prefix_rule(pattern=["npm", "run", "build"], decision="allow")',
            rules)
        self.assertIn(
            'prefix_rule(pattern=["git", "push"], decision="prompt")', rules)
        self.assertIn(
            'prefix_rule(pattern=["rm", "-rf"], decision="forbidden")', rules)
        # Read() isn't a shell command — no prefix rule for it.
        self.assertNotIn("Read", rules)

    def test_existing_smart_approval_rules_are_appended_not_replaced(self):
        (self.dst / "rules").mkdir()
        (self.dst / "rules" / "default.rules").write_text(
            'prefix_rule(pattern=["vercel", "deploy"], decision="allow")\n')
        (self.src / "settings.json").write_text(json.dumps({
            "permissions": {"allow": ["Bash(git status:*)"]}
        }))
        ctx = make_ctx(self.src, self.dst)
        m._apply_claude_permissions(ctx)

        rules = (self.dst / "rules" / "default.rules").read_text()
        self.assertIn('pattern=["vercel", "deploy"]', rules)
        self.assertIn('pattern=["git", "status"]', rules)

    def test_prefix_rules_become_claude_permissions(self):
        (self.src / "rules").mkdir()
        (self.src / "rules" / "default.rules").write_text(
            'prefix_rule(pattern=["npm", "run", "build"], decision="allow")\n'
            'prefix_rule(\n'
            '    pattern = ["gh", "pr", "view"],\n'
            '    decision = "prompt",\n'
            '    justification = "PR views need approval",\n'
            ')\n'
            'prefix_rule(pattern=["rm"], decision="forbidden")\n'
            'prefix_rule(pattern=["gh", ["view", "list"]])\n')
        ctx = make_ctx(self.src, self.dst)
        m._apply_codex_rules(ctx)

        perms = json.loads(
            (self.dst / "settings.json").read_text())["permissions"]
        self.assertIn("Bash(npm run build:*)", perms["allow"])
        self.assertIn("Bash(gh pr view:*)", perms["ask"])
        self.assertIn("Bash(rm:*)", perms["deny"])
        # Union pattern elements can't be translated — noted instead.
        self.assertTrue(any("union" in n for n in ctx.report.notes))

    def test_round_trip_preserves_rules(self):
        (self.src / "settings.json").write_text(json.dumps({
            "permissions": {"allow": ["Bash(git commit:*)"]}
        }))
        mid = self.tmp / "mid"
        mid.mkdir()
        m._apply_claude_permissions(make_ctx(self.src, mid))
        ctx_back = make_ctx(mid, self.dst)
        m._apply_codex_rules(ctx_back)
        perms = json.loads(
            (self.dst / "settings.json").read_text())["permissions"]
        self.assertIn("Bash(git commit:*)", perms["allow"])


class McpHttpTransportTests(FsTestBase):
    """Codex speaks streamable HTTP MCP now — URL servers carry over."""

    def test_claude_http_server_maps_to_codex_url(self):
        rep = m.Report(direction="t")
        out = m._normalize_mcp_claude_to_codex(
            "gh", {"type": "http", "url": "https://x.test/mcp",
                   "headers": {"Authorization": "Bearer t"}}, rep)
        self.assertEqual(out["url"], "https://x.test/mcp")
        self.assertEqual(out["http_headers"]["Authorization"], "Bearer t")

    def test_cursor_untyped_url_server_maps_to_codex(self):
        # Cursor omits `type` for remote servers; a bare url means HTTP.
        rep = m.Report(direction="t")
        out = m._normalize_mcp_claude_to_codex(
            "r", {"url": "https://r.test/mcp"}, rep)
        self.assertEqual(out, {"url": "https://r.test/mcp"})

    def test_sse_and_ws_still_skipped_for_codex(self):
        rep = m.Report(direction="t")
        self.assertIsNone(m._normalize_mcp_claude_to_codex(
            "s", {"type": "sse", "url": "https://s.test"}, rep))
        self.assertIsNone(m._normalize_mcp_claude_to_codex(
            "w", {"type": "ws", "url": "wss://w.test"}, rep))
        self.assertEqual(len(rep.skipped_unmappable), 2)

    def test_codex_url_server_maps_to_claude_http(self):
        out = m._normalize_mcp_codex_to_claude(
            {"url": "https://x.test/mcp",
             "http_headers": {"X-K": "v"}})
        self.assertEqual(out["type"], "http")
        self.assertEqual(out["url"], "https://x.test/mcp")
        self.assertEqual(out["headers"], {"X-K": "v"})

    def test_codex_url_server_maps_to_cursor(self):
        out = m._native_mcp_from_codex(
            "x", {"url": "https://x.test/mcp"})
        self.assertEqual(out, {"url": "https://x.test/mcp"})


class TierBHooksNotifyTests(FsTestBase):
    def test_claude_hooks_split_between_hooks_json_and_notify(self):
        (self.src / "settings.json").write_text(json.dumps({
            "hooks": {
                "Notification": [{"hooks": [
                    {"type": "command", "command": "say hello"}
                ]}],
                "PreToolUse": [{"matcher": "Bash", "hooks": [
                    {"type": "command", "command": "echo pre", "timeout": 30}
                ]}],
                "FileChanged": [{"hooks": [
                    {"type": "command", "command": "echo changed"}
                ]}],
            }
        }))
        ctx = make_ctx(self.src, self.dst)
        m._apply_claude_notify_hook(ctx)

        # Notification → legacy notify argv (wrapped via /bin/sh -c).
        cfg = tomllib.loads((self.dst / "config.toml").read_text())
        self.assertEqual(cfg["notify"], ["/bin/sh", "-c", "say hello"])

        # PreToolUse translates near-verbatim into Codex hooks.json.
        hooks = json.loads((self.dst / "hooks.json").read_text())["hooks"]
        entry = hooks["PreToolUse"][0]
        self.assertEqual(entry["matcher"], "Bash")
        self.assertEqual(entry["hooks"][0]["command"], "echo pre")
        self.assertEqual(entry["hooks"][0]["timeout"], 30)

        # Claude-only events are reported, not silently dropped.
        self.assertTrue(any("FileChanged" in s
                            for s in ctx.report.skipped_unmappable))

    def test_codex_hooks_json_becomes_claude_hooks(self):
        (self.src / "hooks.json").write_text(json.dumps({
            "hooks": {
                "Stop": [{"hooks": [
                    {"type": "command", "command": "./done.sh"}
                ]}],
                "PostToolUse": [{"hooks": [
                    {"type": "command", "command": "fmt",
                     "commandWindows": "fmt.exe"}
                ]}],
            }
        }))
        ctx = make_ctx(self.src, self.dst)
        m._apply_codex_hooks(ctx)

        s = json.loads((self.dst / "settings.json").read_text())
        self.assertEqual(
            s["hooks"]["Stop"][0]["hooks"][0]["command"], "./done.sh")
        self.assertEqual(
            s["hooks"]["PostToolUse"][0]["hooks"][0]["command"], "fmt")
        # Windows command variants have no Claude equivalent — noted.
        self.assertTrue(any("commandWindows" in n for n in ctx.report.notes))

    def test_codex_notify_becomes_notification_hook(self):
        (self.src / "config.toml").write_text(
            'notify = ["/bin/echo", "ding"]\n')
        ctx = make_ctx(self.src, self.dst)
        m._apply_codex_notify(ctx)

        s = json.loads((self.dst / "settings.json").read_text())
        self.assertIn("Notification", s["hooks"])

    def test_notify_round_trip_unwraps_shell_wrapper(self):
        # claude→codex wraps hook commands as ["/bin/sh", "-c", CMD];
        # codex→claude must unwrap back to CMD, not " ".join() the argv.
        (self.src / "config.toml").write_text(
            'notify = ["/bin/sh", "-c", "say \\"all done\\""]\n')
        ctx = make_ctx(self.src, self.dst)
        m._apply_codex_notify(ctx)
        s = json.loads((self.dst / "settings.json").read_text())
        cmd = s["hooks"]["Notification"][0]["hooks"][0]["command"]
        self.assertEqual(cmd, 'say "all done"')

    def test_notify_argv_is_shell_quoted(self):
        (self.src / "config.toml").write_text(
            'notify = ["notify-send", "job done"]\n')
        ctx = make_ctx(self.src, self.dst)
        m._apply_codex_notify(ctx)
        s = json.loads((self.dst / "settings.json").read_text())
        cmd = s["hooks"]["Notification"][0]["hooks"][0]["command"]
        self.assertEqual(cmd, "notify-send 'job done'")


class TierBProfilesTests(FsTestBase):
    def test_profile_materializes_settings_with_xhigh_effort(self):
        (self.src / "config.toml").write_text(
            'model = "gpt-5"\n'
            '[profiles.deep]\n'
            'model_reasoning_effort = "xhigh"\n')
        ctx = make_ctx(self.src, self.dst)
        m._apply_codex_profiles(ctx)

        s = json.loads((self.dst / "profiles" / "deep.settings.json").read_text())
        self.assertEqual(s["model"], "gpt-5")  # inherited from base config
        self.assertEqual(s["effortLevel"], "xhigh")

    def test_file_based_profiles_are_read(self):
        # Codex 0.134+ keeps each profile in its own <name>.config.toml.
        (self.src / "config.toml").write_text('model = "gpt-5"\n')
        (self.src / "fast.config.toml").write_text(
            'model = "gpt-5-mini"\nmodel_reasoning_effort = "low"\n')
        ctx = make_ctx(self.src, self.dst)
        self.assertTrue(m._detect_codex_profiles(ctx))
        m._apply_codex_profiles(ctx)

        s = json.loads(
            (self.dst / "profiles" / "fast.settings.json").read_text())
        self.assertEqual(s["model"], "gpt-5-mini")
        self.assertEqual(s["effortLevel"], "low")


class TierBAgentsAndSkillsTests(FsTestBase):
    def test_subagent_becomes_codex_custom_agent(self):
        agents = self.src / "agents"
        agents.mkdir()
        (agents / "reviewer.md").write_text(
            "---\nname: reviewer\ndescription: Review code\n"
            "permissionMode: readOnly\nskills: release-notes\n"
            "tools: Read\ndisallowedTools: Bash\neffort: max\n---\nDo a review.\n")
        ctx = make_ctx(self.src, self.dst)
        m._apply_claude_agents(ctx)

        agent = tomllib.loads((self.dst / "agents" / "reviewer.toml").read_text())
        self.assertEqual(agent["name"], "reviewer")
        self.assertEqual(agent["description"], "Review code")
        self.assertEqual(agent["sandbox_mode"], "read-only")
        self.assertEqual(agent["model_reasoning_effort"], "xhigh")
        self.assertIn("Do a review.", agent["developer_instructions"])
        self.assertIn("$release-notes", agent["developer_instructions"])
        self.assertIn("Don't use these tools", agent["developer_instructions"])

    def test_subagent_xhigh_effort_maps_one_to_one(self):
        agents = self.src / "agents"
        agents.mkdir()
        (agents / "deep.md").write_text(
            "---\nname: deep\ndescription: Deep work\neffort: xhigh\n---\nThink hard.\n")
        ctx = make_ctx(self.src, self.dst)
        m._apply_claude_agents(ctx)
        agent = tomllib.loads((self.dst / "agents" / "deep.toml").read_text())
        self.assertEqual(agent["model_reasoning_effort"], "xhigh")

    def test_codex_custom_agent_becomes_claude_subagent(self):
        agents = self.src / "agents"
        agents.mkdir()
        (agents / "reviewer.toml").write_text(
            'name = "reviewer"\n'
            'description = "Review code"\n'
            'model = "gpt-5"\n'
            'model_reasoning_effort = "xhigh"\n'
            'sandbox_mode = "read-only"\n'
            'developer_instructions = "Do a review."\n'
        )
        ctx = make_ctx(self.src, self.dst)
        m.tier_a_codex_agents_to_claude(ctx)

        out = (self.dst / "agents" / "reviewer.md").read_text()
        body, fm = m.strip_frontmatter(out)
        self.assertEqual(fm["name"], "reviewer")
        self.assertEqual(fm["description"], "Review code")
        self.assertEqual(fm["model"], "gpt-5")
        self.assertEqual(fm["effort"], "xhigh")
        self.assertIn("Do a review.", body)
        self.assertIn("sandbox_mode", body)

    def test_skill_copies_verbatim_with_assets(self):
        # All three tools share the Agent Skills format, so skills are a
        # Tier A verbatim tree copy — frontmatter, body, and assets survive.
        sk = self.src / "skills" / "myskill"
        (sk / "scripts").mkdir(parents=True)
        skill_text = "---\nname: myskill\ndescription: Does things.\n---\nSkill content.\n"
        (sk / "SKILL.md").write_text(skill_text)
        (sk / "scripts" / "asset.txt").write_text("asset bytes")

        ctx = make_ctx(self.src, self.dst)
        m.tier_a_skills_copy(ctx)

        out = self.dst / "skills" / "myskill"
        self.assertEqual((out / "SKILL.md").read_text(), skill_text)
        self.assertEqual((out / "scripts" / "asset.txt").read_text(), "asset bytes")
        self.assertTrue(any("skills/myskill/" in s for s in ctx.report.migrated_clean))

    def test_codex_system_skills_are_not_migrated(self):
        # Codex keeps tool-managed skills under skills/.system/ — those
        # belong to the Codex install, not the user's config.
        sysdir = self.src / "skills" / ".system" / "builtin"
        sysdir.mkdir(parents=True)
        (sysdir / "SKILL.md").write_text("---\nname: builtin\n---\nBuiltin.\n")
        user = self.src / "skills" / "mine"
        user.mkdir(parents=True)
        (user / "SKILL.md").write_text("---\nname: mine\n---\nMine.\n")

        ctx = make_ctx(self.src, self.dst)
        m.tier_a_skills_copy(ctx)

        self.assertTrue((self.dst / "skills" / "mine" / "SKILL.md").exists())
        self.assertFalse((self.dst / "skills" / ".system").exists())

    def test_skill_round_trip_is_byte_identical(self):
        sk = self.src / "skills" / "rt"
        sk.mkdir(parents=True)
        text = "---\nname: rt\nallowed-tools: Bash(git:*)\n---\nBody.\n"
        (sk / "SKILL.md").write_text(text)

        mid = self.tmp / "mid"
        mid.mkdir()
        m.tier_a_skills_copy(make_ctx(self.src, mid))
        m.tier_a_skills_copy(make_ctx(mid, self.dst))

        self.assertEqual(
            (self.dst / "skills" / "rt" / "SKILL.md").read_text(), text)


# ============================================================================
# Plan-then-apply + backup + restore
# ============================================================================

class PlanModeTests(FsTestBase):
    def test_plan_records_writes_without_creating_files(self):
        (self.src / "settings.json").write_text(json.dumps({"model": "x"}))
        ctx = make_ctx(self.src, self.dst, plan_mode=True)
        m.tier_a_settings_claude_to_codex(ctx)

        self.assertIn(self.dst / "config.toml", ctx.planned_writes)
        self.assertFalse((self.dst / "config.toml").exists())

    def test_apply_writes(self):
        (self.src / "settings.json").write_text(json.dumps({"model": "x"}))
        ctx = make_ctx(self.src, self.dst)  # plan_mode=False
        m.tier_a_settings_claude_to_codex(ctx)
        self.assertTrue((self.dst / "config.toml").exists())


class BackupAndRestoreTests(FsTestBase):
    def test_perform_backup_writes_manifest_and_files(self):
        (self.dst / "settings.json").write_text('{"model": "original"}')

        ctx = make_ctx(self.src, self.dst)
        ctx.planned_writes = {
            self.dst / "settings.json",
            self.dst / "new_file.json",
        }
        backup_root = m.perform_backup(ctx)
        self.assertIsNotNone(backup_root)

        manifest = json.loads((backup_root / "manifest.json").read_text())
        entries = {e["relative"]: e for e in manifest["entries"]}
        self.assertTrue(entries["settings.json"]["existed_before"])
        self.assertFalse(entries["new_file.json"]["existed_before"])
        # The pre-migration content is in the backup byte-for-byte.
        self.assertEqual((backup_root / "settings.json").read_text(),
                         '{"model": "original"}')

    def test_full_migrate_then_restore_round_trip(self):
        # Pre-existing settings.json that the migration will modify.
        (self.dst / "settings.json").write_text('{"model": "original"}')

        ctx = make_ctx(self.src, self.dst)
        ctx.planned_writes = {
            self.dst / "settings.json",
            self.dst / "fresh.json",
        }
        backup_root = m.perform_backup(ctx)

        # Simulate the migration's effects.
        (self.dst / "settings.json").write_text('{"model": "modified"}')
        (self.dst / "fresh.json").write_text("{}")

        rc = m.restore_from_backup(
            backup_root, interactive=False, dry_run=False)
        self.assertEqual(rc, 0)

        # Pre-existing file restored byte-for-byte; freshly-created one gone.
        self.assertEqual((self.dst / "settings.json").read_text(),
                         '{"model": "original"}')
        self.assertFalse((self.dst / "fresh.json").exists())

    def test_report_file_can_be_backed_up_and_restored(self):
        (self.dst / "MIGRATION_REPORT.md").write_text("old report")
        ctx = make_ctx(self.src, self.dst)
        ctx.planned_writes = {self.dst / "MIGRATION_REPORT.md"}
        backup_root = m.perform_backup(ctx)

        (self.dst / "MIGRATION_REPORT.md").write_text("new report")
        rc = m.restore_from_backup(backup_root, interactive=False, dry_run=False)

        self.assertEqual(rc, 0)
        self.assertEqual((self.dst / "MIGRATION_REPORT.md").read_text(),
                         "old report")

    def test_backup_roots_are_unique(self):
        a = make_ctx(self.src, self.dst).backup_root
        b = make_ctx(self.src, self.dst).backup_root
        self.assertNotEqual(a, b)


# ============================================================================
# Cursor support
# ============================================================================

class CursorMcpTests(FsTestBase):
    def test_read_mcp_json(self):
        (self.src / "mcp.json").write_text(json.dumps({
            "mcpServers": {"foo": {"command": "fooserver", "args": ["--x"]}}
        }))
        servers = m.cursor_read_mcp(self.src)
        self.assertEqual(servers["foo"]["command"], "fooserver")

    def test_write_mcp_merges_existing(self):
        (self.dst / "mcp.json").write_text(json.dumps({
            "mcpServers": {"keep": {"command": "k"}}
        }))
        ctx = make_ctx(self.src, self.dst)
        m.cursor_write_mcp({"new": {"command": "n"}}, self.dst, ctx)
        data = json.loads((self.dst / "mcp.json").read_text())
        self.assertEqual(set(data["mcpServers"].keys()), {"keep", "new"})


class CursorRulesTests(FsTestBase):
    def test_mdc_round_trip_preserves_globs_and_alwaysapply(self):
        rules_dir = self.src / "rules"
        rules_dir.mkdir()
        (rules_dir / "react.mdc").write_text(
            "---\ndescription: React rules\nglobs: src/**/*.tsx\n"
            "alwaysApply: false\n---\nUse hooks.\n")
        (rules_dir / "general.mdc").write_text(
            "---\ndescription: General\nalwaysApply: true\n---\nBe concise.\n")

        rules = m.cursor_read_rules(self.src)
        # Order: directory listing is sorted, so general before react.
        names = sorted(r.name for r in rules)
        self.assertEqual(names, ["general", "react"])

        # Render to a fenced doc, parse back, write fresh rules — should
        # reproduce the originals.
        doc = m.cursor_rules_to_doc(rules)
        parsed = m.doc_to_cursor_rules(doc)
        # 2 fenced rules + possibly a default "migrated" if leftover text;
        # there's no leftover in this case.
        by_name = {r.name: r for r in parsed}
        self.assertIn("react", by_name)
        self.assertEqual(by_name["react"].globs, "src/**/*.tsx")
        self.assertFalse(by_name["react"].always_apply)
        self.assertEqual(by_name["general"].body, "Be concise.")
        self.assertTrue(by_name["general"].always_apply)

    def test_legacy_cursorrules_picked_up(self):
        # Simulate <project_root>/.cursorrules next to a .cursor/ dir.
        project_root = self.tmp / "proj"
        project_root.mkdir()
        cursor_root = project_root / ".cursor"
        cursor_root.mkdir()
        (project_root / ".cursorrules").write_text("Use 2-space indent.\n")

        rules = m.cursor_read_rules(cursor_root)
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0].name, "_cursorrules_legacy")
        self.assertIn("2-space", rules[0].body)

    def test_doc_with_leftover_becomes_default_rule(self):
        text = ("# Top-level notes\nBe nice.\n\n" +
                m.cursor_rules_to_doc([
                    m.CursorRule(name="r1", description="", globs=None,
                                 always_apply=True, body="rule one body")]))
        rules = m.doc_to_cursor_rules(text, default_name="leftover")
        names = {r.name for r in rules}
        self.assertEqual(names, {"r1", "leftover"})
        leftover = next(r for r in rules if r.name == "leftover")
        self.assertIn("Be nice", leftover.body)


class CursorToolPathsTests(unittest.TestCase):
    def test_cursor_paths_user_scope(self):
        p = m._tool_paths("cursor", "user", None)
        self.assertEqual(p["root"], Path.home() / ".cursor")
        self.assertIsNone(p["doc"])

    def test_cursor_paths_project_scope(self):
        p = m._tool_paths("cursor", "project", None)
        self.assertEqual(p["root"], Path.cwd() / ".cursor")
        self.assertEqual(p["doc"], Path.cwd() / ".cursorrules")

    def test_override_dir_short_circuits_scope(self):
        p = m._tool_paths("cursor", "user", "/tmp/somewhere")
        self.assertEqual(p["root"], Path("/tmp/somewhere"))


class CliTests(unittest.TestCase):
    def test_legacy_direction_flag_is_removed(self):
        with mock.patch.object(sys, "argv", ["migrate.py", "--direction", "claude-to-codex"]), \
             mock.patch.object(sys, "stderr", io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                m.main()
        self.assertEqual(cm.exception.code, 2)


class CursorDirectionDriversTests(FsTestBase):
    def test_claude_to_cursor_creates_rules_and_mcp(self):
        (self.src / "settings.json").write_text(json.dumps({
            "mcpServers": {"foo": {"command": "fooserver"}}
        }))
        (self.src / "CLAUDE.md").write_text("# Be concise\n")

        ctx = make_ctx(self.src, self.dst)
        m.run_claude_to_cursor(ctx, {})

        self.assertTrue((self.dst / "mcp.json").exists())
        mdc = list((self.dst / "rules").glob("*.mdc"))
        self.assertEqual(len(mdc), 1)
        self.assertIn("Be concise", mdc[0].read_text())

    def test_cursor_to_claude_round_trips_rules(self):
        rules_dir = self.src / "rules"
        rules_dir.mkdir()
        (rules_dir / "r1.mdc").write_text(
            "---\ndescription: R1\nglobs: src/**\nalwaysApply: false\n---\n"
            "Rule one.\n")
        (self.src / "mcp.json").write_text(json.dumps({
            "mcpServers": {"foo": {"command": "fooserver"}}}))

        ctx = make_ctx(self.src, self.dst)
        m.run_cursor_to_claude(ctx, {})

        rule_text = (self.dst / "rules" / "r1.md").read_text()
        self.assertIn("paths: src/**", rule_text)
        self.assertIn("Rule one.", rule_text)
        mcp = json.loads((self.dst / "mcp.json").read_text())
        self.assertEqual(mcp["mcpServers"]["foo"]["type"], "stdio")

    def test_cursor_to_codex_filters_non_stdio_mcp(self):
        (self.src / "mcp.json").write_text(json.dumps({
            "mcpServers": {
                "ok":  {"command": "x"},
                "bad": {"type": "sse", "url": "https://x"},
            }
        }))
        ctx = make_ctx(self.src, self.dst)
        m.run_cursor_to_codex(ctx, {})

        cfg = tomllib.loads((self.dst / "config.toml").read_text())
        self.assertIn("ok", cfg["mcp_servers"])
        self.assertNotIn("bad", cfg["mcp_servers"])
        self.assertTrue(any("sse" in s for s in ctx.report.skipped_unmappable))

    def test_codex_to_cursor_translates_mcp_and_docs(self):
        (self.src / "config.toml").write_text(
            'model = "gpt-5"\n'
            '[mcp_servers.foo]\ncommand = "fooserver"\n'
        )
        (self.src / "AGENTS.md").write_text("# Test rules\n")
        ctx = make_ctx(self.src, self.dst)
        m.run_codex_to_cursor(ctx, {})

        data = json.loads((self.dst / "mcp.json").read_text())
        self.assertEqual(data["mcpServers"]["foo"]["command"], "fooserver")
        mdcs = list((self.dst / "rules").glob("*.mdc"))
        self.assertEqual(len(mdcs), 1)


class CursorNativeTargetsTests(FsTestBase):
    """Cursor-bound translations against Cursor 2.4+ native runtimes:
    claude agents → .cursor/agents/*.md subagents (Tier B), and claude
    commands / codex prompts → slash-invocable Cursor skills (Tier A)."""

    def test_agents_become_native_cursor_subagents(self):
        agents = self.src / "agents"
        agents.mkdir()
        (agents / "reviewer.md").write_text(
            "---\ndescription: Code reviewer\nmodel: claude-opus-4-8\n"
            "effort: high\ntools: Read, Grep\n---\nReview carefully.\n")
        ctx = make_ctx(self.src, self.dst)
        m._apply_claude_agents_cursor(ctx)

        out = (self.dst / "agents" / "reviewer.md").read_text()
        body, fm = m.strip_frontmatter(out)
        self.assertEqual(fm.get("name"), "reviewer")
        self.assertEqual(fm.get("description"), "Code reviewer")
        # effort folds into Cursor's model bracket syntax.
        self.assertEqual(fm.get("model"), "claude-opus-4-8[effort=high]")
        self.assertIn("Review carefully", body)
        # tools has no Cursor field — dropped with an in-body note.
        self.assertIn("`tools`", body)

    def test_readonly_permission_mode_maps_to_cursor_readonly(self):
        agents = self.src / "agents"
        agents.mkdir()
        (agents / "scout.md").write_text(
            "---\ndescription: Scout\npermissionMode: plan\n---\nLook around.\n")
        ctx = make_ctx(self.src, self.dst)
        m._apply_claude_agents_cursor(ctx)
        _, fm = m.strip_frontmatter(
            (self.dst / "agents" / "scout.md").read_text())
        self.assertEqual(fm.get("readonly"), "true")

    def test_commands_become_slash_invocable_cursor_skills(self):
        cmds = self.src / "commands"
        cmds.mkdir()
        (cmds / "foo.md").write_text(
            "---\ndescription: Do foo\nargument-hint: [target]\n---\nFoo body.\n")
        ctx = make_ctx(self.src, self.dst)
        m.tier_a_commands_to_cursor_skills(ctx, "commands", "commands")

        out = (self.dst / "skills" / "foo" / "SKILL.md").read_text()
        body, fm = m.strip_frontmatter(out)
        self.assertEqual(fm.get("name"), "foo")
        self.assertEqual(fm.get("description"), "Do foo")
        self.assertEqual(fm.get("disable-model-invocation"), "true")
        self.assertIn("Foo body", body)
        # argument-hint survives via the migrator meta comment.
        self.assertIn("argument-hint", out)

    def test_codex_prompts_become_cursor_skills(self):
        prompts = self.src / "prompts"
        prompts.mkdir()
        (prompts / "summarize.md").write_text("Summarize this.\n")
        ctx = make_ctx(self.src, self.dst)
        m.tier_a_commands_to_cursor_skills(ctx, "prompts", "prompts")

        out = (self.dst / "skills" / "summarize" / "SKILL.md").read_text()
        body, fm = m.strip_frontmatter(out)
        # No source description → falls back to the slash-command name.
        self.assertIn("summarize", fm["description"].lower())
        self.assertEqual(fm["disable-model-invocation"], "true")
        self.assertIn("Summarize this.", body)

    def test_cursor_agents_round_trip_to_claude(self):
        agents = self.src / "agents"
        agents.mkdir()
        (agents / "helper.md").write_text(
            "---\nname: helper\ndescription: Helps out\n"
            "model: claude-opus-4-8[effort=high]\nis_background: true\n"
            "readonly: true\n---\nHelp with things.\n")
        ctx = make_ctx(self.src, self.dst)
        m.tier_a_cursor_agents_to_claude(ctx)

        out = (self.dst / "agents" / "helper.md").read_text()
        body, fm = m.strip_frontmatter(out)
        self.assertEqual(fm.get("name"), "helper")
        self.assertEqual(fm.get("model"), "claude-opus-4-8")
        self.assertEqual(fm.get("effort"), "high")
        self.assertEqual(fm.get("background"), "true")
        self.assertIn("Help with things.", body)
        # readonly has no Claude field — kept as a review note.
        self.assertIn("readonly", body)


class CursorModelBracketTests(unittest.TestCase):
    """Cursor's bracket syntax takes arbitrary id=value params now
    (effort/context/fast, comma-combined, or empty [] to pin a variant)."""

    def test_effort_extracted_and_extras_reported(self):
        model_id, effort, extras = m._parse_cursor_model(
            "claude-opus-5[effort=high,context=300k]")
        self.assertEqual(model_id, "claude-opus-5")
        self.assertEqual(effort, "high")
        self.assertEqual(extras, ["context=300k"])

    def test_empty_brackets_pin_standard_variant(self):
        model_id, effort, extras = m._parse_cursor_model("composer-2.5[]")
        self.assertEqual((model_id, effort, extras),
                         ("composer-2.5", None, []))

    def test_fast_param_flagged_not_silently_dropped(self):
        agents = self.tmp_src()
        (agents / "a.md").write_text(
            "---\ndescription: A\nmodel: composer-2.5[fast=false]\n---\nGo.\n")
        specs = m._agents_read_cursor(agents.parent)
        self.assertEqual(specs[0].model, "composer-2.5")
        self.assertTrue(any("fast=false" in d for d in specs[0].dropped))

    def tmp_src(self):
        import tempfile
        root = Path(tempfile.mkdtemp(prefix="migrate-test-")) / "agents"
        root.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, root.parent, True)
        return root


class CursorHooksTests(FsTestBase):
    def test_claude_hooks_translate_to_cursor_hooks_json(self):
        (self.src / "settings.json").write_text(json.dumps({
            "hooks": {
                "PreToolUse": [{"matcher": "Bash",
                                "hooks": [{"type": "command",
                                           "command": "./check.sh",
                                           "timeout": 30}]}],
                "Notification": [{"hooks": [{"type": "command",
                                             "command": "notify-send hi"}]}],
            },
        }))
        ctx = make_ctx(self.src, self.dst)
        m._apply_claude_hooks_cursor(ctx)

        data = json.loads((self.dst / "hooks.json").read_text())
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["hooks"]["preToolUse"][0]["command"], "./check.sh")
        self.assertEqual(data["hooks"]["preToolUse"][0]["timeout"], 30)
        # Notification has no Cursor event — reported, not written.
        self.assertNotIn("notification", {k.lower() for k in data["hooks"]})
        self.assertTrue(any("Notification" in s
                            for s in ctx.report.skipped_unmappable))
        # Cursor CLI 2026.10 matchers name tool *types*: Bash → Shell.
        self.assertEqual(data["hooks"]["preToolUse"][0]["matcher"], "Shell")
        self.assertFalse(any("matcher" in n for n in ctx.report.notes))

    def test_cursor_hooks_translate_to_claude_settings(self):
        (self.src / "hooks.json").write_text(json.dumps({
            "version": 1,
            "hooks": {
                "stop": [{"command": "./done.sh"}],
                "beforeShellExecution": [{"command": "./guard.sh"}],
                "preToolUse": [{"command": "./ask.py", "type": "prompt"}],
            },
        }))
        ctx = make_ctx(self.src, self.dst)
        m._apply_cursor_hooks(ctx)

        settings = json.loads((self.dst / "settings.json").read_text())
        stop = settings["hooks"]["Stop"][0]["hooks"][0]
        self.assertEqual(stop, {"type": "command", "command": "./done.sh"})
        # Cursor-only event dropped with a report entry.
        self.assertTrue(any("beforeShellExecution" in s
                            for s in ctx.report.skipped_unmappable))
        # prompt-type hooks aren't translatable.
        self.assertNotIn("PreToolUse", settings["hooks"])
        self.assertTrue(any("prompt-type" in n for n in ctx.report.notes))


class CursorTierBIntegrationTests(FsTestBase):
    """End-to-end: a claude→cursor run with agents/skills/commands present.
    Agents/commands should appear under migrated_lossy (when accepted),
    skills under migrated_clean (Tier A), and none of them also under
    skipped_unmappable as Tier C."""

    def test_accepted_tier_b_doesnt_double_count_as_tier_c(self):
        (self.src / "settings.json").write_text("{}")
        for sub in ("agents", "skills/sk1", "commands"):
            (self.src / sub).mkdir(parents=True)
        (self.src / "agents" / "a.md").write_text("agent body")
        (self.src / "skills" / "sk1" / "SKILL.md").write_text("skill body")
        (self.src / "commands" / "c.md").write_text("cmd body")

        ctx = make_ctx(self.src, self.dst)
        m.run_claude_to_cursor(ctx, lossy_decisions={
            "agents_cursor": True,
        })

        # Agents lossy; skills and commands copied cleanly as Tier A.
        joined = " ".join(ctx.report.migrated_lossy)
        self.assertIn("agents/a.md", joined)
        clean = " ".join(ctx.report.migrated_clean)
        self.assertIn("skills/sk1/", clean)
        self.assertIn("commands/c.md", clean)
        self.assertTrue(
            (self.dst / "skills" / "sk1" / "SKILL.md").exists())
        self.assertTrue(
            (self.dst / "skills" / "c" / "SKILL.md").exists())

        # And NOT reported as "no equivalent" under unmappable.
        unmappable = " ".join(ctx.report.skipped_unmappable)
        self.assertNotIn("agents/", unmappable)
        self.assertNotIn("skills/", unmappable)
        self.assertNotIn("commands/", unmappable)

    def test_declined_tier_b_appears_under_skipped_by_user(self):
        (self.src / "agents").mkdir()
        (self.src / "agents" / "r.md").write_text("x")
        ctx = make_ctx(self.src, self.dst)
        m.run_claude_to_cursor(ctx, lossy_decisions={"agents_cursor": False})

        joined = " ".join(ctx.report.skipped_by_user)
        self.assertIn("agents/ → .cursor/agents/*.md", joined)
        # Still not double-counted as unmappable.
        self.assertNotIn("agents/",
                         " ".join(ctx.report.skipped_unmappable))


class JsoncTests(unittest.TestCase):
    def test_comments_and_trailing_commas_stripped(self):
        text = ('{\n  // line comment\n  "a": 1, /* block */\n'
                '  "url": "https://x/y", // not a comment inside string\n'
                '  "b": [1, 2,],\n}\n')
        data = json.loads(m._strip_jsonc(text))
        self.assertEqual(data, {"a": 1, "url": "https://x/y", "b": [1, 2]})


class OpencodeMcpTests(FsTestBase):
    def test_local_and_remote_round_trip(self):
        rep = m.Report(direction="t")
        native_local = {"type": "stdio", "command": "srv", "args": ["-v"],
                        "env": {"K": "v"}}
        oc = m._mcp_native_to_opencode("x", native_local, rep)
        self.assertEqual(oc, {"type": "local", "command": ["srv", "-v"],
                              "environment": {"K": "v"}})
        self.assertEqual(m._mcp_opencode_to_native(oc), native_local)

        native_remote = {"type": "http", "url": "https://r.test",
                         "headers": {"X": "y"}}
        oc = m._mcp_native_to_opencode("r", native_remote, rep)
        self.assertEqual(oc, {"type": "remote", "url": "https://r.test",
                              "headers": {"X": "y"}})
        self.assertEqual(m._mcp_opencode_to_native(oc), native_remote)

    def test_ws_skipped_sse_noted(self):
        rep = m.Report(direction="t")
        self.assertIsNone(m._mcp_native_to_opencode(
            "w", {"type": "ws", "url": "wss://w"}, rep))
        self.assertEqual(len(rep.skipped_unmappable), 1)
        out = m._mcp_native_to_opencode(
            "s", {"type": "sse", "url": "https://s"}, rep)
        self.assertEqual(out["type"], "remote")
        self.assertTrue(any("SSE" in n for n in rep.notes))


class OpencodeModelTests(unittest.TestCase):
    def test_prefixing_by_source_tool(self):
        self.assertEqual(m.model_to_opencode("claude-opus-4-8", "claude"),
                         "anthropic/claude-opus-4-8")
        self.assertEqual(m.model_to_opencode("gpt-5.6", "codex"),
                         "openai/gpt-5.6")
        # Already qualified or unknown provider → pass through.
        self.assertEqual(m.model_to_opencode("groq/llama", "claude"),
                         "groq/llama")
        self.assertEqual(m.model_to_opencode("mystery", "cursor"), "mystery")

    def test_stripping(self):
        self.assertEqual(m.model_from_opencode("anthropic/claude-x"),
                         ("claude-x", "anthropic"))
        self.assertEqual(m.model_from_opencode("bare"), ("bare", None))


class OpencodePermissionTests(FsTestBase):
    def test_claude_rules_become_glob_map(self):
        rep = m.Report(direction="t")
        mapped = m._claude_perms_to_opencode({
            "allow": ["Bash(git commit:*)", "Read(*)"],
            "ask": ["Bash(git push:*)"],
            "deny": ["Bash(rm -rf:*)", "WebFetch(*)"],
        }, rep)
        self.assertEqual(mapped["bash"]["git commit*"], "allow")
        self.assertEqual(mapped["bash"]["git push*"], "ask")
        self.assertEqual(mapped["bash"]["rm -rf*"], "deny")
        self.assertEqual(mapped["read"], "allow")
        self.assertEqual(mapped["webfetch"], "deny")

    def test_opencode_map_becomes_claude_rules(self):
        rep = m.Report(direction="t")
        mapped = m._opencode_perms_to_claude({
            "bash": {"git *": "allow", "*": "ask", "rm *": "deny"},
            "edit": "allow",
        }, rep)
        self.assertIn("Bash(git:*)", mapped["allow"])
        self.assertIn("Write(*)", mapped["allow"])
        self.assertIn("Bash(*)", mapped["ask"])
        self.assertIn("Bash(rm:*)", mapped["deny"])

    def test_round_trip_preserves_bash_intent(self):
        rep = m.Report(direction="t")
        oc = m._claude_perms_to_opencode(
            {"allow": ["Bash(npm run build:*)"]}, rep)
        back = m._opencode_perms_to_claude(oc, rep)
        self.assertIn("Bash(npm run build:*)", back["allow"])

    def test_opencode_bash_map_becomes_codex_prefix_rules(self):
        (self.src / "opencode.json").write_text(json.dumps({
            "permission": {"bash": {"git push*": "ask", "docker*": "deny",
                                    "mid*fix": "allow"}}
        }))
        ctx = make_ctx(self.src, self.dst)
        m._apply_opencode_bash_rules(ctx)
        rules = (self.dst / "rules" / "default.rules").read_text()
        self.assertIn(
            'prefix_rule(pattern=["git", "push"], decision="prompt")', rules)
        self.assertIn('prefix_rule(pattern=["docker"], decision="forbidden")',
                      rules)
        # Mid-pattern wildcards can't be prefixes — noted, not emitted.
        self.assertNotIn("mid", rules)
        self.assertTrue(any("mid*fix" in n for n in ctx.report.notes))


class OpencodeConfigIoTests(FsTestBase):
    def test_jsonc_config_read_and_json_written(self):
        (self.src / "opencode.jsonc").write_text(
            '{\n  // c\n  "model": "anthropic/claude-x",\n'
            '  "theme": "dark",\n}\n')
        cfg = m.load_opencode_config(self.src)
        self.assertEqual(cfg["model"], "anthropic/claude-x")

        ctx = make_ctx(self.src, self.dst)
        m.opencode_update_config(ctx, {"model": "anthropic/claude-y"})
        out = json.loads((self.dst / "opencode.json").read_text())
        self.assertEqual(out["model"], "anthropic/claude-y")

    def test_project_scope_reads_and_writes_project_root_config(self):
        oc_root = self.tmp / "proj" / ".opencode"
        oc_root.mkdir(parents=True)
        (oc_root.parent / "opencode.json").write_text(
            json.dumps({"model": "anthropic/claude-x"}))
        self.assertEqual(
            m.load_opencode_config(oc_root)["model"], "anthropic/claude-x")
        self.assertEqual(m.opencode_config_write_path(oc_root),
                         oc_root.parent / "opencode.json")

    def test_nested_dict_updates_merge(self):
        (self.dst / "opencode.json").write_text(json.dumps(
            {"mcp": {"keep": {"type": "remote", "url": "https://k"}}}))
        ctx = make_ctx(self.src, self.dst)
        m.opencode_update_config(
            ctx, {"mcp": {"new": {"type": "remote", "url": "https://n"}}})
        out = json.loads((self.dst / "opencode.json").read_text())
        self.assertIn("keep", out["mcp"])
        self.assertIn("new", out["mcp"])


class OpencodeAgentsTests(FsTestBase):
    def test_claude_agent_round_trips_through_opencode(self):
        agents = self.src / "agents"
        agents.mkdir()
        (agents / "rev.md").write_text(
            "---\ndescription: Reviewer\nmodel: claude-opus-4-8\n"
            "permissionMode: plan\n---\nReview things.\n")
        mid = self.tmp / "mid"
        mid.mkdir()
        ctx = make_ctx(self.src, mid)
        m._agents_write_opencode(ctx, m._agents_read_claude(self.src), "claude")

        out = (mid / "agents" / "rev.md").read_text()
        body, fm = m.strip_frontmatter(out)
        self.assertEqual(fm.get("description"), "Reviewer")
        self.assertEqual(fm.get("mode"), "subagent")
        self.assertEqual(fm.get("model"), "anthropic/claude-opus-4-8")
        # plan permission mode became a permission deny block.
        self.assertIn("edit: deny", out)
        self.assertIn("Review things.", body)

        ctx_back = make_ctx(mid, self.dst)
        m._agents_write_claude(ctx_back, m._agents_read_opencode(mid))
        back = (self.dst / "agents" / "rev.md").read_text()
        _, fm_back = m.strip_frontmatter(back)
        self.assertEqual(fm_back.get("description"), "Reviewer")
        self.assertEqual(fm_back.get("model"), "claude-opus-4-8")

    def test_opencode_agent_to_codex_toml(self):
        agents = self.src / "agents"
        agents.mkdir()
        (agents / "h.md").write_text(
            "---\ndescription: Helper\nmode: subagent\n"
            "model: openai/gpt-5.6\n---\nHelp.\n")
        ctx = make_ctx(self.src, self.dst)
        m._agents_write_codex(ctx, m._agents_read_opencode(self.src))
        cfg = tomllib.loads((self.dst / "agents" / "h.toml").read_text())
        self.assertEqual(cfg["name"], "h")
        self.assertEqual(cfg["model"], "gpt-5.6")
        self.assertIn("Help.", cfg["developer_instructions"])

    def test_legacy_singular_agent_dir_read(self):
        legacy = self.src / "agent"
        legacy.mkdir()
        (legacy / "old.md").write_text("---\ndescription: Old\n---\nOld body.\n")
        specs = m._agents_read_opencode(self.src)
        self.assertEqual(len(specs), 1)
        self.assertEqual(specs[0].description, "Old")


class OpencodeCommandsTests(FsTestBase):
    def test_claude_command_round_trips_through_opencode(self):
        cmds = self.src / "commands"
        cmds.mkdir()
        (cmds / "ship.md").write_text(
            "---\ndescription: Ship it\nargument-hint: [env]\n---\nShip $1.\n")
        mid = self.tmp / "mid"
        mid.mkdir()
        m.tier_a_commands_to_opencode(make_ctx(self.src, mid), "commands")

        out = (mid / "commands" / "ship.md").read_text()
        _, fm = m.strip_frontmatter(out)
        self.assertEqual(fm, {"description": "Ship it"})
        self.assertIn("argument-hint", out)  # rides in the meta comment

        m.tier_a_opencode_commands_to(make_ctx(mid, self.dst), "commands")
        back = (self.dst / "commands" / "ship.md").read_text()
        body, fm_back = m.strip_frontmatter(back)
        self.assertEqual(fm_back.get("description"), "Ship it")
        self.assertEqual(fm_back.get("argument-hint"), "[env]")
        self.assertIn("Ship $1.", body)

    def test_opencode_only_keys_dropped_with_note(self):
        cmds = self.src / "commands"
        cmds.mkdir()
        (cmds / "sum.md").write_text(
            "---\ndescription: Sum\nagent: build\nsubtask: true\n---\nGo.\n")
        ctx = make_ctx(self.src, self.dst)
        m.tier_a_opencode_commands_to(ctx, "prompts")
        _, fm = m.strip_frontmatter((self.dst / "prompts" / "sum.md").read_text())
        self.assertEqual(fm, {"description": "Sum"})
        self.assertTrue(any("agent" in n and "subtask" in n
                            for n in ctx.report.notes))


class OpencodeRunnerTests(FsTestBase):
    def test_claude_to_opencode_end_to_end(self):
        (self.src / "CLAUDE.md").write_text("Project instructions.\n")
        (self.src / "settings.json").write_text(json.dumps({
            "model": "claude-opus-4-8",
            "hooks": {"Stop": [{"hooks": [{"type": "command",
                                           "command": "x"}]}]},
            "mcpServers": {"loc": {"command": "srv"}},
        }))
        sk = self.src / "skills" / "s1"
        sk.mkdir(parents=True)
        (sk / "SKILL.md").write_text("---\nname: s1\ndescription: d\n---\nb\n")

        ctx = make_ctx(self.src, self.dst)
        m.run_claude_to_opencode(ctx, lossy_decisions={})

        cfg = json.loads((self.dst / "opencode.json").read_text())
        self.assertEqual(cfg["model"], "anthropic/claude-opus-4-8")
        self.assertEqual(cfg["mcp"]["loc"]["command"], ["srv"])
        self.assertTrue((self.dst / "AGENTS.md").exists())
        self.assertTrue((self.dst / "skills" / "s1" / "SKILL.md").exists())
        # Hooks can't exist in opencode — reported, not silently dropped.
        self.assertTrue(any("hooks" in s
                            for s in ctx.report.skipped_unmappable))

    def test_opencode_to_claude_end_to_end(self):
        (self.src / "AGENTS.md").write_text("OC instructions.\n")
        (self.src / "opencode.json").write_text(json.dumps({
            "model": "anthropic/claude-sonnet-4-5",
            "mcp": {"rem": {"type": "remote", "url": "https://r.test"}},
            "theme": "dark",
        }))
        ctx = make_ctx(self.src, self.dst)
        m.run_opencode_to_claude(ctx, lossy_decisions={})

        settings = json.loads((self.dst / "settings.json").read_text())
        self.assertEqual(settings["model"], "claude-sonnet-4-5")
        self.assertTrue((self.dst / "CLAUDE.md").exists())
        mcp = json.loads((self.dst / "mcp.json").read_text())["mcpServers"]
        self.assertEqual(mcp["rem"]["type"], "http")
        # theme is opencode-only.
        self.assertTrue(any("theme" in s
                            for s in ctx.report.skipped_unmappable))


class PiRunnerTests(FsTestBase):
    def test_claude_to_pi_end_to_end(self):
        (self.src / "CLAUDE.md").write_text("Instructions.\n")
        (self.src / "settings.json").write_text(json.dumps({
            "model": "claude-opus-4-8",
            "effortLevel": "max",  # legacy alias normalizes to xhigh
            "mcpServers": {"x": {"command": "srv"}},
            "hooks": {"Stop": [{"hooks": [{"type": "command",
                                           "command": "x"}]}]},
        }))
        cmds = self.src / "commands"
        cmds.mkdir()
        (cmds / "ship.md").write_text(
            "---\ndescription: Ship\nargument-hint: [env]\n---\nShip $1.\n")

        ctx = make_ctx(self.src, self.dst)
        m.run_claude_to_pi(ctx, lossy_decisions={})

        settings = json.loads((self.dst / "settings.json").read_text())
        self.assertEqual(settings["defaultProvider"], "anthropic")
        self.assertEqual(settings["defaultModel"], "claude-opus-4-8")
        self.assertEqual(settings["defaultThinkingLevel"], "xhigh")
        # pi prompt templates share Claude's command frontmatter keys.
        _, fm = m.strip_frontmatter((self.dst / "prompts" / "ship.md").read_text())
        self.assertEqual(fm, {"description": "Ship", "argument-hint": "[env]"})
        # pi 0.99+ has MCP (mcp.json); it still has no hooks.
        mcp = json.loads((self.dst / "mcp.json").read_text())
        self.assertEqual(mcp["mcpServers"]["x"], {"command": "srv"})
        skipped = " ".join(ctx.report.skipped_unmappable)
        self.assertNotIn("MCP", skipped)
        self.assertIn("hooks", skipped)

    def test_pi_to_claude_maps_thinking_and_provider(self):
        (self.src / "settings.json").write_text(json.dumps({
            "defaultProvider": "openai",
            "defaultModel": "gpt-5.6",
            "defaultThinkingLevel": "max",
        }))
        ctx = make_ctx(self.src, self.dst)
        m.run_pi_to_claude(ctx, lossy_decisions={})

        settings = json.loads((self.dst / "settings.json").read_text())
        self.assertEqual(settings["model"], "gpt-5.6")
        # pi's max sits above xhigh; Claude tops out at xhigh.
        self.assertEqual(settings["effortLevel"], "xhigh")
        # Cross-provider model — flagged for review.
        self.assertTrue(any("openai" in n for n in ctx.report.notes))

    def test_thinking_level_off_is_reported_not_dropped(self):
        (self.src / "settings.json").write_text(json.dumps({
            "defaultThinkingLevel": "off",
        }))
        ctx = make_ctx(self.src, self.dst)
        m.run_pi_to_claude(ctx, lossy_decisions={})
        self.assertFalse((self.dst / "settings.json").exists())
        self.assertTrue(any("defaultThinkingLevel" in s
                            for s in ctx.report.skipped_unmappable))

    def test_codex_pi_prompts_round_trip_verbatim(self):
        prompts = self.src / "prompts"
        prompts.mkdir()
        text = "---\ndescription: Sum\nargument-hint: [x]\n---\nSum $1.\n"
        (prompts / "sum.md").write_text(text)
        mid = self.tmp / "mid"
        mid.mkdir()
        m.tier_a_prompts_copy(make_ctx(self.src, mid))
        m.tier_a_prompts_copy(make_ctx(mid, self.dst))
        self.assertEqual((self.dst / "prompts" / "sum.md").read_text(), text)

    def test_bare_pi_skill_becomes_skill_dir(self):
        skills = self.src / "skills"
        skills.mkdir()
        # pi only treats a root .md as a skill when its frontmatter has a
        # description; `name` is optional there but required by SKILL.md.
        (skills / "quick.md").write_text(
            "---\ndescription: Quick helper\n---\n# Quick helper\nDoes things.\n")
        ctx = make_ctx(self.src, self.dst)
        m.skills_from_pi(ctx)

        out = (self.dst / "skills" / "quick" / "SKILL.md").read_text()
        body, fm = m.strip_frontmatter(out)
        self.assertEqual(fm["name"], "quick")
        self.assertEqual(fm["description"], "Quick helper")
        self.assertIn("Does things.", body)
        self.assertTrue(any("synthesized" in n for n in ctx.report.notes))

    def test_pi_to_opencode_joins_provider_and_model(self):
        (self.src / "settings.json").write_text(json.dumps({
            "defaultProvider": "anthropic",
            "defaultModel": "claude-sonnet-4-5",
        }))
        ctx = make_ctx(self.src, self.dst)
        m.run_pi_to_opencode(ctx, lossy_decisions={})
        cfg = json.loads((self.dst / "opencode.json").read_text())
        self.assertEqual(cfg["model"], "anthropic/claude-sonnet-4-5")

    def test_codex_to_pi_carries_minimal_effort(self):
        (self.src / "config.toml").write_text(
            'model = "gpt-5.6"\nmodel_reasoning_effort = "minimal"\n')
        ctx = make_ctx(self.src, self.dst)
        m.run_codex_to_pi(ctx, lossy_decisions={})
        settings = json.loads((self.dst / "settings.json").read_text())
        self.assertEqual(settings["defaultProvider"], "openai")
        # pi's thinking scale is a superset of Codex's — minimal survives.
        self.assertEqual(settings["defaultThinkingLevel"], "minimal")


class FindLatestBackupTests(FsTestBase):
    """find_latest_backup must consider every tool's backups dir, ordered
    by the manifest's created_at, so consecutive migrations across
    different tools restore the *most recent* one, not the first-seen."""

    def _make_backup(self, root: Path, ts: str) -> Path:
        b = root / "backups" / f"pre-migrate-{ts}"
        b.mkdir(parents=True)
        (b / "manifest.json").write_text(json.dumps({
            "created_at": ts,
            "direction": f"test-{ts}",
            "src_root": str(root),
            "dst_root": str(root),
            "entries": [],
        }))
        return b

    def test_latest_across_tools_wins(self):
        # Pretend we have backups in all three tools' dirs. The cursor one
        # is newest by created_at; it must be returned.
        claude_dir = self.tmp / ".claude"
        codex_dir = self.tmp / ".codex"
        cursor_dir = self.tmp / ".cursor"
        for d in (claude_dir, codex_dir, cursor_dir):
            d.mkdir()

        self._make_backup(claude_dir, "20260101-000000")
        self._make_backup(codex_dir,  "20260102-000000")
        latest_expected = self._make_backup(cursor_dir, "20260103-000000")

        # Patch the search bases to point at our tmp tree.
        import unittest.mock as mock
        with mock.patch.object(m.Path, "home", return_value=self.tmp), \
             mock.patch.object(m.Path, "cwd",  return_value=self.tmp):
            got = m.find_latest_backup()
        self.assertEqual(got, latest_expected)


class CursorFullRoundTripTests(FsTestBase):
    def test_cursor_to_claude_to_cursor_preserves_rule_metadata(self):
        # Original cursor rules with globs + alwaysApply.
        c1 = self.tmp / "c1"
        rules_c1 = c1 / "rules"
        rules_c1.mkdir(parents=True)
        (rules_c1 / "react.mdc").write_text(
            "---\ndescription: React rules\nglobs: src/**/*.tsx\n"
            "alwaysApply: false\n---\nUse hooks.\n")

        # cursor → claude
        cl = self.tmp / "claude"
        cl.mkdir()
        ctx1 = make_ctx(c1, cl)
        m.run_cursor_to_claude(ctx1, {})

        # claude → cursor (different dst dir to avoid the original)
        c2 = self.tmp / "c2"
        c2.mkdir()
        ctx2 = make_ctx(cl, c2)
        m.run_claude_to_cursor(ctx2, {})

        # The react rule's frontmatter should round-trip byte-equivalent.
        result = (c2 / "rules" / "react.mdc").read_text()
        body, fm = m.strip_frontmatter(result)
        self.assertEqual(fm.get("globs"), "src/**/*.tsx")
        self.assertEqual(fm.get("alwaysApply"), "false")
        self.assertEqual(body.strip(), "Use hooks.")

    def test_cursor_metadata_roundtrip_preserves_quotes(self):
        c1 = self.tmp / "c1"
        rules_c1 = c1 / "rules"
        rules_c1.mkdir(parents=True)
        (rules_c1 / "quoted.mdc").write_text(
            '---\ndescription: Use "strict" mode\\paths\n'
            "alwaysApply: true\n---\nBody.\n")

        cl = self.tmp / "claude"
        cl.mkdir()
        m.run_cursor_to_claude(make_ctx(c1, cl), {})

        c2 = self.tmp / "c2"
        c2.mkdir()
        m.run_claude_to_cursor(make_ctx(cl, c2), {})

        _, fm = m.strip_frontmatter((c2 / "rules" / "quoted.mdc").read_text())
        self.assertEqual(fm.get("description"), 'Use "strict" mode\\paths')

    def test_cursor_rule_source_cannot_escape_rules_dir(self):
        cl = self.tmp / "claude"
        cl.mkdir()
        (cl / "CLAUDE.md").write_text(
            "<!-- migrator:begin kind=cursor-rule source=../../outside -->\n"
            "<!-- migrator:cursor-meta json={\"alwaysApply\":\"true\"} -->\n"
            "Body.\n"
            "<!-- migrator:end -->\n")

        c2 = self.tmp / "cursor"
        c2.mkdir()
        m.run_claude_to_cursor(make_ctx(cl, c2), {})

        self.assertTrue((c2 / "rules" / "outside.mdc").exists())
        self.assertFalse((self.tmp / "outside.mdc").exists())


class SeptemberSyncTests(FsTestBase):
    """Mappings refreshed for the 2026-09 tool releases: Claude Code
    2.1.271, Codex 0.154, Cursor CLI 2026.09.10, opencode 1.18.31, pi 0.85.1."""

    # ---- Claude / Codex settings surface ----------------------------------

    def test_new_claude_settings_keys_are_reported(self):
        (self.src / "settings.json").write_text(json.dumps({
            "maxEffortLevel": "high", "timeFormat": "24h",
            "bashOutputMaxChars": 64000,
        }))
        ctx = make_ctx(self.src, self.dst)
        m.tier_a_settings_claude_to_codex(ctx)
        skipped = " ".join(ctx.report.skipped_unmappable)
        for key in ("maxEffortLevel", "timeFormat", "bashOutputMaxChars"):
            self.assertIn(key, skipped)

    def test_new_codex_config_keys_are_reported(self):
        (self.src / "config.toml").write_text(
            'model_instructions_file = "/x/instr.md"\n'
            'plan_mode_reasoning_effort = "low"\n'
            '[skills]\nmax_context_tokens = 2000\n')
        ctx = make_ctx(self.src, self.dst)
        m.tier_a_settings_codex_to_claude(ctx)
        skipped = " ".join(ctx.report.skipped_unmappable)
        for key in ("model_instructions_file", "plan_mode_reasoning_effort",
                    "skills"):
            self.assertIn(key, skipped)

    def test_codex_persistent_effort_is_reported_not_mapped(self):
        (self.src / "config.toml").write_text(
            'model_reasoning_effort = "persistent"\n')
        ctx = make_ctx(self.src, self.dst)
        m.tier_a_settings_codex_to_claude(ctx)
        self.assertFalse((self.dst / "settings.json").exists())
        self.assertTrue(any("persistent" in s
                            for s in ctx.report.skipped_unmappable))

    def test_developer_instructions_unwrap_into_claude_md(self):
        (self.src / "AGENTS.md").write_text("Doc.\n")
        (self.src / "config.toml").write_text(
            'developer_instructions = "Be terse."\n')
        ctx = make_ctx(self.src, self.dst)
        m.tier_a_docs_codex_to_claude(ctx)
        text = (self.dst / "CLAUDE.md").read_text()
        self.assertIn("kind=developer_instructions", text)
        self.assertIn("Be terse.", text)
        self.assertTrue(any("developer_instructions" in s
                            for s in ctx.report.migrated_clean))

    def test_plan_permission_mode_becomes_read_only_codex_agent(self):
        agents = self.src / "agents"
        agents.mkdir()
        (agents / "auditor.md").write_text(
            "---\nname: auditor\ndescription: Audits\npermissionMode: plan\n"
            "omitClaudeMd: true\n---\nAudit.\n")
        ctx = make_ctx(self.src, self.dst)
        m._apply_claude_agents(ctx)
        cfg = tomllib.loads((self.dst / "agents" / "auditor.toml").read_text())
        self.assertEqual(cfg["sandbox_mode"], "read-only")
        # Unknown Claude-only fields are surfaced for review, not lost.
        self.assertIn("omitClaudeMd", cfg["developer_instructions"])

    # ---- Codex hooks: mcp_tool handlers, inline [hooks], Interrupt --------

    def test_mcp_tool_hooks_translate_both_ways(self):
        (self.src / "settings.json").write_text(json.dumps({"hooks": {
            "PostToolUse": [{"matcher": "Write|Edit", "hooks": [
                {"type": "mcp_tool", "server": "scanner", "tool": "scan_file",
                 "input": {"path": "${tool_input.file_path}"}, "timeout": 30},
                {"type": "http", "url": "http://localhost/hook"},
            ]}]}}))
        ctx = make_ctx(self.src, self.dst)
        m._apply_claude_notify_hook(ctx)
        hooks = json.loads((self.dst / "hooks.json").read_text())["hooks"]
        kept = hooks["PostToolUse"][0]["hooks"]
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["type"], "mcp_tool")
        self.assertEqual(kept[0]["server"], "scanner")
        self.assertEqual(kept[0]["input"], {"path": "${tool_input.file_path}"})
        self.assertEqual(kept[0]["timeout"], 30)
        self.assertTrue(any("'http'" in n for n in ctx.report.notes))
        self.assertTrue(any("templates" in n for n in ctx.report.notes))
        # And back: Codex hooks.json mcp_tool → Claude settings hooks.
        back = self.tmp / "back"
        back.mkdir()
        m._apply_codex_hooks(make_ctx(self.dst, back))
        settings = json.loads((back / "settings.json").read_text())
        self.assertEqual(
            settings["hooks"]["PostToolUse"][0]["hooks"][0]["tool"], "scan_file")

    def test_inline_codex_hooks_table_is_read_and_interrupt_dropped(self):
        # Array-of-tables is how the Codex docs spell an inline [hooks]
        # table; the 3.9/3.10 fallback reader must handle it too.
        (self.src / "config.toml").write_text(
            "[[hooks.Stop]]\n[[hooks.Stop.hooks]]\n"
            'type = "command"\ncommand = "echo done"\n\n'
            "[[hooks.Interrupt]]\n[[hooks.Interrupt.hooks]]\n"
            'type = "command"\ncommand = "echo int"\n')
        (self.src / "hooks.json").write_text(json.dumps({"hooks": {
            "SessionStart": [{"hooks": [{"type": "command",
                                         "command": "echo hi"}]}]}}))
        ctx = make_ctx(self.src, self.dst)
        self.assertTrue(m._detect_codex_hooks(ctx))
        m._apply_codex_hooks(ctx)
        hooks = json.loads((self.dst / "settings.json").read_text())["hooks"]
        self.assertEqual(hooks["Stop"][0]["hooks"][0]["command"], "echo done")
        self.assertIn("SessionStart", hooks)
        self.assertNotIn("Interrupt", hooks)
        self.assertTrue(any("Interrupt" in s
                            for s in ctx.report.skipped_unmappable))

    def test_toml_reader_arrays_of_tables(self):
        data = tomllib.loads(
            '[[mcp_servers.a.items]]\nx = 1\n[[mcp_servers.a.items]]\nx = 2\n'
            '[mcp_servers.b]\ncommand = "srv"\n')
        self.assertEqual([i["x"] for i in data["mcp_servers"]["a"]["items"]],
                         [1, 2])
        self.assertEqual(data["mcp_servers"]["b"]["command"], "srv")

    # ---- Cursor CLI config: model object + effort parameter ---------------

    def test_cursor_cli_config_model_is_written_as_model_details(self):
        (self.src / "settings.json").write_text(json.dumps({
            "model": "claude-opus-5", "effortLevel": "xhigh",
        }))
        ctx = make_ctx(self.src, self.dst)
        m.run_claude_to_cursor(ctx, lossy_decisions={})
        cfg = json.loads((self.dst / "cli-config.json").read_text())
        self.assertEqual(cfg["version"], 1)
        self.assertEqual(cfg["model"]["modelId"], "claude-opus-5")
        self.assertEqual(cfg["model"]["displayName"], "claude-opus-5")
        self.assertTrue(cfg["hasChangedDefaultModel"])
        self.assertEqual(cfg["selectedModel"], {
            "modelId": "claude-opus-5",
            "parameters": [{"id": "effort", "value": "high"}]})
        self.assertEqual(cfg["modelParameters"]["claude-opus-5"],
                         [{"id": "effort", "value": "high"}])
        # xhigh collapsed to high with a note — not reported as dropped.
        self.assertTrue(any("top out" in n for n in ctx.report.notes))
        self.assertFalse(any("effortLevel" in s
                             for s in ctx.report.skipped_unmappable))

    def test_cursor_cli_config_merge_keeps_permissions(self):
        (self.dst / "cli-config.json").write_text(json.dumps({
            "version": 1,
            "permissions": {"allow": ["Shell(ls)"], "deny": []},
            "model": {"modelId": "gpt-5", "displayName": "GPT-5"},
        }))
        (self.src / "config.toml").write_text(
            'model = "gpt-5.6"\nmodel_reasoning_effort = "ultra"\n')
        ctx = make_ctx(self.src, self.dst)
        m.run_codex_to_cursor(ctx, lossy_decisions={})
        cfg = json.loads((self.dst / "cli-config.json").read_text())
        self.assertEqual(cfg["permissions"]["allow"], ["Shell(ls)"])
        self.assertEqual(cfg["model"]["modelId"], "gpt-5.6")
        self.assertEqual(cfg["selectedModel"]["parameters"],
                         [{"id": "effort", "value": "high"}])
        self.assertFalse(any("model_reasoning_effort" in s
                             for s in ctx.report.skipped_unmappable))

    def test_cursor_effort_below_low_is_reported(self):
        (self.src / "config.toml").write_text(
            'model = "gpt-5.6"\nmodel_reasoning_effort = "minimal"\n')
        ctx = make_ctx(self.src, self.dst)
        m.run_codex_to_cursor(ctx, lossy_decisions={})
        cfg = json.loads((self.dst / "cli-config.json").read_text())
        self.assertEqual(cfg["selectedModel"]["parameters"], [])
        self.assertNotIn("modelParameters", cfg)
        self.assertTrue(any("minimal" in s
                            for s in ctx.report.skipped_unmappable))

    def test_cursor_cli_config_read_prefers_selected_model_and_effort(self):
        (self.src / "cli-config.json").write_text(json.dumps({
            "version": 1,
            "model": {"modelId": "gpt-5", "displayName": "GPT-5"},
            "selectedModel": {"modelId": "claude-opus-5",
                              "parameters": [{"id": "effort",
                                              "value": "medium"}]},
            "modelParameters": {"claude-opus-5": [{"id": "effort",
                                                   "value": "medium"}]},
            "hasChangedDefaultModel": True,
        }))
        self.assertEqual(m.cursor_cli_config_read_model(self.src),
                         "claude-opus-5")
        self.assertEqual(m.cursor_cli_config_read_effort(self.src), "medium")
        ctx = make_ctx(self.src, self.dst)
        m.run_cursor_to_claude(ctx, lossy_decisions={})
        settings = json.loads((self.dst / "settings.json").read_text())
        self.assertEqual(settings["model"], "claude-opus-5")
        self.assertEqual(settings["effortLevel"], "medium")

    def test_cursor_cli_config_legacy_string_model_still_reads(self):
        (self.src / "cli-config.json").write_text(
            json.dumps({"version": 1, "model": "gpt-5"}))
        self.assertEqual(m.cursor_cli_config_read_model(self.src), "gpt-5")
        self.assertIsNone(m.cursor_cli_config_read_effort(self.src))

    def test_cursor_effort_reaches_codex_and_pi(self):
        (self.src / "cli-config.json").write_text(json.dumps({
            "version": 1,
            "selectedModel": {"modelId": "gpt-5.6",
                              "parameters": [{"id": "effort",
                                              "value": "high"}]},
        }))
        m.run_cursor_to_codex(make_ctx(self.src, self.dst), lossy_decisions={})
        cfg = tomllib.loads((self.dst / "config.toml").read_text())
        self.assertEqual(cfg["model"], "gpt-5.6")
        self.assertEqual(cfg["model_reasoning_effort"], "high")
        pi = self.tmp / "pi"
        pi.mkdir()
        m.run_cursor_to_pi(make_ctx(self.src, pi), lossy_decisions={})
        settings = json.loads((pi / "settings.json").read_text())
        self.assertEqual(settings["defaultThinkingLevel"], "high")

    def test_post_tool_use_failure_maps_to_cursor_and_back(self):
        (self.src / "settings.json").write_text(json.dumps({"hooks": {
            "PostToolUseFailure": [{"hooks": [{"type": "command",
                                               "command": "./log.sh"}]}]}}))
        ctx = make_ctx(self.src, self.dst)
        m._apply_claude_hooks_cursor(ctx)
        data = json.loads((self.dst / "hooks.json").read_text())
        self.assertEqual(data["hooks"]["postToolUseFailure"][0]["command"],
                         "./log.sh")
        back = self.tmp / "back"
        back.mkdir()
        m._apply_cursor_hooks(make_ctx(self.dst, back))
        settings = json.loads((back / "settings.json").read_text())
        self.assertIn("PostToolUseFailure", settings["hooks"])

    def test_cursor_native_dirs_are_noted(self):
        agents = self.src / "agents"
        agents.mkdir()
        (agents / "a.toml").write_text(
            'name = "a"\ndescription = "d"\ndeveloper_instructions = "x"\n')
        ctx = make_ctx(self.src, self.dst)
        m.run_codex_to_cursor(ctx, lossy_decisions={})
        self.assertTrue(any(".codex/{agents}" in n for n in ctx.report.notes))

    # ---- pi: AGENTS.override.md, bare skills, per-model thinking ----------

    def test_pi_agents_override_is_migrated_instead_of_agents_md(self):
        (self.src / "AGENTS.md").write_text("Old.\n")
        (self.src / "AGENTS.override.md").write_text("Override.\n")
        ctx = make_ctx(self.src, self.dst)
        m.run_pi_to_codex(ctx, lossy_decisions={})
        text = (self.dst / "AGENTS.md").read_text()
        self.assertIn("Override.", text)
        self.assertNotIn("Old.", text)
        self.assertTrue(any("AGENTS.override.md" in n
                            for n in ctx.report.notes))

    def test_pi_agents_override_into_claude_md(self):
        (self.src / "AGENTS.override.md").write_text("Override.\n")
        ctx = make_ctx(self.src, self.dst)
        m.run_pi_to_claude(ctx, lossy_decisions={})
        self.assertIn("Override.", (self.dst / "CLAUDE.md").read_text())

    def test_destination_pi_override_shadow_is_noted(self):
        (self.src / "CLAUDE.md").write_text("Doc.\n")
        (self.dst / "AGENTS.override.md").write_text("Local override.\n")
        ctx = make_ctx(self.src, self.dst)
        m.run_claude_to_pi(ctx, lossy_decisions={})
        self.assertTrue((self.dst / "AGENTS.md").exists())
        self.assertTrue(any("AGENTS.override.md exists" in n
                            for n in ctx.report.notes))

    def test_bare_pi_skill_without_description_is_skipped(self):
        skills = self.src / "skills"
        skills.mkdir()
        (skills / "README.md").write_text("# Not a skill\nNotes.\n")
        ctx = make_ctx(self.src, self.dst)
        m.skills_from_pi(ctx)
        self.assertFalse((self.dst / "skills").exists())
        self.assertTrue(any("README.md" in n and "not migrated" in n
                            for n in ctx.report.notes))

    def test_pi_model_thinking_level_overrides_default_for_startup_model(self):
        (self.src / "settings.json").write_text(json.dumps({
            "defaultProvider": "anthropic", "defaultModel": "claude-opus-5",
            "defaultThinkingLevel": "medium",
            "modelThinkingLevels": {"anthropic/claude-opus-5": "high",
                                    "openai/gpt-5.6": "low"},
        }))
        ctx = make_ctx(self.src, self.dst)
        m.run_pi_to_codex(ctx, lossy_decisions={})
        cfg = tomllib.loads((self.dst / "config.toml").read_text())
        self.assertEqual(cfg["model_reasoning_effort"], "high")
        self.assertTrue(any("overrides defaultThinkingLevel" in n
                            for n in ctx.report.notes))
        self.assertTrue(any("openai/gpt-5.6" in s
                            for s in ctx.report.skipped_unmappable))

    def test_pi_thinking_reaches_cursor_as_effort_parameter(self):
        (self.src / "settings.json").write_text(json.dumps({
            "defaultProvider": "openai", "defaultModel": "gpt-5.6",
            "defaultThinkingLevel": "max",
        }))
        ctx = make_ctx(self.src, self.dst)
        m.run_pi_to_cursor(ctx, lossy_decisions={})
        cfg = json.loads((self.dst / "cli-config.json").read_text())
        self.assertEqual(cfg["model"]["modelId"], "gpt-5.6")
        self.assertEqual(cfg["selectedModel"]["parameters"],
                         [{"id": "effort", "value": "high"}])

    def test_new_pi_settings_keys_are_reported(self):
        (self.src / "settings.json").write_text(json.dumps({
            "defaultTools": ["bash"], "tuiMode": "fullscreen"}))
        ctx = make_ctx(self.src, self.dst)
        m.run_pi_to_claude(ctx, lossy_decisions={})
        skipped = " ".join(ctx.report.skipped_unmappable)
        self.assertIn("defaultTools", skipped)
        self.assertIn("tuiMode", skipped)

    # ---- opencode ---------------------------------------------------------

    def test_new_opencode_keys_are_reported(self):
        (self.src / "opencode.json").write_text(json.dumps({
            "tui": {"scroll_speed": 2}, "default_agent": "build"}))
        ctx = make_ctx(self.src, self.dst)
        m.run_opencode_to_claude(ctx, lossy_decisions={})
        skipped = " ".join(ctx.report.skipped_unmappable)
        self.assertIn("tui", skipped)
        self.assertIn("default_agent", skipped)


class OctoberSyncTests(FsTestBase):
    """Mappings refreshed for the 2026-10 tool releases: Claude Code
    2.1.296, Codex 0.162.1, Cursor CLI 2026.10.01, opencode 1.18.35, pi
    1.1.0."""

    # ---- fast mode is the same knob on Claude Code and Codex ---------------

    def test_claude_fast_mode_reaches_codex_service_tier(self):
        (self.src / "settings.json").write_text(json.dumps({
            "model": "claude-opus-5-5", "fastMode": True}))
        ctx = make_ctx(self.src, self.dst)
        m.tier_a_settings_claude_to_codex(ctx)
        cfg = tomllib.loads((self.dst / "config.toml").read_text())
        self.assertEqual(cfg["service_tier"], "fast")
        self.assertTrue(cfg["features"]["fast_mode"])

    def test_codex_service_tier_fast_reaches_claude(self):
        (self.src / "config.toml").write_text(
            'service_tier = "fast"\n[features]\nfast_mode = true\n'
            'web_search_request = true\n')
        ctx = make_ctx(self.src, self.dst)
        m.tier_a_settings_codex_to_claude(ctx)
        settings = json.loads((self.dst / "settings.json").read_text())
        self.assertTrue(settings["fastMode"])
        # Other feature flags have no Claude Code equivalent.
        self.assertTrue(any("web_search_request" in s
                            for s in ctx.report.skipped_unmappable))

    def test_other_codex_service_tiers_are_reported(self):
        (self.src / "config.toml").write_text('service_tier = "flex"\n')
        ctx = make_ctx(self.src, self.dst)
        m.tier_a_settings_codex_to_claude(ctx)
        self.assertFalse((self.dst / "settings.json").exists())
        self.assertTrue(any("service_tier" in s
                            for s in ctx.report.skipped_unmappable))

    # ---- every unconsumed key is reported, no list to maintain -------------

    def test_unknown_claude_settings_keys_are_reported(self):
        (self.src / "settings.json").write_text(json.dumps({
            "model": "claude-opus-5-5", "autoCompactWindow": 100000,
            "deniedModels": ["x"], "permissions": {"allow": []}}))
        ctx = make_ctx(self.src, self.dst)
        m.tier_a_settings_claude_to_codex(ctx)
        skipped = " ".join(ctx.report.skipped_unmappable)
        self.assertIn("autoCompactWindow", skipped)
        self.assertIn("deniedModels", skipped)
        # Consumed keys (mapped or Tier B) are not false positives.
        self.assertNotIn("settings.json:model", skipped)
        self.assertNotIn("settings.json:permissions", skipped)

    def test_unknown_codex_config_keys_are_reported(self):
        (self.src / "config.toml").write_text(
            'model = "gpt-6.1-sol"\ndaybreak = true\n'
            '[cloud]\nenabled = true\n[hooks]\n')
        ctx = make_ctx(self.src, self.dst)
        m.tier_a_settings_codex_to_claude(ctx)
        skipped = " ".join(ctx.report.skipped_unmappable)
        self.assertIn("daybreak", skipped)
        self.assertIn("config.toml:cloud", skipped)
        self.assertNotIn("config.toml:model ", skipped)
        self.assertNotIn("config.toml:hooks", skipped)

    def test_unknown_pi_and_opencode_keys_are_reported(self):
        (self.src / "settings.json").write_text(json.dumps({
            "defaultModel": "claude-opus-5-5", "cacheWarming": True,
            "codemode": {"mode": "auto"}, "skills": ["~/x"]}))
        ctx = make_ctx(self.src, self.dst)
        m.run_pi_to_claude(ctx, lossy_decisions={})
        skipped = " ".join(ctx.report.skipped_unmappable)
        self.assertIn("cacheWarming", skipped)
        self.assertIn("codemode", skipped)
        self.assertIn("resource paths", skipped)
        self.assertNotIn("settings.json:defaultModel", skipped)

        shutil.rmtree(self.dst)
        self.dst.mkdir()
        (self.src / "opencode.json").write_text(json.dumps({
            "model": "anthropic/claude-opus-5-5",
            "agent": {"build": {"mode": "primary"}}}))
        ctx = make_ctx(self.src, self.dst)
        m.run_opencode_to_claude(ctx, lossy_decisions={})
        self.assertTrue(any("opencode.json:agent" in s
                            for s in ctx.report.skipped_unmappable))

    # ---- pi 0.99+ MCP ------------------------------------------------------

    def test_pi_mcp_json_round_trips_with_claude(self):
        (self.src / "settings.json").write_text(json.dumps({
            "mcpServers": {
                "fs": {"command": "npx", "args": ["-y", "fs"], "env": {"A": "1"}},
                "docs": {"type": "http", "url": "https://d/mcp",
                         "headers": {"Authorization": "Bearer x"}},
                "old": {"type": "sse", "url": "https://old/sse"},
            }}))
        ctx = make_ctx(self.src, self.dst)
        m.run_claude_to_pi(ctx, lossy_decisions={})
        mcp = json.loads((self.dst / "mcp.json").read_text())["mcpServers"]
        self.assertEqual(mcp["fs"], {"command": "npx", "args": ["-y", "fs"],
                                     "env": {"A": "1"}})
        self.assertEqual(mcp["docs"], {"url": "https://d/mcp",
                                       "headers": {"Authorization": "Bearer x"}})
        # pi rejects SSE outright.
        self.assertNotIn("old", mcp)
        self.assertTrue(any("'old'" in s for s in ctx.report.skipped_unmappable))

        # Back the other way, with pi-only fields and an override-only entry.
        back = self.tmp / "back"
        back.mkdir()
        mcp["docs"]["exposure"] = "deferred"
        mcp["disabled-here"] = {"enabled": False}
        (self.dst / "mcp.json").write_text(json.dumps({"mcpServers": mcp}))
        ctx2 = make_ctx(self.dst, back)
        m.run_pi_to_claude(ctx2, lossy_decisions={})
        got = json.loads((back / ".claude.json").read_text())["mcpServers"] \
            if (back / ".claude.json").exists() else \
            json.loads((m.claude_mcp_path(ctx2)).read_text())["mcpServers"]
        self.assertEqual(got["fs"]["command"], "npx")
        self.assertEqual(got["docs"], {"type": "http", "url": "https://d/mcp",
                                       "headers": {"Authorization": "Bearer x"}})
        self.assertNotIn("disabled-here", got)
        notes = " ".join(ctx2.report.notes)
        self.assertIn("exposure", notes)
        self.assertIn("override-only", notes)

    def test_pi_mcp_reaches_codex_cursor_and_opencode(self):
        (self.src / "mcp.json").write_text(json.dumps({"mcpServers": {
            "fs": {"command": "srv", "args": ["--x"]},
            "docs": {"url": "https://d/mcp"}}}))
        for runner, check in (
            (m.run_pi_to_codex, lambda d: tomllib.loads(
                (d / "config.toml").read_text())["mcp_servers"]),
            (m.run_pi_to_cursor, lambda d: json.loads(
                (d / "mcp.json").read_text())["mcpServers"]),
            (m.run_pi_to_opencode, lambda d: json.loads(
                (d / "opencode.json").read_text())["mcp"]),
        ):
            dst = self.tmp / runner.__name__
            dst.mkdir()
            runner(make_ctx(self.src, dst), lossy_decisions={})
            servers = check(dst)
            self.assertIn("fs", servers)
            self.assertIn("docs", servers)

    def test_codex_cursor_opencode_mcp_reach_pi(self):
        (self.src / "config.toml").write_text(
            '[mcp_servers.fs]\ncommand = "srv"\n'
            '[mcp_servers.docs]\nurl = "https://d/mcp"\n')
        ctx = make_ctx(self.src, self.dst)
        m.run_codex_to_pi(ctx, lossy_decisions={})
        mcp = json.loads((self.dst / "mcp.json").read_text())["mcpServers"]
        self.assertEqual(mcp["fs"], {"command": "srv"})
        self.assertEqual(mcp["docs"], {"url": "https://d/mcp"})

    # ---- Cursor CLI 2026.10 hook matchers --------------------------------

    def test_tool_matchers_translate_both_ways(self):
        self.assertEqual(m._translate_tool_matcher("Bash|Edit", True), "Shell|Write")
        self.assertEqual(m._translate_tool_matcher("Write|Edit", True), "Write")
        self.assertEqual(m._translate_tool_matcher("mcp__gh__search", True),
                         "MCP:search")
        self.assertEqual(m._translate_tool_matcher("Shell", False), "Bash")
        self.assertEqual(m._translate_tool_matcher("MCP:search", False),
                         "mcp__.*__search")
        # Real regexes / unknown tools can't be mapped — dropped with a note.
        self.assertIsNone(m._translate_tool_matcher("Bash.*", True))
        self.assertIsNone(m._translate_tool_matcher("Delete", False))

    def test_cursor_matcher_and_knobs_into_claude(self):
        (self.src / "hooks.json").write_text(json.dumps({
            "version": 1,
            "hooks": {
                "preToolUse": [{"command": "./a.sh", "matcher": "Shell",
                                "failClosed": True}],
                "stop": [{"command": "./b.sh", "loop_limit": 2}],
            }}))
        ctx = make_ctx(self.src, self.dst)
        m._apply_cursor_hooks(ctx)
        hooks = json.loads((self.dst / "settings.json").read_text())["hooks"]
        self.assertEqual(hooks["PreToolUse"][0]["matcher"], "Bash")
        self.assertNotIn("matcher", hooks["Stop"][0])
        notes = " ".join(ctx.report.notes)
        self.assertIn("failClosed", notes)
        self.assertIn("loop_limit", notes)


# ============================================================================
# agentty support
# ============================================================================

AGENTTY_SCHEMA = """
CREATE TABLE project (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL UNIQUE,
    git_branch TEXT
);
CREATE TABLE setting (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE project_setting (
    project_id INTEGER NOT NULL REFERENCES project(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (project_id, name)
);
"""


def make_agentty_db(root: Path, projects: dict, active: str | None = None) -> Path:
    """Create agentty's 0.17 settings tables (the real migration DDL) with
    `projects` = {path: {SettingName: value}} and an optional active one."""
    db = root / "db" / "agentty.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db))
    con.executescript(AGENTTY_SCHEMA)
    con.execute("PRAGMA journal_mode = WAL")
    for path, rows in projects.items():
        pid = con.execute("INSERT INTO project (path) VALUES (?)", (path,)).lastrowid
        for name, value in rows.items():
            con.execute("INSERT INTO project_setting VALUES (?, ?, ?)",
                        (pid, name, value))
        if path == active:
            con.execute("INSERT INTO setting VALUES ('ActiveProjectId', ?)",
                        (str(pid),))
    con.commit()
    con.close()
    return db


def agentty_rows(root: Path, path: str) -> dict:
    con = sqlite3.connect(str(root / "db" / "agentty.db"))
    try:
        return dict(con.execute(
            "SELECT ps.name, ps.value FROM project_setting ps "
            "JOIN project p ON p.id = ps.project_id WHERE p.path = ?", (path,)))
    finally:
        con.close()


class AgenttyTests(FsTestBase):
    """agentty keeps per-project Smart/Fast/Review model defaults in
    SQLite; only the Smart role maps to the other tools' default model,
    effort and fast-mode knobs."""

    def test_claude_to_agentty_writes_smart_defaults_for_active_project(self):
        make_agentty_db(self.dst, {"/work/a": {}, "/work/b": {}}, active="/work/b")
        (self.src / "settings.json").write_text(json.dumps({
            "model": "claude-opus-5-5", "effortLevel": "high", "fastMode": True,
            "hooks": {"Stop": []}}))
        (self.src / "skills" / "x").mkdir(parents=True)
        ctx = make_ctx(self.src, self.dst)
        m.run_claude_to_agentty(ctx, lossy_decisions={})

        self.assertEqual(agentty_rows(self.dst, "/work/b"), {
            "DefaultSmartAgent": "claude", "DefaultSmartModel": "claude-opus-5-5",
            "DefaultSmartReasoningLevel": "high", "DefaultSmartSpeedMode": "fast"})
        self.assertEqual(agentty_rows(self.dst, "/work/a"), {})
        self.assertTrue(any("/work/b" in n for n in ctx.report.notes))
        # Skills/hooks aren't agentty settings — one note, not "lost".
        self.assertTrue(any("skills" in n and "hooks" in n
                            for n in ctx.report.notes))
        self.assertFalse((self.dst / "AGENTS.md").exists())  # user scope

    def test_project_scope_targets_the_project_at_cwd_and_writes_agents_md(self):
        project = self.tmp / "proj"
        (project / "sub").mkdir(parents=True)
        (project / "CLAUDE.md").write_text("# Rules\n")
        make_agentty_db(self.dst, {str(project): {}, "/elsewhere": {}},
                        active="/elsewhere")
        (self.src / "settings.json").write_text(json.dumps({
            "model": "claude-opus-4-8", "effortLevel": "max"}))
        ctx = make_ctx(self.src, self.dst, src_doc=project / "CLAUDE.md",
                       dst_doc=project / "sub" / ".." / "AGENTS.md")
        m.run_claude_to_agentty(ctx, lossy_decisions={})

        rows = agentty_rows(self.dst, str(project))
        self.assertEqual(rows["DefaultSmartModel"], "claude-opus-4-8")
        # Legacy Claude `max` is an alias for xhigh, not agentty's max.
        self.assertEqual(rows["DefaultSmartReasoningLevel"], "xhigh")
        self.assertEqual(agentty_rows(self.dst, "/elsewhere"), {})
        self.assertIn("# Rules", (project / "AGENTS.md").read_text())
        # Not in the 0.17 catalog — agentty would fall back; say so.
        self.assertTrue(any("catalog" in n for n in ctx.report.notes))

    def test_codex_to_agentty_maps_ultra_and_service_tier(self):
        make_agentty_db(self.dst, {"/p": {}}, active="/p")
        (self.src / "config.toml").write_text(
            'model = "gpt-6.1-sol"\nmodel_reasoning_effort = "ultra"\n'
            'service_tier = "fast"\n[mcp_servers.x]\ncommand = "s"\n')
        ctx = make_ctx(self.src, self.dst)
        m.run_codex_to_agentty(ctx, lossy_decisions={})
        self.assertEqual(agentty_rows(self.dst, "/p"), {
            "DefaultSmartAgent": "codex", "DefaultSmartModel": "gpt-6.1-sol",
            "DefaultSmartReasoningLevel": "max", "DefaultSmartSpeedMode": "fast"})
        self.assertTrue(any("ultra" in n for n in ctx.report.notes))
        self.assertTrue(any("MCP servers" in n for n in ctx.report.notes))

    def test_cursor_opencode_pi_to_agentty(self):
        make_agentty_db(self.dst, {"/p": {}}, active="/p")
        (self.src / "cli-config.json").write_text(json.dumps({
            "version": 1, "selectedModel": {
                "modelId": "gpt-6-luna",
                "parameters": [{"id": "effort", "value": "high"}]}}))
        ctx = make_ctx(self.src, self.dst)
        m.run_cursor_to_agentty(ctx, lossy_decisions={})
        rows = agentty_rows(self.dst, "/p")
        self.assertEqual(rows["DefaultSmartAgent"], "codex")  # inferred
        self.assertEqual(rows["DefaultSmartReasoningLevel"], "high")

        (self.src / "opencode.json").write_text(json.dumps({
            "model": "google/gemini-3.8-flash", "mcp": {"x": {"type": "remote", "url": "u"}}}))
        ctx = make_ctx(self.src, self.dst)
        m.run_opencode_to_agentty(ctx, lossy_decisions={})
        rows = agentty_rows(self.dst, "/p")
        self.assertEqual(rows["DefaultSmartAgent"], "antigravity")
        self.assertEqual(rows["DefaultSmartModel"], "gemini-3.8-flash")
        # opencode isn't an agentty backend: its MCP servers are reported.
        self.assertTrue(any("MCP servers" in s for s in ctx.report.skipped_unmappable))

        (self.src / "settings.json").write_text(json.dumps({
            "defaultProvider": "anthropic", "defaultModel": "claude-sonnet-5-5",
            "defaultThinkingLevel": "off"}))
        ctx = make_ctx(self.src, self.dst)
        m.run_pi_to_agentty(ctx, lossy_decisions={})
        rows = agentty_rows(self.dst, "/p")
        self.assertEqual(rows["DefaultSmartAgent"], "claude")
        self.assertEqual(rows["DefaultSmartReasoningLevel"], "high")  # untouched
        self.assertTrue(any("defaultThinkingLevel" in s
                            for s in ctx.report.skipped_unmappable))

    def _seed_source(self, **extra) -> None:
        rows = {"DefaultSmartAgent": "claude", "DefaultSmartModel": "claude-opus-5-5",
                "DefaultSmartReasoningLevel": "max", "DefaultSmartSpeedMode": "fast",
                "DefaultFastModel": "claude-haiku-4-5-20251001",
                "DefaultResponseStyle": "concise"}
        rows.update(extra)
        make_agentty_db(self.src, {"/p": rows}, active="/p")

    def test_agentty_to_claude_collapses_max_and_sets_fast_mode(self):
        self._seed_source()
        ctx = make_ctx(self.src, self.dst)
        m.run_agentty_to_claude(ctx, lossy_decisions={})
        settings = json.loads((self.dst / "settings.json").read_text())
        self.assertEqual(settings["model"], "claude-opus-5-5")
        self.assertEqual(settings["effortLevel"], "xhigh")
        self.assertTrue(settings["fastMode"])
        skipped = " ".join(ctx.report.skipped_unmappable)
        self.assertIn("DefaultFastModel", skipped)
        self.assertIn("DefaultResponseStyle", skipped)
        self.assertTrue(any("'max'" in n for n in ctx.report.notes))

    def test_agentty_to_codex_is_one_to_one_for_codex_models(self):
        self._seed_source(DefaultSmartAgent="codex", DefaultSmartModel="gpt-6-astra")
        ctx = make_ctx(self.src, self.dst)
        m.run_agentty_to_codex(ctx, lossy_decisions={})
        cfg = tomllib.loads((self.dst / "config.toml").read_text())
        self.assertEqual(cfg["model"], "gpt-6-astra")
        self.assertEqual(cfg["model_reasoning_effort"], "max")
        self.assertEqual(cfg["service_tier"], "fast")
        self.assertTrue(cfg["features"]["fast_mode"])

    def test_agentty_fast_speed_of_other_backend_is_not_applied(self):
        self._seed_source()  # claude backend, fast
        ctx = make_ctx(self.src, self.dst)
        m.run_agentty_to_codex(ctx, lossy_decisions={})
        cfg = tomllib.loads((self.dst / "config.toml").read_text())
        self.assertNotIn("service_tier", cfg)
        self.assertTrue(any("non-Codex" in n for n in ctx.report.notes))

    def test_agentty_to_cursor_opencode_pi(self):
        self._seed_source()
        for runner in (m.run_agentty_to_cursor, m.run_agentty_to_opencode,
                       m.run_agentty_to_pi):
            dst = self.tmp / runner.__name__
            dst.mkdir()
            ctx = make_ctx(self.src, dst)
            runner(ctx, lossy_decisions={})
            if runner is m.run_agentty_to_cursor:
                cfg = json.loads((dst / "cli-config.json").read_text())
                self.assertEqual(cfg["selectedModel"]["modelId"], "claude-opus-5-5")
                self.assertEqual(cfg["selectedModel"]["parameters"],
                                 [{"id": "effort", "value": "high"}])  # max → high
            elif runner is m.run_agentty_to_opencode:
                cfg = json.loads((dst / "opencode.json").read_text())
                self.assertEqual(cfg["model"], "anthropic/claude-opus-5-5")
            else:
                cfg = json.loads((dst / "settings.json").read_text())
                self.assertEqual(cfg["defaultProvider"], "anthropic")
                self.assertEqual(cfg["defaultThinkingLevel"], "max")
            # None of them has a fast-mode setting.
            self.assertTrue(any("fast" in s for s in ctx.report.skipped_unmappable))

    def test_missing_db_and_unregistered_project_are_reported_not_written(self):
        (self.src / "settings.json").write_text(json.dumps({"model": "claude-opus-5-5"}))
        ctx = make_ctx(self.src, self.dst)
        m.run_claude_to_agentty(ctx, lossy_decisions={})
        self.assertFalse((self.dst / "db" / "agentty.db").exists())
        self.assertTrue(any("start agentty once" in s
                            for s in ctx.report.skipped_unmappable))
        self.assertEqual(ctx.report.migrated_clean, [])

        make_agentty_db(self.dst, {"/p": {}})  # registered, but none active
        ctx = make_ctx(self.src, self.dst)
        m.run_claude_to_agentty(ctx, lossy_decisions={})
        self.assertEqual(agentty_rows(self.dst, "/p"), {})
        self.assertTrue(any("no registered project" in s
                            for s in ctx.report.skipped_unmappable))

    def test_plan_mode_records_db_and_backup_restores_old_rows(self):
        db = make_agentty_db(self.dst, {"/p": {"DefaultSmartModel": "gpt-6-luna",
                                               "DefaultSmartAgent": "codex"}},
                             active="/p")
        (self.src / "settings.json").write_text(json.dumps({"model": "claude-opus-5-5"}))

        ctx = make_ctx(self.src, self.dst)
        ctx.plan_mode = True
        m.run_claude_to_agentty(ctx, lossy_decisions={})
        self.assertIn(db, ctx.planned_writes)
        self.assertEqual(agentty_rows(self.dst, "/p")["DefaultSmartModel"], "gpt-6-luna")
        backup_root = m.perform_backup(ctx)

        ctx.plan_mode = False
        m.run_claude_to_agentty(ctx, lossy_decisions={})
        self.assertEqual(agentty_rows(self.dst, "/p"), {
            "DefaultSmartAgent": "claude", "DefaultSmartModel": "claude-opus-5-5"})

        rc = m.restore_from_backup(backup_root, interactive=False, dry_run=False)
        self.assertEqual(rc, 0)
        self.assertEqual(agentty_rows(self.dst, "/p"), {
            "DefaultSmartAgent": "codex", "DefaultSmartModel": "gpt-6-luna"})

    def test_dry_run_never_touches_the_db(self):
        make_agentty_db(self.dst, {"/p": {}}, active="/p")
        (self.src / "settings.json").write_text(json.dumps({"model": "claude-opus-5-5"}))
        with mock.patch("sys.stdout", new=io.StringIO()):
            ctx = make_ctx(self.src, self.dst, dry_run=True)
            m.run_claude_to_agentty(ctx, lossy_decisions={})
        self.assertEqual(agentty_rows(self.dst, "/p"), {})
        self.assertIn(self.dst / "db" / "agentty.db", ctx.planned_writes)

    def test_running_agentty_blocks_the_write(self):
        try:
            import fcntl
        except ImportError:
            self.skipTest("flock probe is POSIX-only")
        make_agentty_db(self.dst, {"/p": {}}, active="/p")
        lock = self.dst / "db" / "agentty.lock"
        lock.touch()
        (self.src / "settings.json").write_text(json.dumps({"model": "claude-opus-5-5"}))
        with open(lock, "r+") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            ctx = make_ctx(self.src, self.dst)
            m.run_claude_to_agentty(ctx, lossy_decisions={})
        self.assertEqual(agentty_rows(self.dst, "/p"), {})
        self.assertTrue(any("agentty is running" in s
                            for s in ctx.report.skipped_unmappable))
        # Released lock → the write goes through.
        ctx = make_ctx(self.src, self.dst)
        m.run_claude_to_agentty(ctx, lossy_decisions={})
        self.assertEqual(agentty_rows(self.dst, "/p")["DefaultSmartModel"],
                         "claude-opus-5-5")

    def test_tool_paths_keep_the_db_root_at_project_scope(self):
        project = self.tmp / "proj"
        project.mkdir()
        with mock.patch.dict(os.environ, {"AGENTTY_ROOT": str(self.tmp / "root")}), \
                mock.patch.object(m.Path, "cwd", return_value=project):
            user = m._tool_paths("agentty", "user", None)
            proj = m._tool_paths("agentty", "project", None)
        self.assertEqual(user["root"], self.tmp / "root")
        self.assertIsNone(user["doc"])
        self.assertEqual(proj["root"], self.tmp / "root")
        self.assertEqual(proj["doc"], project / "AGENTS.md")
        self.assertIn(("agentty", "claude"), m.RUNNERS)
        self.assertIn(("claude", "agentty"), m.RUNNERS)


class DecemberCompatibilityTests(FsTestBase):
    """Regression fixtures for the December upstream schema review."""

    def test_native_v2_mcp_and_legacy_entries_use_native_precedence(self):
        (self.src / "opencode.json").write_text(json.dumps({"mcp": {
            "same": {"type": "remote", "url": "https://old.example/mcp"},
            "legacy": {"type": "local", "command": ["legacy-server"]},
            "timeout": {"catalog": 30000},
            "servers": {
                "same": {"type": "remote", "url": "https://new.example/mcp"},
                "local": {"type": "local", "command": ["server", "--flag"],
                          "cwd": "./tools", "environment": {"MODE": "test"}},
            }}}))
        ctx = make_ctx(self.src, self.dst)
        m.run_opencode_to_codex(ctx, {})
        servers = m.load_toml(self.dst / "config.toml")["mcp_servers"]
        self.assertEqual(set(servers), {"same", "legacy", "local"})
        self.assertEqual(servers["same"]["url"], "https://new.example/mcp")
        self.assertEqual(servers["local"]["args"], ["--flag"])
        self.assertEqual(servers["local"]["env"], {"MODE": "test"})
        self.assertTrue(any("cwd" in x for x in ctx.report.skipped_unmappable))
        self.assertTrue(any("mcp.timeout" in x for x in ctx.report.skipped_unmappable))

    def test_disabled_mcp_servers_are_not_activated(self):
        for spec in ({"enabled": False}, {"disabled": True},
                     {"enabled": True, "disabled": True}):
            with self.subTest(spec=spec):
                (self.src / "opencode.json").write_text(json.dumps({"mcp": {
                    "servers": {"off": {"type": "local", "command": ["server"],
                                          **spec}}}}))
                rep = m.Report(direction="test")
                self.assertEqual(m.opencode_read_mcp(self.src, rep), {})
                self.assertTrue(any("disabled" in x for x in rep.skipped_unmappable))

    def test_native_disabled_false_overrides_legacy_enabled_false(self):
        (self.src / "opencode.json").write_text(json.dumps({"mcp": {"servers": {
            "on": {"type": "local", "command": ["server"],
                   "disabled": False, "enabled": False}}}}))
        self.assertIn("on", m.opencode_read_mcp(self.src))

    def test_merging_mcp_retains_native_servers_and_global_options(self):
        (self.dst / "opencode.json").write_text(json.dumps({"mcp": {
            "timeout": {"execution": 60000}, "servers": {
                "keep": {"type": "remote", "url": "https://keep.example/mcp"}}}}))
        ctx = make_ctx(self.src, self.dst)
        m.opencode_write_mcp(ctx, {"new": {"command": "server"}})
        cfg = m.load_opencode_config(self.dst)
        self.assertEqual(set(cfg["mcp"]["servers"]), {"keep", "new"})
        self.assertEqual(cfg["mcp"]["timeout"], {"execution": 60000})
        self.assertNotIn("new", cfg["mcp"])

    def test_native_config_plan_backup_apply_restore(self):
        path = self.dst / "opencode.json"
        original = json.dumps({"permissions": [], "mcp": {"servers": {
            "keep": {"type": "local", "command": ["keep-server"]}}}})
        path.write_text(original)
        (self.src / "settings.json").write_text(json.dumps({
            "permissions": {"deny": ["Bash(git push:*)"]}}))
        ctx = make_ctx(self.src, self.dst, plan_mode=True)
        m.opencode_write_mcp(ctx, {"new": {"command": "new-server"}})
        m._apply_claude_permissions_opencode(ctx)
        self.assertEqual(ctx.planned_writes, {path})
        self.assertEqual(path.read_text(), original)
        backup = m.perform_backup(ctx)
        ctx.plan_mode = False
        m.opencode_write_mcp(ctx, {"new": {"command": "new-server"}})
        m._apply_claude_permissions_opencode(ctx)
        cfg = m.load_opencode_config(self.dst)
        self.assertEqual(set(cfg["mcp"]["servers"]), {"keep", "new"})
        self.assertEqual(cfg["permissions"][0]["effect"], "deny")
        with mock.patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(m.restore_from_backup(backup, interactive=False,
                                                  dry_run=False), 0)
        self.assertEqual(path.read_text(), original)

    def test_native_permissions_replace_legacy_and_last_duplicate_wins(self):
        cfg = {"permission": {"bash": "allow"}, "permissions": [
            {"action": "shell", "resource": "git *", "effect": "deny"},
            {"action": "shell", "resource": "git status *", "effect": "allow"},
            {"action": "shell", "resource": "git *", "effect": "ask"},
        ]}
        rules = m.opencode_permission_map(cfg)["bash"]
        self.assertEqual(list(rules), ["git status *", "git *"])
        self.assertEqual(rules["git *"], "ask")
        self.assertEqual(m.opencode_permission_map({**cfg, "permissions": []}), {})

    def test_native_permissions_reach_claude_and_codex(self):
        (self.src / "opencode.json").write_text(json.dumps({"permissions": [
            {"action": "shell", "resource": "git status *", "effect": "allow"},
            {"action": "shell", "resource": "git push *", "effect": "deny"},
            {"action": "edit", "resource": "*", "effect": "deny"},
        ]}))
        ctx = make_ctx(self.src, self.dst)
        self.assertTrue(m._detect_opencode_permissions(ctx))
        self.assertTrue(m._detect_opencode_bash_rules(ctx))
        m.run_opencode_to_claude(ctx, {"opencode_permissions": True})
        perms = m.load_json(self.dst / "settings.json")["permissions"]
        self.assertIn("Bash(git status:*)", perms["allow"])
        self.assertIn("Bash(git push:*)", perms["deny"])
        self.assertIn("Write(*)", perms["deny"])
        m.run_opencode_to_codex(ctx, {"opencode_rules": True})
        rules = (self.dst / "rules" / "default.rules").read_text()
        self.assertIn('decision="forbidden"', rules)
        self.assertTrue(any("last-match-wins" in x for x in ctx.report.notes))

    def test_untranslatable_native_rules_are_reported(self):
        rep = m.Report(direction="test")
        cfg = {"permissions": [
            {"action": "*", "resource": "*", "effect": "deny"},
            {"action": "shell", "resource": "*", "effect": "invalid"},
            None,
        ]}
        self.assertEqual(m.opencode_permission_map(cfg, rep), {})
        self.assertEqual(len(rep.skipped_unmappable), 3)

    def test_question_mark_shell_wildcards_are_not_broadened(self):
        (self.src / "opencode.json").write_text(json.dumps({"permissions": [
            {"action": "shell", "resource": "git ?ush *", "effect": "allow"}]}))
        ctx = make_ctx(self.src, self.dst)
        m._apply_opencode_permissions(ctx)
        m._apply_opencode_bash_rules(ctx)
        self.assertFalse((self.dst / "settings.json").exists())
        self.assertFalse((self.dst / "rules" / "default.rules").exists())

    def test_native_permission_merge_preserves_array_and_is_repeatable(self):
        keep = {"action": "read", "resource": "secret/*", "effect": "deny"}
        (self.dst / "opencode.json").write_text(json.dumps({"permissions": [keep]}))
        (self.src / "settings.json").write_text(json.dumps({"permissions": {
            "allow": ["Bash(git status:*)"]}}))
        ctx = make_ctx(self.src, self.dst)
        m._apply_claude_permissions_opencode(ctx)
        m._apply_claude_permissions_opencode(ctx)
        cfg = m.load_opencode_config(self.dst)
        self.assertNotIn("permission", cfg)
        self.assertEqual(cfg["permissions"], [keep, {
            "action": "shell", "resource": "git status*", "effect": "allow"}])

    def test_codex_rules_merge_into_native_permissions(self):
        (self.dst / "opencode.json").write_text('{"permissions": []}')
        (self.src / "rules").mkdir()
        (self.src / "rules" / "default.rules").write_text(
            'prefix_rule(pattern=["git", "push"], decision="forbidden")')
        m._apply_codex_rules_opencode(make_ctx(self.src, self.dst))
        self.assertEqual(m.load_opencode_config(self.dst)["permissions"], [
            {"action": "shell", "resource": "git push*", "effect": "deny"}])

    def test_priority_tier_reaches_claude_and_agentty(self):
        (self.src / "config.toml").write_text(
            'model = "gpt-6.1-sol"\nservice_tier = "priority"\n')
        ctx = make_ctx(self.src, self.dst)
        m.run_codex_to_claude(ctx, {})
        self.assertTrue(m.load_json(self.dst / "settings.json")["fastMode"])
        make_agentty_db(self.dst, {"/p": {}}, active="/p")
        m.run_codex_to_agentty(ctx, {})
        self.assertEqual(agentty_rows(self.dst, "/p")["DefaultSmartSpeedMode"], "fast")

    def test_claude_saved_model_effort_reaches_all_supported_targets(self):
        (self.src / "settings.json").write_text(json.dumps({
            "model": "claude-opus-5-5-20261101[1m]", "effortLevel": "low",
            "modelSettings": {"claude-opus-5-5": {"effortLevel": "high"}}}))
        ctx = make_ctx(self.src, self.dst)
        m.run_claude_to_codex(ctx, {})
        self.assertEqual(m.load_toml(self.dst / "config.toml")["model_reasoning_effort"], "high")
        m.run_claude_to_pi(ctx, {})
        self.assertEqual(m.load_json(self.dst / "settings.json")["defaultThinkingLevel"], "high")
        m.run_claude_to_cursor(ctx, {})
        self.assertEqual(m.cursor_cli_config_read_effort(self.dst), "high")
        make_agentty_db(self.dst, {"/p": {}}, active="/p")
        m.run_claude_to_agentty(ctx, {})
        self.assertEqual(agentty_rows(self.dst, "/p")["DefaultSmartReasoningLevel"], "high")

    def test_claude_local_default_overrides_base_saved_model_effort(self):
        (self.src / "settings.json").write_text(json.dumps({
            "model": "claude-opus-5-5", "modelSettings": {
                "claude-opus-5-5": {"effortLevel": "high"}}}))
        (self.src / "settings.local.json").write_text('{"effortLevel": "low"}')
        ctx = make_ctx(self.src, self.dst)
        m.run_claude_to_codex(ctx, {})
        self.assertEqual(m.load_toml(self.dst / "config.toml")["model_reasoning_effort"], "low")

    def test_claude_unresolved_model_entries_are_reported(self):
        cfg = {"model": "opus", "effortLevel": "medium", "modelSettings": {
            "claude-opus-5-5": {"effortLevel": "high", "autoCompactWindow": 200000}}}
        (self.src / "settings.json").write_text(json.dumps(cfg))
        ctx = make_ctx(self.src, self.dst)
        self.assertEqual(m.claude_effective_effort(ctx, cfg), "medium")
        self.assertTrue(any("modelSettings" in x for x in ctx.report.skipped_unmappable))

    def test_disabled_opencode_agents_are_not_activated(self):
        (self.src / "agents").mkdir()
        for key in ("disable", "disabled"):
            (self.src / "agents" / (key + ".md")).write_text(
                "---\n" + key + ": true\n---\nDisabled agent\n")
        rep = m.Report(direction="test")
        self.assertEqual(m._agents_read_opencode(self.src, rep), [])
        self.assertEqual(len(rep.skipped_unmappable), 2)

    def test_agent_model_variant_is_reported_without_corrupting_model_id(self):
        (self.src / "agents").mkdir()
        (self.src / "agents" / "review.md").write_text(
            "---\nmodel: anthropic/claude-sonnet-5-5#review\n---\nReview\n")
        spec, = m._agents_read_opencode(self.src)
        self.assertEqual(spec.model, "claude-sonnet-5-5")
        self.assertIn("model variant", spec.dropped)

    def test_latest_agentty_claude_catalog_and_google_backend(self):
        self.assertEqual(m._agentty_agent_for_model("gemini-4-neon"), "antigravity")
        make_agentty_db(self.dst, {"/p": {}}, active="/p")
        for model in ("claude-fable-5-2", "claude-haiku-5-5"):
            (self.src / "settings.json").write_text(json.dumps({"model": model}))
            ctx = make_ctx(self.src, self.dst)
            m.run_claude_to_agentty(ctx, {})
            self.assertFalse(any("catalog" in x for x in ctx.report.notes))
            self.assertEqual(agentty_rows(self.dst, "/p")["DefaultSmartModel"], model)


if __name__ == "__main__":
    unittest.main()
