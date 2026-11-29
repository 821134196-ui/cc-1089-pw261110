#!/usr/bin/env python3
"""演示：一卷写完未报告 + 管理员换卷 + 恢复请求同时到达。

场景：
  档案 A 跨两卷。序号 1 写完但报告丢失；管理员以为没写成，在另一台写机上
  格式化了一盘同名空卷准备重写；恰此时恢复请求到达。
  系统只能靠"卷内实际清单"校对出序号 1 真正写到了哪里，
  并据此决定档案何时可以对外宣称完整 —— 同时绝不能读到那盘同名空卷。

运行：python3 demo.py
"""

import tempfile
from pathlib import Path

from archive_sim import (
    ArchiveService,
    Clock,
    Library,
    Rejected,
    WriterMachine,
    content_hash,
)
from archive_sim.media import MANIFEST_FILE, read_json


def main() -> None:
    clock = Clock()
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)

    svc = ArchiveService(root / "service", clock)
    lib = Library(root / "library", clock)
    lib.set_mount_listener(svc.on_volume_mounted)
    lib.set_unmount_listener(svc.on_volume_unmounted)
    w1 = WriterMachine("W1", lib, clock)

    printed = 0

    def drain() -> None:
        nonlocal printed
        for tick, msg in svc.events[printed:]:
            print(f"      服务 t{tick:02d} │ {msg}")
        printed = len(svc.events)

    def step(title: str) -> None:
        print(f"\n── 步骤 ─┬ {title}")

    print("=" * 76)
    print("离线归档演示：丢失的报告 · 同名空卷 · 并发恢复请求")
    print("=" * 76)

    objects = [
        {"name": f"obj-{i}", "data": f"档案A/对象{i}/内容\n".encode("utf-8") * (i + 1)}
        for i in range(1, 6)
    ]

    # ── 建档 ────────────────────────────────────────────────────────────
    plan = svc.create_plan("A", objects, capacity=3)
    print("\n建档 A：5 个对象，每卷容量 3 → 序号 1 = [obj-1..3]，序号 2 = [obj-4, obj-5]")
    drain()

    # ── 序号 1：写完，封盘，弹出 —— 但报告丢失 ──────────────────────────
    lib.format_blank("A-0001", created_by="operator", volume_uuid="V1")
    lib.mount("V1", "W1")
    drain()  # 服务看到空卷挂载（用于写入）
    w1.write_volume("A", 1, plan[1]["objects"])  # 报告生成，但下面不投递 → 丢失
    lib.unmount("W1")
    print("\nW1 把序号 1 写入卷 V1（标签 A-0001），封盘后弹出上架")
    print("⚠ 写盘报告在网络中丢失 —— 服务对序号 1 仍一无所知（索引里它仍待确认）")
    drain()

    # ── 序号 2：写完，报告到达 ──────────────────────────────────────────
    lib.format_blank("A-0002", created_by="operator", volume_uuid="V2")
    lib.mount("V2", "W1")
    report2 = w1.write_volume("A", 2, plan[2]["objects"])
    lib.unmount("W1")
    svc.receive_write_report(report2)
    print("\nW1 把序号 2 写入卷 V2（标签 A-0002），报告送达")
    drain()

    # ── 发布闸门：序号 1 未确认，拒绝发布 ───────────────────────────────
    step("档案员请求发布 A")
    try:
        svc.publish("A")
    except Rejected as e:
        print(f"      → 发布闸门生效：{e}")
    drain()

    # ── 同一时刻：管理员换卷 + 恢复请求到达 ─────────────────────────────
    step("同一时刻：管理员换卷 ＋ 恢复请求到达")
    lib.format_blank("A-0001", created_by="admin@W2", volume_uuid="V3")
    lib.mount("V3", "W2")  # 另一台写机上的同名空卷
    print("      管理员未见序号 1 的报告，以为没写成，")
    print("      在另一台写机 W2 上格式化同名空卷 V3（标签也是 A-0001）准备重写")
    drain()
    rid = svc.request_restore("A")
    print(f"      恢复请求同时到达 → 生成预约 {rid}（需要序号 1、2 的介质，可预约重新挂载）")
    drain()

    # ── 管理员找回原卷 V1：以卷内实际清单补登，预约随之推进 ─────────────
    step("管理员在架上找回原卷 V1（其实当初写成功了），换下 V3，挂载 V1")
    lib.unmount("W2")
    lib.mount("V1", "W2")
    drain()
    v1_manifest = read_json(lib.path_of("V1") / MANIFEST_FILE)
    rec1 = svc.archive("A")["volumes"]["1"]
    print("      校对证据（索引 ⇄ 介质各自记录'实际写到哪里'）：")
    print(f"        卷内清单：archive={v1_manifest['archive_id']} "
          f"seq={v1_manifest['seq']} uuid={v1_manifest['volume_uuid']} "
          f"objects={len(v1_manifest['objects'])}")
    print(f"        索引补登：uuid={rec1['volume_uuid']} 来源={rec1['source']} "
          f"清单哈希一致={content_hash(v1_manifest) == rec1['manifest_hash']}")

    # ── 现在可以对外宣称完整 ────────────────────────────────────────────
    step("全部序号确认完毕，发布 A")
    svc.publish("A")
    drain()

    # ── 预约还缺序号 2：操作员按请求挂载 V2 ─────────────────────────────
    step("操作员按预约的重新挂载请求，挂上序号 2 的卷 V2")
    lib.mount("V2", "W1")
    drain()

    # ── 尾声：同名空卷再次出现，依然捡不起来 ────────────────────────────
    step("那盘同名空卷 V3 又被挂上来 —— 依然不被理睬")
    lib.unmount("W2")
    lib.mount("V3", "W2")
    drain()

    # ── 终态核对 ────────────────────────────────────────────────────────
    print("\n" + "=" * 76)
    print("终态核对")
    print("=" * 76)
    arch = svc.archive("A")
    print(f"档案 A 状态: {arch['state']}")
    print("索引记录的'实际写到哪里'（与卷内清单逐一核对）：")
    for seq_s, rec in sorted(arch["volumes"].items(), key=lambda kv: int(kv[0])):
        print(f"  序号 {seq_s} → 卷 {rec['volume_uuid']}（标签 {rec['label']}，"
              f"来源 {rec['source']}，确认于 t{rec['confirmed_tick']}）")
        media_manifest = read_json(lib.path_of(rec["volume_uuid"]) / MANIFEST_FILE)
        match = content_hash(media_manifest) == rec["manifest_hash"]
        print(f"         卷内清单哈希与索引一致: {match}")
    res = svc.reservation(rid)
    print(f"预约 {rid} 状态: {res['state']}，取回 {len(res['fetched'])} 个对象：")
    for name, src in sorted(res["fetched"].items()):
        print(f"  {name} ← 卷 {src['volume_uuid']} 序号 {src['seq']}（t{src['tick']}）")

    # 硬断言：演示即冒烟测试
    assert arch["state"] == "PUBLISHED"
    assert arch["volumes"]["1"]["volume_uuid"] == "V1"
    assert arch["volumes"]["1"]["source"] == "media-reconcile"
    assert arch["volumes"]["2"]["volume_uuid"] == "V2"
    assert res["state"] == "FULFILLED" and len(res["fetched"]) == 5
    assert all(src["volume_uuid"] != "V3" for src in res["fetched"].values())
    print("\n✔ 断言全部通过：完整性的依据是卷内实际清单，同名空卷从未被采信。")


if __name__ == "__main__":
    main()
