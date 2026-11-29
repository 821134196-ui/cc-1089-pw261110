"""写机：在挂载的卷上写对象、封盘（写清单）、弹出，并生成写盘报告。

报告是否送达服务由调用方决定 —— 演示里正是靠"不送达"来模拟报告丢失。
"""

from __future__ import annotations

from .common import Clock, content_hash, sha256_bytes
from .media import MANIFEST_FILE, OBJECTS_DIR, VOLUME_FILE, read_json, write_json


class WriterMachine:
    def __init__(self, machine_id: str, library, clock: Clock) -> None:
        self.machine_id = machine_id
        self.library = library
        self.clock = clock

    def write_volume(self, archive_id: str, seq: int, objects: list[dict]) -> dict:
        """在当前挂载的卷上写入对象并封盘。返回写盘报告。"""
        mount_path = self.library.mounted_path(self.machine_id)
        if mount_path is None:
            raise RuntimeError(f"{self.machine_id} 未挂载任何卷")
        header = read_json(mount_path / VOLUME_FILE)
        objs = []
        for o in objects:
            data = o["data"]
            (mount_path / OBJECTS_DIR / o["name"]).write_bytes(data)
            objs.append({"name": o["name"], "sha256": sha256_bytes(data), "size": len(data)})
        manifest = {
            "format": 1,
            "archive_id": archive_id,
            "seq": seq,
            "volume_uuid": header["volume_uuid"],
            "label": header["label"],
            "writer_id": self.machine_id,
            "sealed_tick": self.clock.next(),
            "objects": objs,
        }
        # 封盘：清单落盘（原子写 + fsync），介质从此自述"我实际装了什么"
        write_json(mount_path / MANIFEST_FILE, manifest)
        return {
            "archive_id": archive_id,
            "seq": seq,
            "volume_uuid": header["volume_uuid"],
            "label": header["label"],
            "writer_id": self.machine_id,
            "manifest_hash": content_hash(manifest),
            "objects": objs,
        }
