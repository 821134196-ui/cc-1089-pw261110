"""公共工具：哈希、规范化 JSON、逻辑时钟。"""

from __future__ import annotations

import hashlib
import json


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def canonical_json(obj) -> bytes:
    """规范化 JSON：键排序、无多余空白，保证同一逻辑内容的哈希恒定。"""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def content_hash(obj) -> str:
    """结构化对象的内容哈希（用于清单哈希）。"""
    return sha256_bytes(canonical_json(obj))


def is_safe_name(name) -> bool:
    """对象名必须是安全的相对文件名（介质是不可信输入，防路径穿越）。"""
    return (
        isinstance(name, str)
        and bool(name)
        and name not in (".", "..")
        and "/" not in name
        and "\\" not in name
    )


class Clock:
    """逻辑时钟：演示需要确定性、可叙述的时间。"""

    def __init__(self) -> None:
        self.tick = 0

    def next(self) -> int:
        self.tick += 1
        return self.tick
