"""归档服务：计划、写盘确认、发布闸门、恢复预约与挂载校验。

核心不变量：
1. 索引与介质各自记录"实际写到哪里"：
   - 索引：确认后记录 序号 -> {卷 uuid, 清单哈希, 来源}
   - 介质：封盘清单记录 {本卷 uuid, 档案, 序号, 对象清单}
2. 发布闸门：每个序号都必须有已确认卷。确认只有两个来源 ——
   a) 写机报告与计划逐对象比对通过（source=report）
   b) 挂载时卷内实际清单与计划比对通过（source=media-reconcile，用于补登丢失的报告）
3. 读请求只产生"预约"：预约驱动重新挂载；只有挂载介质通过身份校验后才从其上读取。
4. 标签只是给操作员看的提示；身份 = 卷 uuid + 卷内清单。
   同名空卷（无清单 / uuid 不符）永远满足不了任何确认或预约。
"""

from __future__ import annotations

import threading
from pathlib import Path

from .common import Clock, content_hash, is_safe_name, sha256_bytes
from .index import Index
from .media import OBJECTS_DIR, inspect_media


class Rejected(Exception):
    """服务拒绝某项操作（校验不通过）。"""


def _obj_map(objects) -> dict:
    return {o["name"]: (o["sha256"], o["size"]) for o in objects}


class ArchiveService:
    def __init__(self, state_dir, clock: Clock | None = None) -> None:
        self.state_dir = Path(state_dir)
        (self.state_dir / "restores").mkdir(parents=True, exist_ok=True)
        self.index = Index(self.state_dir / "index.json")
        self.clock = clock or Clock()
        self.lock = threading.RLock()
        self.events: list[tuple[int, str]] = []  # (tick, 消息)，演示用事件流
        self.mounted: dict[str, dict] = {}  # machine_id -> 当前挂载（含校验结论）

    # ------------------------------------------------------------------ 基础

    def log(self, msg: str) -> None:
        self.events.append((self.clock.tick, msg))

    def _archive(self, archive_id: str) -> dict:
        arch = self.index.data["archives"].get(archive_id)
        if arch is None:
            raise Rejected(f"未知档案: {archive_id}")
        return arch

    def _check_uuid_free(self, volume_uuid: str, archive_id: str, seq: str) -> None:
        """一盘物理卷只能占一个位置：不能给别的档案/别的序号用。"""
        for aid, arch in self.index.data["archives"].items():
            for s, rec in arch["volumes"].items():
                if rec["volume_uuid"] == volume_uuid and (aid, s) != (archive_id, seq):
                    raise Rejected(f"卷 {volume_uuid} 已确认给 {aid} 序号 {s}，不能复用")

    # -------------------------------------------------------------- 写路径

    def create_plan(self, archive_id: str, objects: list[dict], capacity: int) -> dict:
        """把对象切成有序分卷计划。返回带数据的分卷（供派发给写机），索引里只存哈希。"""
        with self.lock:
            if archive_id in self.index.data["archives"]:
                raise Rejected(f"档案已存在: {archive_id}")
            for o in objects:
                if not is_safe_name(o["name"]):
                    raise Rejected(f"非法对象名: {o['name']!r}")
            self.clock.next()
            plan, dispatch = {}, {}
            for i in range(0, len(objects), capacity):
                seq = i // capacity + 1
                chunk = objects[i : i + capacity]
                plan[str(seq)] = {
                    "seq": seq,
                    "label": f"{archive_id}-{seq:04d}",
                    "objects": [
                        {"name": o["name"], "sha256": sha256_bytes(o["data"]), "size": len(o["data"])}
                        for o in chunk
                    ],
                }
                dispatch[seq] = {"label": plan[str(seq)]["label"], "objects": chunk}
            self.index.data["archives"][archive_id] = {
                "state": "SEALING",
                "plan": plan,
                "volumes": {},
                "created_tick": self.clock.tick,
            }
            self.index.flush()
            self.log(f"建档 {archive_id}: {len(objects)} 个对象 → {len(plan)} 卷")
            return dispatch

    def receive_write_report(self, report: dict) -> None:
        """写机报告：与计划逐对象对上，才把卷登记到对应序号。"""
        with self.lock:
            self.clock.next()
            arch = self._archive(report["archive_id"])
            seq = str(report["seq"])
            if seq not in arch["plan"]:
                raise Rejected(f"报告中的序号不存在: {seq}")
            if _obj_map(arch["plan"][seq]["objects"]) != _obj_map(report["objects"]):
                raise Rejected(f"序号 {seq} 的报告内容与计划不符（写错卷？）")
            self._check_uuid_free(report["volume_uuid"], report["archive_id"], seq)
            existing = arch["volumes"].get(seq)
            if existing:
                if (
                    existing["volume_uuid"] == report["volume_uuid"]
                    and existing["manifest_hash"] == report["manifest_hash"]
                ):
                    self.log(f"序号 {seq} 重复报告，与已登记一致，幂等接受")
                    return
                raise Rejected(
                    f"序号 {seq} 已确认卷 {existing['volume_uuid']}，"
                    f"报告卷 {report['volume_uuid']} 冲突"
                )
            arch["volumes"][seq] = {
                "volume_uuid": report["volume_uuid"],
                "label": report["label"],
                "manifest_hash": report["manifest_hash"],
                "confirmed_tick": self.clock.tick,
                "source": "report",
            }
            self.index.flush()
            self.log(f"序号 {seq} 确认: 卷 {report['volume_uuid']}（来源=写机报告）")
            self._maybe_complete(report["archive_id"])

    def _maybe_complete(self, archive_id: str) -> None:
        arch = self.index.data["archives"][archive_id]
        if arch["state"] == "SEALING" and set(arch["plan"]) <= set(arch["volumes"]):
            arch["state"] = "COMPLETE"
            self.index.flush()
            self.log(f"档案 {archive_id} 全部序号均已确认 → COMPLETE，此刻起可对外宣称完整")

    def publish(self, archive_id: str) -> None:
        """发布闸门：任何序号未确认到具体卷，一律拒绝。"""
        with self.lock:
            self.clock.next()
            arch = self._archive(archive_id)
            missing = sorted(set(arch["plan"]) - set(arch["volumes"]), key=int)
            if missing:
                self.log(f"发布被拒: 序号 {missing} 未确认")
                raise Rejected(f"发布失败: 序号 {missing} 尚未确认到具体卷")
            if arch["state"] != "PUBLISHED":
                arch["state"] = "PUBLISHED"
                self.index.flush()
            self.log(f"档案 {archive_id} 已发布")

    # ---------------------------------------------------------- 挂载事件

    def _unconfirmed_labels(self) -> dict:
        """待确认序号的标签 -> (档案, 序号)。用于识别'同名空卷'。"""
        out = {}
        for aid, arch in self.index.data["archives"].items():
            for seq_s, p in arch["plan"].items():
                if seq_s not in arch["volumes"]:
                    out[p["label"]] = (aid, seq_s)
        return out

    def on_volume_mounted(self, machine_id: str, mount_path) -> dict:
        """挂载事件：以卷内实际清单判定身份，绝不只看标签。"""
        with self.lock:
            self.clock.next()
            check = inspect_media(mount_path)
            header, manifest = check.header, check.manifest
            uuid = header["volume_uuid"] if header else "<未知>"
            label = header["label"] if header else "<不可读>"

            if manifest is None:
                # 空卷/未封盘：若与某个待确认序号同名，必须明确拒绝"捡到"
                hit = self._unconfirmed_labels().get(label)
                if hit:
                    self.log(
                        f"空卷不作为确认依据: 标签 '{label}' 与档案 {hit[0]} 序号 {hit[1]} 同名，"
                        f"但卷 {uuid}（挂在 {machine_id}）无封盘清单 → 序号 {hit[1]} 仍未确认"
                    )
                else:
                    self.log(f"空卷 {uuid}（标签 '{label}'，挂在 {machine_id}），无匹配需求")
                self.mounted[machine_id] = {
                    "volume_uuid": uuid, "path": str(mount_path), "verified": False,
                }
                return {"accepted": False, "reason": "no-manifest", "volume_uuid": uuid}

            if not check.ok:
                self.log(f"挂载被拒: 卷 {uuid} 介质自校验失败: {check.problems}")
                self.mounted[machine_id] = {
                    "volume_uuid": uuid, "path": str(mount_path), "verified": False,
                }
                return {"accepted": False, "reason": "media-corrupt", "problems": check.problems}

            archive_id, seq = manifest["archive_id"], str(manifest["seq"])
            arch = self.index.data["archives"].get(archive_id)
            if arch is None or seq not in arch["plan"]:
                self.log(f"挂载被拒: 卷 {uuid} 清单指向未知位置 {archive_id} 序号 {seq}")
                self.mounted[machine_id] = {
                    "volume_uuid": uuid, "path": str(mount_path), "verified": False,
                }
                return {"accepted": False, "reason": "unknown-archive"}

            if _obj_map(arch["plan"][seq]["objects"]) != _obj_map(manifest["objects"]):
                self.log(f"挂载被拒: 卷 {uuid} 的清单与计划序号 {seq} 的对象不符")
                self.mounted[machine_id] = {
                    "volume_uuid": uuid, "path": str(mount_path), "verified": False,
                }
                return {"accepted": False, "reason": "plan-mismatch"}

            mhash = content_hash(manifest)
            existing = arch["volumes"].get(seq)
            if existing:
                if existing["volume_uuid"] == uuid and existing["manifest_hash"] == mhash:
                    self.log(f"序号 {seq} 已确认卷 {uuid} 重新挂载，与索引记录一致")
                else:
                    self.log(
                        f"冲突告警: 序号 {seq} 已确认卷 {existing['volume_uuid']}，"
                        f"挂上的卷 {uuid} 也声称该序号 → 不覆盖，需人工介入"
                    )
                    self.mounted[machine_id] = {
                        "volume_uuid": uuid, "path": str(mount_path), "verified": False,
                    }
                    return {"accepted": False, "reason": "conflict", "volume_uuid": uuid}
            else:
                # 报告丢失的情形：以卷内实际清单补登确认
                self._check_uuid_free(uuid, archive_id, seq)
                arch["volumes"][seq] = {
                    "volume_uuid": uuid,
                    "label": manifest["label"],
                    "manifest_hash": mhash,
                    "confirmed_tick": self.clock.tick,
                    "source": "media-reconcile",
                }
                self.index.flush()
                self.log(f"序号 {seq} 依据卷内清单补登确认: 卷 {uuid}（来源=介质校对）")
                self._maybe_complete(archive_id)

            self.mounted[machine_id] = {
                "volume_uuid": uuid, "path": str(mount_path), "verified": True,
                "archive_id": archive_id, "seq": int(seq),
            }
            self._advance_reservations()
            return {
                "accepted": True, "archive_id": archive_id,
                "seq": int(seq), "volume_uuid": uuid,
            }

    def on_volume_unmounted(self, machine_id: str) -> None:
        with self.lock:
            self.mounted.pop(machine_id, None)

    def _mounted_volume(self, volume_uuid: str) -> dict | None:
        """当前挂载且校验通过的卷。"""
        for m in self.mounted.values():
            if m.get("verified") and m["volume_uuid"] == volume_uuid:
                return m
        return None

    # -------------------------------------------------------------- 读路径

    def request_restore(self, archive_id: str, object_names: list[str] | None = None) -> str:
        """读请求 = 生成恢复预约（可预约重新挂载）。不保证立刻有介质在线。"""
        with self.lock:
            self.clock.next()
            self._archive(archive_id)
            rid = f"R{len(self.index.data['reservations']) + 1:03d}"
            self.index.data["reservations"][rid] = {
                "archive_id": archive_id,
                "object_names": object_names,  # None = 全部
                "state": "PENDING",
                "created_tick": self.clock.tick,
                "fetched": {},  # name -> {volume_uuid, seq, tick}  实际从哪里读到的
            }
            self.index.flush()
            self.log(f"恢复预约 {rid}: 档案 {archive_id}")
            self._advance_reservations()
            return rid

    def _seq_of(self, arch: dict, name: str) -> str | None:
        for seq_s, p in arch["plan"].items():
            if any(o["name"] == name for o in p["objects"]):
                return seq_s
        return None

    def _advance_reservations(self) -> None:
        """挂载/新预约驱动：能从已验证介质读的就读，否则留下'请挂载'请求。"""
        for rid, res in self.index.data["reservations"].items():
            if res["state"] != "PENDING":
                continue
            arch = self.index.data["archives"][res["archive_id"]]
            want = {o["name"] for p in arch["plan"].values() for o in p["objects"]}
            if res["object_names"] is not None:
                want &= set(res["object_names"])
            remaining = sorted(want - set(res["fetched"]))
            for name in remaining:
                seq_s = self._seq_of(arch, name)
                vol = arch["volumes"].get(seq_s)
                if vol is None:
                    continue  # 该序号尚未确认到任何卷
                mount = self._mounted_volume(vol["volume_uuid"])
                if mount is None:
                    continue  # 卷未挂载，等操作员重新挂载
                planned = next(
                    o for o in arch["plan"][seq_s]["objects"] if o["name"] == name
                )
                data = (Path(mount["path"]) / OBJECTS_DIR / name).read_bytes()
                if sha256_bytes(data) != planned["sha256"]:
                    self.log(f"读取中止: {name} 读回哈希与计划不符")
                    continue
                dst = self.state_dir / "restores" / rid / name
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(data)
                res["fetched"][name] = {
                    "volume_uuid": vol["volume_uuid"],
                    "seq": int(seq_s),
                    "tick": self.clock.tick,
                }
                self.log(f"预约 {rid}: 从卷 {vol['volume_uuid']} 序号 {seq_s} 读出 {name}")
            if want <= set(res["fetched"]):
                res["state"] = "FULFILLED"
                self.index.flush()
                self.log(f"预约 {rid} 已完成")
                continue
            # 还差介质：向操作员发出重新挂载请求
            missing = []
            for name in sorted(want - set(res["fetched"])):
                seq_s = self._seq_of(arch, name)
                vol = arch["volumes"].get(seq_s)
                if vol is None:
                    missing.append(f"序号{seq_s}(标签 {arch['plan'][seq_s]['label']}, 卷未确认)")
                elif not self._mounted_volume(vol["volume_uuid"]):
                    missing.append(f"序号{seq_s}(卷 {vol['volume_uuid']})")
            self.index.flush()
            if missing:
                self.log(f"预约 {rid} 等待重新挂载: {', '.join(sorted(set(missing)))}")

    # -------------------------------------------------------------- 查询

    def reservation(self, rid: str) -> dict:
        return self.index.data["reservations"][rid]

    def archive(self, archive_id: str) -> dict:
        return self._archive(archive_id)
