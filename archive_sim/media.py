"""可拆卸介质（物理世界一侧）。

一个物理卷 = 架子上的一个目录：
  VOLUME.json    卷头：格式化时写入，记录卷身份（uuid + 标签）
  objects/       卷内对象字节
  MANIFEST.json  封盘清单：写机封盘时写入，是介质自述"我实际装了什么"的凭证

关键设定：服务只能通过 Library 的挂载/卸载事件接触介质；
架子（shelf）本身对服务不可见 —— 服务无法偷偷扫描未挂载的卷。
"""

from __future__ import annotations

import json
import os
import uuid as uuidlib
from dataclasses import dataclass, field
from pathlib import Path

from .common import is_safe_name, sha256_file

VOLUME_FILE = "VOLUME.json"
MANIFEST_FILE = "MANIFEST.json"
OBJECTS_DIR = "objects"


def write_json(path: Path, obj) -> None:
    """原子写入 + fsync：模拟"落盘才算数"。"""
    path = Path(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_json(path: Path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


@dataclass
class MediaCheck:
    """介质自校验结果。"""

    ok: bool
    header: dict | None
    manifest: dict | None
    problems: list[str] = field(default_factory=list)


def inspect_media(path) -> MediaCheck:
    """介质自校验：卷头与清单互相一致、清单内对象逐字节对得上。

    只证明"这盘介质自洽且内容完整"，不证明它属于哪个档案的哪个序号 ——
    那是服务侧用计划来核对的事。
    """
    path = Path(path)
    problems: list[str] = []
    header = read_json(path / VOLUME_FILE)
    manifest = read_json(path / MANIFEST_FILE)
    if header is None:
        return MediaCheck(False, None, manifest, ["卷头缺失或损坏"])
    if manifest is None:
        return MediaCheck(False, header, None, ["无封盘清单（空卷或未封盘）"])
    if manifest.get("volume_uuid") != header.get("volume_uuid"):
        problems.append(
            f"清单卷号 {manifest.get('volume_uuid')} 与卷头 {header.get('volume_uuid')} 不一致"
        )
    if manifest.get("label") != header.get("label"):
        problems.append("清单标签与卷头标签不一致")
    for obj in manifest.get("objects", []):
        name = obj.get("name")
        if not is_safe_name(name):
            problems.append(f"非法对象名: {name!r}")
            continue
        p = path / OBJECTS_DIR / name
        if not p.exists():
            problems.append(f"对象缺失: {name}")
            continue
        if sha256_file(p) != obj.get("sha256"):
            problems.append(f"对象哈希不符: {name}")
    return MediaCheck(not problems, header, manifest, problems)


class Library:
    """物理世界：卷库（架子）+ 挂载动作。服务对它不可见，只能收挂载事件。"""

    def __init__(self, root, clock) -> None:
        self.root = Path(root)
        (self.root / "shelf").mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self.mounts: dict[str, str] = {}  # machine_id -> volume_uuid
        self._on_mount = None
        self._on_unmount = None

    def set_mount_listener(self, cb) -> None:
        self._on_mount = cb

    def set_unmount_listener(self, cb) -> None:
        self._on_unmount = cb

    def format_blank(self, label: str, created_by: str, volume_uuid: str | None = None) -> str:
        """格式化出一盘空卷：只有卷头，没有 MANIFEST。

        标签由人指定（可以重复 —— 同名空卷就是这么来的）；
        uuid 是这盘介质唯一的物理身份。
        """
        vid = volume_uuid or uuidlib.uuid4().hex[:12]
        d = self.root / "shelf" / vid
        if d.exists():
            raise ValueError(f"卷 uuid 已存在: {vid}")
        (d / OBJECTS_DIR).mkdir(parents=True)
        write_json(
            d / VOLUME_FILE,
            {
                "volume_uuid": vid,
                "label": label,
                "created_by": created_by,
                "created_tick": self.clock.next(),
            },
        )
        return vid

    def path_of(self, volume_uuid: str) -> Path:
        return self.root / "shelf" / volume_uuid

    def mount(self, volume_uuid: str, machine_id: str) -> Path:
        if machine_id in self.mounts:
            raise RuntimeError(f"{machine_id} 已挂载卷 {self.mounts[machine_id]}")
        if not self.path_of(volume_uuid).exists():
            raise RuntimeError(f"卷不存在: {volume_uuid}")
        self.mounts[machine_id] = volume_uuid
        p = self.path_of(volume_uuid)
        if self._on_mount:
            self._on_mount(machine_id, p)
        return p

    def unmount(self, machine_id: str) -> None:
        self.mounts.pop(machine_id, None)
        if self._on_unmount:
            self._on_unmount(machine_id)

    def mounted_path(self, machine_id: str) -> Path | None:
        vid = self.mounts.get(machine_id)
        return self.path_of(vid) if vid else None
