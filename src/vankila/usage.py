"""What vankila keeps on disk: images, sandbox disks and per-project state."""

from __future__ import annotations

import json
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
    size: int
    users: list[str] = field(default_factory=list)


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
    other: int          # build logs, leftover build directories
    smolvm_available: bool

    @property
    def total(self) -> int:
        return (sum(i.size for i in self.images) + sum(s.disk + s.state_size for s in self.sandboxes)
                + self.other)

    def unknown_images(self) -> list[Sandbox]:
        """Sandboxes whose image can't be told. Pruning could break them."""
        return [s for s in self.sandboxes if s.state != "removed" and s.image is None]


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
    other = 0
    if images_dir().is_dir():
        for entry in sorted(images_dir().iterdir()):
            if entry.is_dir() and (entry / "base.smolmachine").exists():
                users = [s.root for s in sandboxes if s.image == entry.name and s.state != "removed"]
                images.append(Image(entry.name, entry, tree_size(entry)[0], users))
            elif entry.is_dir():
                other += tree_size(entry)[0]
            elif entry.is_file():
                other += entry.stat().st_blocks * 512
    return Usage(images=images, sandboxes=sandboxes, other=other, smolvm_available=smol is not None)


def prunable(usage: Usage, keep: set[str]) -> list[Image]:
    """Images no sandbox was created from, apart from those in `keep`."""
    return [image for image in usage.images if not image.users and image.hash not in keep]
