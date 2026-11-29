"""不变量测试：发布闸门、介质校对、同名空卷、冲突检测、预约语义。"""

import tempfile
import unittest
from pathlib import Path

from archive_sim import ArchiveService, Clock, Library, Rejected, WriterMachine
from archive_sim.common import content_hash
from archive_sim.media import MANIFEST_FILE, read_json

OBJECTS = [
    {"name": f"obj-{i}", "data": f"payload-{i}\n".encode() * i}
    for i in range(1, 6)
]


class Harness:
    """搭好 服务+卷库+写机，并建好档案 A 的两卷计划。"""

    def __init__(self, test: unittest.TestCase):
        self.tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self.tmp.cleanup)
        self.clock = Clock()
        self.svc = ArchiveService(Path(self.tmp.name) / "svc", self.clock)
        self.lib = Library(Path(self.tmp.name) / "lib", self.clock)
        self.lib.set_mount_listener(self.svc.on_volume_mounted)
        self.lib.set_unmount_listener(self.svc.on_volume_unmounted)
        self.plan = self.svc.create_plan("A", OBJECTS, capacity=3)

    def write(self, uuid: str, label: str, machine: str, seq: int,
              archive: str = "A", deliver: bool = True) -> dict:
        """格式化空卷 → 挂载 → 写入并封盘 → 弹出 → （可选）投递报告。"""
        self.lib.format_blank(label, "op", volume_uuid=uuid)
        self.lib.mount(uuid, machine)
        report = WriterMachine(machine, self.lib, self.clock).write_volume(
            archive, seq, self.plan[seq]["objects"]
        )
        self.lib.unmount(machine)
        if deliver:
            self.svc.receive_write_report(report)
        return report


class TestPublishGate(unittest.TestCase):
    def test_publish_blocked_until_all_seqs_confirmed(self):
        h = Harness(self)
        h.write("V2", "A-0002", "W1", seq=2)  # 只确认序号 2
        with self.assertRaises(Rejected):
            h.svc.publish("A")
        h.write("V1", "A-0001", "W1", seq=1)
        h.svc.publish("A")  # 全部确认后放行
        self.assertEqual(h.svc.archive("A")["state"], "PUBLISHED")

    def test_report_objects_must_match_planned_seq(self):
        h = Harness(self)
        report2 = h.write("V2", "A-0002", "W1", seq=2, deliver=False)
        # 写机把序号 2 的内容报成序号 1 → 与计划不符，拒绝
        with self.assertRaises(Rejected):
            h.svc.receive_write_report(dict(report2, seq=1))

    def test_one_volume_cannot_confirm_two_seqs(self):
        h = Harness(self)
        h.write("V1", "A-0001", "W1", seq=1)  # V1 已确认给序号 1
        report2 = h.write("V2", "A-0002", "W1", seq=2, deliver=False)
        # 同一盘卷 V1 又想登记序号 2 → 拒绝（内容对得上也不行）
        with self.assertRaises(Rejected):
            h.svc.receive_write_report(dict(report2, volume_uuid="V1"))


class TestMediaReconcile(unittest.TestCase):
    def test_lost_report_reconciled_from_media_manifest(self):
        h = Harness(self)
        h.write("V1", "A-0001", "W1", seq=1, deliver=False)  # 报告丢失
        h.write("V2", "A-0002", "W1", seq=2)
        with self.assertRaises(Rejected):
            h.svc.publish("A")
        # 原卷重新挂载 → 以卷内清单补登
        h.lib.mount("V1", "W1")
        rec = h.svc.archive("A")["volumes"]["1"]
        self.assertEqual(rec["volume_uuid"], "V1")
        self.assertEqual(rec["source"], "media-reconcile")
        manifest = read_json(h.lib.path_of("V1") / MANIFEST_FILE)
        self.assertEqual(rec["manifest_hash"], content_hash(manifest))
        h.svc.publish("A")  # 此刻起可对外宣称完整

    def test_empty_same_label_volume_is_not_picked_up(self):
        h = Harness(self)
        h.write("V1", "A-0001", "W1", seq=1, deliver=False)  # 报告丢失
        # 另一台写机上的同名空卷
        h.lib.format_blank("A-0001", "admin@W2", volume_uuid="V3")
        outcome = h.lib.mount("V3", "W2") and h.svc.mounted["W2"]
        self.assertFalse(outcome["verified"])
        self.assertNotIn("1", h.svc.archive("A")["volumes"])  # 序号 1 仍未确认
        with self.assertRaises(Rejected):
            h.svc.publish("A")

    def test_foreign_archive_volume_does_not_confirm_ours(self):
        h = Harness(self)
        h.write("V1", "A-0001", "W1", seq=1, deliver=False)
        h.svc.create_plan("B", OBJECTS[:2], capacity=3)
        # 档案 B 的卷，却贴着 A 的标签
        h.lib.format_blank("A-0001", "op", volume_uuid="V9")
        h.lib.mount("V9", "W2")
        WriterMachine("W2", h.lib, h.clock).write_volume("B", 1, h.plan[1]["objects"][:2])
        h.lib.unmount("W2")
        h.lib.mount("V9", "W2")  # 重新挂载（带清单）
        self.assertNotIn("1", h.svc.archive("A")["volumes"])  # A 的序号 1 不受影响
        self.assertEqual(h.svc.archive("B")["volumes"]["1"]["volume_uuid"], "V9")

    def test_conflicting_volume_for_same_seq_not_overwritten(self):
        h = Harness(self)
        h.write("V1", "A-0001", "W1", seq=1)  # 序号 1 已确认给 V1
        # 另一盘卷也声称自己是序号 1（重写出的副本）
        h.lib.format_blank("A-0001", "op", volume_uuid="V8")
        h.lib.mount("V8", "W2")
        WriterMachine("W2", h.lib, h.clock).write_volume("A", 1, h.plan[1]["objects"])
        h.lib.unmount("W2")
        outcome = h.lib.mount("V8", "W2") and h.svc.mounted["W2"]
        self.assertFalse(outcome["verified"])  # 冲突 → 不采信
        self.assertEqual(h.svc.archive("A")["volumes"]["1"]["volume_uuid"], "V1")  # 原记录不动


class TestRestoreReservation(unittest.TestCase):
    def _scenario(self, restore_before_swap: bool) -> Harness:
        """主场景：报告丢失 + 同名空卷 + 恢复请求，两种到达顺序。"""
        h = Harness(self)
        h.write("V1", "A-0001", "W1", seq=1, deliver=False)  # 报告丢失
        h.write("V2", "A-0002", "W1", seq=2)
        h.lib.format_blank("A-0001", "admin@W2", volume_uuid="V3")
        if restore_before_swap:
            rid = h.svc.request_restore("A")
            h.lib.mount("V3", "W2")
        else:
            h.lib.mount("V3", "W2")
            rid = h.svc.request_restore("A")
        res = h.svc.reservation(rid)
        self.assertEqual(res["state"], "PENDING")
        self.assertEqual(res["fetched"], {})  # 同名空卷不产出任何读取
        # 找回原卷 → 介质校对补登 → 预约推进
        h.lib.unmount("W2")
        h.lib.mount("V1", "W2")
        h.lib.mount("V2", "W1")
        res = h.svc.reservation(rid)
        self.assertEqual(res["state"], "FULFILLED")
        self.assertEqual(len(res["fetched"]), 5)
        self.assertTrue(all(s["volume_uuid"] != "V3" for s in res["fetched"].values()))
        h.svc.publish("A")
        return h

    def test_restore_arrives_before_swap(self):
        self._scenario(restore_before_swap=True)

    def test_restore_arrives_after_swap(self):
        self._scenario(restore_before_swap=False)

    def test_reservation_waits_for_remount(self):
        h = Harness(self)
        h.write("V1", "A-0001", "W1", seq=1)
        h.write("V2", "A-0002", "W1", seq=2)
        rid = h.svc.request_restore("A", object_names=["obj-1", "obj-4"])
        self.assertEqual(h.svc.reservation(rid)["state"], "PENDING")  # 介质不在线
        h.lib.mount("V1", "W1")
        res = h.svc.reservation(rid)
        self.assertEqual(res["state"], "PENDING")  # 只来了序号 1
        self.assertEqual(sorted(res["fetched"]), ["obj-1"])
        h.lib.mount("V2", "W2")
        self.assertEqual(h.svc.reservation(rid)["state"], "FULFILLED")

    def test_read_back_bytes_match_originals(self):
        h = Harness(self)
        h.write("V1", "A-0001", "W1", seq=1)
        h.write("V2", "A-0002", "W1", seq=2)
        rid = h.svc.request_restore("A")
        h.lib.mount("V1", "W1")
        h.lib.mount("V2", "W2")
        restore_dir = Path(h.svc.state_dir) / "restores" / rid
        for o in OBJECTS:
            self.assertEqual((restore_dir / o["name"]).read_bytes(), o["data"])


class TestInputSafety(unittest.TestCase):
    def test_unsafe_object_names_rejected(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        svc = ArchiveService(Path(tmp.name) / "svc", Clock())
        with self.assertRaises(Rejected):
            svc.create_plan("A", [{"name": "../escape", "data": b"x"}], capacity=3)


if __name__ == "__main__":
    unittest.main()
