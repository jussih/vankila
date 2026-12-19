"""The `vk` command. Anything that isn't a vk command runs inside the sandbox."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from . import __version__, audit, image, sandbox, trust, usage
from .config import (
    PROJECT_FILE,
    Project,
    add_allowed_host,
    check_mountable,
    load_project,
    project_from_text,
    render_template,
    write_project_file,
)
from .secrets import BUILTIN, delete_secret, resolve_bindings, save_secret
from .smol import SMOLVM_VERSION, Smol, check_kvm, find_binary
from .ui import Fail, bold, clean, confirm, dim, green, human_size, info, ok, red, say, warn, yellow

HELP = f"""\
{bold("vk")} runs coding agents in micro-VMs, with your project mounted, egress filtered by an
allow list, and secrets that never enter the VM.

{bold("Run things")}
  vk claude [args]       Claude Code in this project's sandbox
  vk pi [args]           pi in this project's sandbox
  vk shell               a shell in the sandbox
  vk <anything>          any command in the sandbox, e.g. `vk cargo test`

{bold("Set up")}
  vk auth                show credentials; `vk auth claude` stores a token
  vk init                write a vankila.toml for this project
  vk trust               review and approve a changed vankila.toml
  vk doctor              check that everything works
  vk selftest            prove the isolation on real VMs, with dummy secrets

{bold("Network")}
  vk status              this sandbox's state, allow list and credentials
  vk allow <host>        allow a host for this project
  vk blocked             what the sandbox tried to reach and couldn't
  vk audit               the security event log, for looking back at a session

{bold("Manage")}
  vk ls                  all sandboxes and images, with the disk they use
  vk prune               delete images no sandbox uses, and build leftovers
  vk stop                stop this sandbox (it restarts in about a second)
  vk rm [PATH] [--state] delete this sandbox, or the one vk ls lists for PATH;
                         --state also drops harness sessions
  vk build [--refresh]   build the image; --refresh updates all tools

No setup is needed: the first run in a project writes the same vankila.toml as `vk init`.
Options: -y/--yes skips prompts, -C DIR picks the project.
"""


def _write_init(directory: Path, pinned: bool = False) -> str:
    """Write and approve the starter vankila.toml. Every way a project gets one comes here."""
    text = render_template(directory, pinned)
    try:
        write_project_file(directory, text, create=True)
    except OSError as err:
        raise Fail(f"could not write {directory / PROJECT_FILE}: {err.strerror}",
                   "a sandbox needs one: make the directory writable, or write it yourself") from err
    project = Project(root=directory, cwd=directory, config={})
    trust.record(project, text)
    audit.record(project, "init.written", sha256=audit.text_digest(text))
    ok(f"Wrote {directory / PROJECT_FILE}")
    return text


def _ensure_project_file(cwd: Path) -> None:
    """A sandbox always runs with a vankila.toml: write the starter file where there is none.

    Run after trust.check_deleted_configs, so a deleted approved file has been accepted
    first and isn't silently replaced.
    """
    project = load_project(cwd, read_project_file=False)
    if os.path.lexists(project.root / PROJECT_FILE):
        return
    check_mountable(project.root)
    if project.state_dir.exists() and not trust.had_file(project):
        # It ran on the settings a file sits on, from before projects always had one.
        # Pin those, so the sandbox isn't recreated or its allow list cut under it.
        _write_init(project.root, pinned=True)
        info(dim("This sandbox ran without a config. The file keeps the values it used: edit it as you like."))
        return
    _write_init(project.root)
    info(dim("A starter config for this new sandbox. Edit it to change what's allowed and more."))


def _is_global(argv: list[str]) -> bool:
    if argv[0] in GLOBAL_COMMANDS:
        return True
    if argv[0] == "auth":
        # Storing or forgetting a secret is host-wide. Only a project's own
        # [credentials.*] name needs its file, to know the name exists.
        names = [arg for arg in argv[1:] if not arg.startswith("-")]
        builtin = {provider.name for provider in BUILTIN}
        return bool(names) and ("--rm" in argv[1:] or names[0] in builtin)
    if argv[0] == "rm":
        # `vk rm PATH` names its sandbox, so the directory it runs from doesn't matter.
        return any(not arg.startswith("-") for arg in argv[1:])
    return False


def _project_for(argv: list[str], directory: str | None) -> Project:
    cwd = Path(directory).resolve() if directory else Path.cwd().resolve()
    command = argv[0]
    if _is_global(argv) or command in UNAPPROVED_OK:
        # Never read vankila.toml: the settings come from the defaults and config.toml.
        return load_project(cwd, read_project_file=False)
    needs_file = command not in COMMANDS or command in SANDBOX_COMMANDS or command == "allow"
    if needs_file:
        trust.check_deleted_configs(cwd)
        _ensure_project_file(cwd)
    return trust.load_approved(cwd, require_file=needs_file)


def _in_sandbox(project: Project, command: list[str], assume_yes: bool) -> int:
    return sandbox.run_in_sandbox(Smol(), project, command, assume_yes)


def _warn_no_auth(project: Project, *envs: str) -> None:
    bound = {binding.env for binding in resolve_bindings(project)}
    if not bound & set(envs):
        names = {provider.env: provider.name for provider in BUILTIN}
        warn(f"No credential for this harness yet. Set one on the host: vk auth {names[envs[0]]}")


def cmd_claude(project: Project, argv: list[str], assume_yes: bool) -> int:
    _warn_no_auth(project, "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")
    harness = project.config["harness"]["claude"]
    command = []
    bound = {binding.env for binding in resolve_bindings(project)}
    both = {"CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"} <= bound
    if both and project.config["auth"]["claude"] == "oauth":
        # An API key would outrank the subscription token.
        command += ["env", "-u", "ANTHROPIC_API_KEY"]
    command.append("claude")
    if harness.get("skip_permissions", True):
        command.append("--dangerously-skip-permissions")
    return _in_sandbox(project, command + argv, assume_yes)


PI_CREDENTIAL_ENVS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY",
                      "MISTRAL_API_KEY", "GEMINI_API_KEY")


def cmd_pi(project: Project, argv: list[str], assume_yes: bool) -> int:
    _warn_no_auth(project, *PI_CREDENTIAL_ENVS)
    return _in_sandbox(project, ["pi", *argv], assume_yes)


def cmd_shell(project: Project, argv: list[str], assume_yes: bool) -> int:
    # Not a login shell: Debian's /etc/profile would reset PATH.
    return _in_sandbox(project, ["bash", *argv], assume_yes)


def cmd_init(project: Project, argv: list[str], assume_yes: bool) -> int:
    path = project.cwd / PROJECT_FILE
    if os.path.lexists(path):
        info(f"{path} already exists")
        return 0
    _write_init(project.cwd)
    return 0


def cmd_trust(project: Project, argv: list[str], assume_yes: bool) -> int:
    had_approval = trust.approved_text(project) is not None
    if trust.ensure_trusted(project, force_prompt=True) is None:
        if had_approval:
            ok(f"Accepted the deletion of {PROJECT_FILE}. The next sandbox run writes a new one.")
        else:
            info(f"No {PROJECT_FILE} here")
        return 0
    ok(f"Approved {project.root / PROJECT_FILE}")
    return 0


def cmd_auth(project: Project, argv: list[str], assume_yes: bool) -> int:
    parser = argparse.ArgumentParser(prog="vk auth")
    parser.add_argument("name", nargs="?")
    parser.add_argument("--rm", action="store_true", help="forget a stored secret")
    args = parser.parse_args(argv)
    if not args.name:
        return _auth_table(project)
    if args.rm:
        removed = delete_secret(args.name)
        audit.record(project, "auth.removed", name=args.name, was_stored=removed)
        ok(f"Forgot {args.name}") if removed else info(f"{args.name} wasn't stored")
        return 0
    known = {provider.name for provider in BUILTIN} | set(project.config["credentials"])
    if args.name not in known:
        raise Fail(f"unknown credential {args.name!r}", f"known: {', '.join(sorted(known))}")
    if args.name == "claude" and sys.stdin.isatty():
        info("Get a token by running `claude setup-token` on your host, then paste it here.")
    value = getpass.getpass(f"{args.name} secret (hidden): ").strip() if sys.stdin.isatty() else sys.stdin.read().strip()
    if not value:
        raise Fail("no value given")
    save_secret(args.name, value)
    audit.record(project, "auth.stored", name=args.name)
    ok(f"Stored {args.name} on the host. Sandboxes only ever get a placeholder.")
    smol_path = find_binary()
    if smol_path:
        smol = Smol(smol_path)
        status = smol.status(project.machine)
        if status and status.get("state") == "running":
            info("Restart to pick it up: vk stop")
    return 0


def _auth_table(project: Project) -> int:
    bindings = {binding.name: binding for binding in resolve_bindings(project)}
    say(bold("Credentials") + dim("  (real values stay on the host, injected at the VM boundary)"))
    for provider in BUILTIN:
        binding = bindings.get(provider.name)
        if binding:
            hosts = ", ".join(binding.hosts)
            say(f"  {green('✓')} {provider.name:<11} {dim(provider.env):<30} from {binding.source} → {hosts}")
        else:
            say(f"  {dim('·')} {provider.name:<11} {dim(provider.label + f': vk auth {provider.name}')}")
    for name in project.config["credentials"]:
        binding = bindings.get(name)
        mark = green("✓") if binding else yellow("!")
        detail = f"from {binding.source}" if binding else f"no value: vk auth {name}"
        say(f"  {mark} {name:<11} {detail}")
    return 0


def cmd_status(project: Project, argv: list[str], assume_yes: bool) -> int:
    say(f"{bold(project.slug)}  {dim(str(project.root))}")
    state = "not created"
    binary = find_binary()
    smol = status = None
    if binary:
        smol = Smol(binary)
        status = smol.status(project.machine)
        if status:
            state = status.get("state", "unknown")
    color = green if state == "running" else dim
    say(f"  state     {color(state)}  {dim(project.machine)}")
    say(f"  guest     {project.guest_root}")
    if not os.path.lexists(project.root / PROJECT_FILE):
        say(f"  config    {yellow(f'no {PROJECT_FILE} yet')}  {dim('the first sandbox run writes one')}")
        return _auth_table(project)
    sandbox_cfg = project.config["sandbox"]
    size = f"{sandbox_cfg['cpus']} vCPU, {sandbox_cfg['memory']} MiB"
    if smol and status and state == "running":
        used = smol.memory_used(project.machine, status.get("pid"))
        if used is not None:
            size += f" ({human_size(used)} in use)"
    say(f"  size      {size}")
    if smol and status:
        usage = smol.disk_usage(project.machine)
        if usage:
            say(f"  disk      {human_size(usage[0])} on host {dim(f'({human_size(usage[1])} provisioned)')}")
    registries = project.config["registries"]
    say(f"  cooldown  {registries['cooldown_days']} days (not cargo: unsupported upstream)")
    say(bold("Egress allow list") + dim("  (limits accidents, not a determined guest: see the README)"))
    for host in project.allowed_hosts():
        say(f"  {host}")
    return _auth_table(project)


def cmd_allow(project: Project, argv: list[str], assume_yes: bool) -> int:
    parser = argparse.ArgumentParser(prog="vk allow")
    parser.add_argument("hosts", nargs="+")
    args = parser.parse_args(argv)
    # Start from the approved text and confirm the file still matches it, so
    # this can't approve an edit the guest made after the trust check.
    text = trust.approved_text(project) or ""
    if (trust.read_project_file(project.root) or "") != text:
        raise Fail(f"{PROJECT_FILE} changed just now", "review it with `vk trust`, then retry")
    for host in args.hosts:
        if host in project.allowed_hosts():
            info(f"{host} is already allowed")
            continue
        text = add_allowed_host(text, host)
        project = project_from_text(project.root, project.cwd, text)
        project.allowed_hosts()
        write_project_file(project.root, text)
        trust.record(project, text)
        audit.record(project, "allow.added", host=host, sha256=audit.text_digest(text))
        ok(f"Allowed {host} in {PROJECT_FILE}")
    binary = find_binary()
    if binary:
        smol = Smol(binary)
        status = smol.status(project.machine)
        if status and status.get("state") == "running":
            sandbox._sync_allowlist(smol, project, status)
    return 0


def cmd_blocked(project: Project, argv: list[str], assume_yes: bool) -> int:
    smol = Smol()
    events = audit.collect_denials(smol, project)
    if not events:
        ok("Nothing blocked")
        return 0
    for event in events:
        when = str(event.get("timestamp", ""))[:19].replace("T", " ")
        # Destinations come from guest traffic, so they aren't safe to print raw.
        say(f"  {dim(clean(when))}  {clean(str(event.get('operation', '?'))):<8} {clean(str(event.get('dest', '?')))}")
    return 0


def cmd_audit(project: Project, argv: list[str], assume_yes: bool) -> int:
    parser = argparse.ArgumentParser(prog="vk audit")
    parser.add_argument("-n", type=int, default=50, help="show the last N events (0 for all)")
    parser.add_argument("--json", action="store_true", help="print raw JSON lines")
    parser.add_argument("--path", action="store_true", help="print where the log is")
    parser.add_argument("--event", help="only events whose name starts with this, e.g. egress")
    args = parser.parse_args(argv)
    if args.path:
        print(audit.log_path(project))
        return 0
    entries = audit.read_entries(project)
    if args.event:
        entries = [e for e in entries if str(e.get("event", "")).startswith(args.event)]
    if args.n:
        entries = entries[-args.n:]
    if not entries:
        info(f"No audit events yet. The log is {audit.log_path(project)}")
        return 0
    common = {"ts", "event", "session", "pid", "machine", "root"}
    for entry in entries:
        if args.json:
            print(json.dumps(entry))
            continue
        when = str(entry.get("ts", ""))[:23].replace("T", " ")
        detail = {k: v for k, v in entry.items() if k not in common and k != "text"}
        # Fields can come from guest traffic, so they aren't safe to print raw.
        say(f"  {dim(clean(when))} {dim(clean(str(entry.get('session', ''))))} "
            f"{clean(str(entry.get('event', '?'))):<22} {clean(json.dumps(detail))}")
    return 0


def _default_image(project: Project) -> str:
    """The image a project with no [tools] of its own uses. Pruning it would mean a rebuild."""
    return image.image_hash(project.config["tools"])


def cmd_ls(project: Project, argv: list[str], assume_yes: bool) -> int:
    argparse.ArgumentParser(prog="vk ls", description="sandboxes and images, with the disk they use").parse_args(argv)
    binary = find_binary()
    found = usage.collect(Smol(binary) if binary else None)
    default = _default_image(project)
    plan = usage.plan_prune(found, {default})

    images_total = sum(i.size for i in found.images)
    say(f"{bold('Images')}  {human_size(images_total)}  {dim(str(usage.images_dir()))}")
    if not found.images:
        say(f"  {dim('none built')}")
    else:
        say(dim(f"  {'':<12}  {'built':<16}  {'last used':<16}  {'size':>10}"))
    for img in found.images:
        if img.users:
            who = clean(img.users[0]) + (f" and {len(img.users) - 1} more" if len(img.users) > 1 else "")
            note = f"used by {who}"
        elif img.hash == default:
            note = dim("default image, kept by vk prune")
        else:
            note = yellow("unused")
        built, used = (datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M") for t in (img.built, img.used))
        say(f"  {img.hash}  {dim(built)}  {dim(used)}  {human_size(img.size):>10}  {note}")
    say("")

    vm_total = sum(s.disk for s in found.sandboxes)
    state_total = sum(s.state_size for s in found.sandboxes)
    say(f"{bold('Sandboxes')}  {human_size(vm_total)} disks, {human_size(state_total)} state"
        f"  {dim(str(usage.projects_dir()))}")
    if not found.sandboxes:
        say(f"  {dim('none yet. Try: vk claude')}")
    if found.sandboxes:
        say(dim(f"  {'':<9} {'disk':>10} {'state':>10}"))
    for box in found.sandboxes:
        color = green if box.state == "running" else dim
        disk = human_size(box.disk) if box.state not in ("removed", "unknown") else "-"
        say(f"  {color(f'{box.state:<9}')} {disk:>10} {human_size(box.state_size):>10}  {clean(box.root)}")
    if not found.smolvm_available:
        say(f"  {dim('smolvm is not installed, so VM disks are not counted')}")
    if found.other:
        say(f"{bold('Other')}  {human_size(found.other)}  {dim('logs of deleted images, unfinished builds')}")

    line = f"{bold('Total')}  {human_size(found.total)}"
    if plan.size:
        line += f"  {dim('·')} vk prune frees {human_size(plan.size)}"
    say(line)
    if any(box.state == "removed" for box in found.sandboxes):
        say(dim("  State of removed sandboxes holds harness sessions. To drop it: vk rm <path> --state"))
    return 0


def cmd_prune(project: Project, argv: list[str], assume_yes: bool) -> int:
    parser = argparse.ArgumentParser(prog="vk prune", description="delete images no sandbox uses")
    parser.add_argument("-n", "--dry-run", action="store_true", help="only show what would be deleted")
    args = parser.parse_args(argv)
    binary = find_binary()
    found = usage.collect(Smol(binary) if binary else None)
    default = _default_image(project)

    plan = usage.plan_prune(found, {default})
    if plan.blocked_by:
        warn("Keeping all images: no record of which image these sandboxes use:")
        for box in plan.blocked_by:
            say(f"  {clean(box.root)}")
        say(dim("  `vk rm` them (from their project directories), then prune again."))
    images, leftovers = plan.images, plan.leftovers
    if not images and not leftovers:
        ok("Nothing to prune")
        return 0
    for img in images:
        say(f"  {img.hash}  {human_size(img.size):>10}  unused image")
    for path, size in leftovers:
        say(f"  {clean(path.name)}  {human_size(size):>10}  {dim('leftover from a build')}")
    total = human_size(plan.size)
    if args.dry_run:
        info(f"Would free {total}")
        return 0
    if not assume_yes:
        if not sys.stdin.isatty():
            raise Fail("vk prune deletes files and there's no terminal to confirm", "pass -y: vk -y prune")
        if not confirm(f"Delete these, freeing {total}?", default=False):
            info("Nothing deleted")
            return 0
    for img in images:
        shutil.rmtree(img.path, ignore_errors=True)
        img.log.unlink(missing_ok=True)
    for path, _size in leftovers:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)
    kept = dim(f"  (kept the default image {default})") if any(i.hash == default for i in found.images) else ""
    ok(f"Freed {total}{kept}")
    return 0


def cmd_stop(project: Project, argv: list[str], assume_yes: bool) -> int:
    smol = Smol()
    audit.collect_denials(smol, project)
    smol.stop(project.machine)
    audit.record(project, "vm.stop", reason="vk stop")
    ok("Stopped")
    return 0


def cmd_rm(project: Project, argv: list[str], assume_yes: bool) -> int:
    parser = argparse.ArgumentParser(prog="vk rm")
    parser.add_argument("path", nargs="?", help="a sandbox's project path, or machine name, as vk ls lists it")
    parser.add_argument("--state", action="store_true", help="also delete harness sessions and config")
    args = parser.parse_args(argv)
    smol = Smol()
    vm_exists = True
    if args.path is not None:
        project, vm_exists = _listed_sandbox(smol, args.path, args.state)
    if vm_exists:
        audit.collect_denials(smol, project)
        smol.stop(project.machine)
        smol.delete(project.machine)
    audit.record(project, "vm.delete", reason="vk rm", state_removed=args.state)
    if args.state:
        shutil.rmtree(project.state_dir, ignore_errors=True)
    ok("Removed the sandbox" + (" and its harness state" if args.state else ". Your project is untouched."))
    return 0


# What Project.machine makes. A name from smolvm or a directory listing builds a path to delete,
# so anything else, such as one holding "/" or "..", is refused.
MACHINE_NAME = re.compile(r"vk-[A-Za-z0-9_-]{1,40}-[0-9a-f]{8}")


def _listed_sandbox(smol: Smol, path: str, state: bool) -> tuple[Project, bool]:
    """The sandbox `vk ls` lists under exactly this path or machine name, never a parent's,
    and whether its VM still exists."""
    expanded = Path(path).expanduser()
    # The directory may be gone, and then there is nothing to resolve.
    wanted = {os.path.abspath(expanded)}
    if expanded.exists():
        wanted.add(str(expanded.resolve()))
    matches = [b for b in usage.collect(smol).sandboxes if b.root in wanted or b.machine == path]
    if not matches:
        raise Fail(f"no sandbox for {path}", "vk ls lists them, by project path")
    if len(matches) > 1:
        raise Fail(f"{path} matches {len(matches)} sandboxes: {', '.join(b.machine for b in matches)}",
                   "give the machine name of the one to remove")
    box = matches[0]
    if not MACHINE_NAME.fullmatch(box.machine):
        raise Fail(f"refusing to remove {box.machine!r}: not a sandbox name vk makes")
    if box.state == "removed" and not state:
        raise Fail(f"the sandbox for {path} is already removed",
                   "only harness state is left; add --state to delete it")
    root = Path(box.root)
    # The machine's own name: when its project path is unknown, `root` is only a label.
    project = Project(root=root, cwd=root, config={}, machine_name=box.machine)
    if project.state_dir.parent != usage.projects_dir():
        raise Fail(f"refusing to remove {box.machine!r}: its state isn't under {usage.projects_dir()}")
    # A removed sandbox has no VM: deleting by name could only hit some other machine.
    return project, box.state != "removed"


def cmd_build(project: Project, argv: list[str], assume_yes: bool) -> int:
    parser = argparse.ArgumentParser(prog="vk build")
    parser.add_argument("--refresh", action="store_true", help="rebuild, updating all tools")
    args = parser.parse_args(argv)
    check_kvm()
    tools = project.config["tools"]
    if image.image_path(tools).exists() and not args.refresh:
        ok(f"Image is up to date ({image.image_hash(tools)})")
        return 0
    image.build(Smol(), project, refresh=args.refresh)
    return 0


def cmd_doctor(project: Project, argv: list[str], assume_yes: bool) -> int:
    failures = 0

    def check(label: str, passed: bool, hint: str = "") -> None:
        nonlocal failures
        failures += not passed
        mark = green("✓") if passed else red("✗")
        say(f"  {mark} {label}" + (f"  {dim(hint)}" if hint and not passed else ""))

    binary = find_binary()
    check(f"smolvm ({binary or 'missing'})", bool(binary), "vk offers to install it, or put it on your PATH")
    try:
        check_kvm()
        check("KVM", True)
    except Fail as err:
        check("KVM", False, str(err))
    tools = project.config["tools"]
    built = image.image_path(tools).exists()
    check(f"image {image.image_hash(tools)}", built, "vk build")
    bindings = {binding.env for binding in resolve_bindings(project)}
    check("Claude Code credential", bool(bindings & {"CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"}), "vk auth claude")
    check("pi credential", bool(bindings & set(PI_CREDENTIAL_ENVS)), "vk auth anthropic (or openai, openrouter, mistral, gemini)")
    # Optional: a GitHub token is only bound when you ask for one.
    mark = green("✓") if "GH_TOKEN" in bindings else dim("·")
    say(f"  {mark} GitHub credential" + ("" if "GH_TOKEN" in bindings else f"  {dim('optional: vk auth github')}"))
    return 1 if failures else 0


def cmd_selftest(project: Project, argv: list[str], assume_yes: bool) -> int:
    from .selftest import run

    return run()


COMMANDS = {
    "claude": cmd_claude,
    "pi": cmd_pi,
    "shell": cmd_shell,
    "sh": cmd_shell,
    "init": cmd_init,
    "trust": cmd_trust,
    "auth": cmd_auth,
    "status": cmd_status,
    "allow": cmd_allow,
    "blocked": cmd_blocked,
    "audit": cmd_audit,
    "ls": cmd_ls,
    "prune": cmd_prune,
    "stop": cmd_stop,
    "rm": cmd_rm,
    "build": cmd_build,
    "doctor": cmd_doctor,
    "selftest": cmd_selftest,
}
# Commands that start the sandbox, besides anything that isn't a vk command. They need an
# approved vankila.toml, and write the starter file where there is none.
SANDBOX_COMMANDS = ("claude", "pi", "shell", "sh")
# Work anywhere: about the host or every sandbox, never one project, so they never read
# vankila.toml. `vk auth <name>` for a built-in credential is one too: see _is_global.
# `ls` and `prune` know the image a new project would use, from the defaults and config.toml.
GLOBAL_COMMANDS = ("ls", "prune", "selftest")
# About this location, but they must work while vankila.toml is unapproved, or even
# unparseable. `audit` most of all: a tampered file is when you want the log.
UNAPPROVED_OK = ("trust", "init", "audit")
# Every other command loads this project's approved file, if it has one.


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    assume_yes = False
    directory = None
    while argv and argv[0] in ("-y", "--yes", "-C"):
        flag = argv.pop(0)
        if flag == "-C":
            if not argv:
                print("vk: -C needs a directory", file=sys.stderr)
                return 2
            directory = argv.pop(0)
        else:
            assume_yes = True
    if not argv or argv[0] in ("-h", "--help", "help"):
        say(HELP)
        return 0
    if argv[0] in ("-V", "--version"):
        print(f"vankila {__version__} (smolvm {SMOLVM_VERSION})")
        return 0
    try:
        project = _project_for(argv, directory)
        handler = COMMANDS.get(argv[0])
        if handler:
            return handler(project, argv[1:], assume_yes)
        if argv[0] == "--":
            argv = argv[1:]
        return _in_sandbox(project, argv, assume_yes)
    except Fail as err:
        say(f"{red('error:')} {err}")
        if err.hint:
            say(f"  {dim(err.hint)}")
        return 1
    except KeyboardInterrupt:
        return 130
    except subprocess.CalledProcessError as err:
        say(f"{red('error:')} {err}")
        return err.returncode or 1
