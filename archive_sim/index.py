"""服务侧索引（目录）：计划与"实际写到哪里"的确认结果，JSON 持久化。"""

from __future__ import annotations

import json
import os
from pathlib import Path


class Index:
    """索引只负责持久化；一切判定逻辑在 ArchiveService。

    结构：
      archives.<id>.state    SEALING -> COMPLETE -> PUBLISHED
      archives.<id>.plan     序号 -> {label, objects:[{name,sha256,size}]}   （计划）
      archives.<id>.volumes  序号 -> {volume_uuid, label, manifest_hash,
                                      confirmed_tick, source}               （实际写到哪里）
      reservations.<rid>     恢复预约（读请求）
    """

    def __init__(self, path) -> None:
        self.path = Path(path)
        if self.path.exists():
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
        else:
            self.data = {"archives": {}, "reservations": {}}
            self.flush()

    def flush(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
