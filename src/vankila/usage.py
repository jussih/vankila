"""What vankila keeps on disk: images, sandbox disks and per-project state."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path

from .config import data_home, state_home
from .smol import Smol, tree_size


def images_dir() -> Path:
    return data_home() / "images"


def projects_dir() -> Path:
    return state_home() / "projects"


@dataclass
class Image:
    hash: str
    path: Path
    size: int           # with its build log
    built: float        # when base.smolmachine was written, epoch seconds
    used: float         # the directory's mtime: a sandbox start touches it, as does a build
    users: list[str] = field(default_factory=list)

    @property
    def log(self) -> Path:
        return self.path.with_name(f"{self.hash}.log")


@dataclass
class Sandbox:
    machine: str
    root: str
    state: str          # the VM's state, or "removed" when only harness state is left
    disk: int           # the VM's own disk on the host, allocated bytes
    state_size: int     # projects/<machine>/: harness sessions, snapshots
    image: str | None   # the image hash it was created from, if known


@dataclass
class Usage:
    images: list[Image]
    sandboxes: list[Sandbox]
    leftovers: list[tuple[Path, int]]   # logs of deleted images, unfinished builds
    smolvm_available: bool

    @property
    def other(self) -> int:
        return sum(size for _path, size in self.leftovers)

    @property
    def total(self) -> int:
        return (sum(i.size for i in self.images) + sum(s.disk + s.state_size for s in self.sandboxes)
                + self.other)


def _desired(machine: str) -> dict:
    try:
        data = json.loads((projects_dir() / machine / "desired.json").read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _image_hash(desired: dict) -> str | None:
    image_id = desired.get("image")
    return image_id.split("-", 1)[0] if isinstance(image_id, str) and image_id else None


def _root_from(desired: dict) -> str | None:
    """The project path, from the first mount, for state whose machine is gone."""
    mounts = desired.get("mounts")
    if isinstance(mounts, list) and mounts and isinstance(mounts[0], str):
        return mounts[0].rsplit(":", 1)[0]
    return None


def collect(smol: Smol | None) -> Usage:
    """`smol` may be None when smolvm isn't installed: then there are no VM disks to count."""
    sandboxes: list[Sandbox] = []
    seen: set[str] = set()
    machines = [m for m in smol.machines() if (m.get("labels") or {}).get("vankila")] if smol else []
    for machine in machines:
        name = str(machine.get("name", ""))
        seen.add(name)
        desired = _desired(name)
        disk = smol.disk_usage(name) if smol else None
        state_dir = projects_dir() / name
        sandboxes.append(Sandbox(
            machine=name,
            root=str((machine.get("labels") or {}).get("vankila.root") or name),
            state=str(machine.get("state", "?")),
            disk=disk[0] if disk else 0,
            state_size=tree_size(state_dir)[0] if state_dir.is_dir() else 0,
            image=_image_hash(desired),
        ))
    if projects_dir().is_dir():
        for state_dir in sorted(projects_dir().iterdir()):
            if state_dir.name in seen or not state_dir.is_dir():
                continue
            desired = _desired(state_dir.name)
            # Without smolvm there's no telling whether the machine still exists,
            # so it isn't called removed and still counts as using its image.
            sandboxes.append(Sandbox(
                machine=state_dir.name,
                root=_root_from(desired) or state_dir.name,
                state="removed" if smol else "unknown",
                disk=0,
                state_size=tree_size(state_dir)[0],
                image=_image_hash(desired),
            ))

    images: list[Image] = []
    leftovers: list[tuple[Path, int]] = []
    if images_dir().is_dir():
        entries = sorted(images_dir().iterdir())
        built = {e.name for e in entries if e.is_dir() and (e / "base.smolmachine").exists()}
        for entry in entries:
            if entry.name in built:
                users = [s.root for s in sandboxes if s.image == entry.name and s.state != "removed"]
                log = entry.with_name(f"{entry.name}.log")
                size = tree_size(entry)[0] + (log.stat().st_blocks * 512 if log.is_file() else 0)
                built_at = (entry / "base.smolmachine").stat().st_mtime
                images.append(Image(entry.name, entry, size, built_at, entry.stat().st_mtime, users))
            elif entry.suffix == ".log" and entry.stem in built:
                continue
            elif entry.is_dir():
                leftovers.append((entry, tree_size(entry)[0]))
            elif entry.is_file():
                leftovers.append((entry, entry.stat().st_blocks * 512))
    images.sort(key=lambda i: i.built)
    return Usage(images=images, sandboxes=sandboxes, leftovers=leftovers, smolvm_available=smol is not None)


# A build writes its log and staging directory as it goes, and a sandbox being created
# isn't recorded as using its image until it exists: leave anything this young alone.
MIN_AGE_S = 3600


def _age(path: Path, now: float) -> float:
    """Seconds since `path` changed; 0 if it just went away, as a build's staging directory does."""
    try:
        return now - path.lstat().st_mtime
    except FileNotFoundError:
        return 0


@dataclass
class PrunePlan:
    images: list[Image]
    leftovers: list[tuple[Path, int]]
    blocked_by: list[Sandbox]   # sandboxes whose image is unknown, so no image is pruned

    @property
    def size(self) -> int:
        return sum(i.size for i in self.images) + sum(size for _path, size in self.leftovers)


def plan_prune(usage: Usage, keep: set[str]) -> PrunePlan:
    """Images no sandbox was created from, apart from those in `keep`, and old build leftovers."""
    now = time.time()
    leftovers = [(path, size) for path, size in usage.leftovers if _age(path, now) >= MIN_AGE_S]
    # A sandbox reads its image while it runs, so a wrong guess would break it.
    blocked_by = [s for s in usage.sandboxes if s.state != "removed" and s.image is None]
    images = [] if blocked_by else [i for i in usage.images if not i.users and i.hash not in keep
                                    and _age(i.path, now) >= MIN_AGE_S]
    return PrunePlan(images, leftovers, blocked_by)
