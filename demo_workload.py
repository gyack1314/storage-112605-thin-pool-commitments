"""本地合成块设备上的可运行反复扩缩/写入/承诺转移/回收演练。

直接运行：
    python3 demo_workload.py

脚本会把薄池状态落到临时 JSON 文件，并在一次“重启”后从磁盘重建对象；
重复/迟到回执继续按原请求 ID 幂等解释。
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Callable

from scenario_runner import format_text_report
from thinpool import OperationRejected, SyntheticBlockDevice, ThinPool


def run_demo(log: Callable[[str], None] = print) -> dict:
    with tempfile.TemporaryDirectory(prefix="thinpool-demo-") as directory:
        state_path = Path(directory) / "thinpool-state.json"
        device = SyntheticBlockDevice([101, 102, 103, 104, 105, 106])
        pool = ThinPool(slots=[101, 102, 103, 104, 105, 106], device=device)

        def save() -> None:
            pool.save(state_path)

        def restart() -> ThinPool:
            save()
            return ThinPool.load(state_path)

        def try_op(description: str, fn: Callable[[], object]) -> object | None:
            try:
                result = fn()
                log(f"✓ {description}: {result}")
                return result
            except OperationRejected as exc:
                log(f"✓ 预期拒绝：{description} -> [{exc.code}] {exc}")
                return None

        log("== 创建卷与保底承诺 ==")
        log(pool.create_volume("image-line", 6, guarantee=2))
        log(pool.create_volume("best-effort", 3, guarantee=1))
        save()

        log("\n== 反复首写、覆盖写和读取 ==")
        for i in range(3):
            wid = f"img-w{i}"
            result = pool.write(wid, "image-line", i, f"镜像块-{i}")
            log(f"提交 {wid}: {result}")
            if i == 1:
                pool.ack_write(wid, result["slot"], "unknown")
                save()
                pool = restart()
                log("已从磁盘重启；重复 unknown 回执不改变状态")
                pool.ack_write(wid, result["slot"], "unknown")
                pool.ack_write(wid, result["slot"], "stored")
            else:
                pool.ack_write(wid, result["slot"], "stored")
            assert pool.read("image-line", i) == f"镜像块-{i}"

            patch = pool.write(f"{wid}-patch", "image-line", i, f"补丁-{i}")
            assert patch["slot"] == result["slot"]  # 覆盖写复用原物理容量
            pool.ack_write(f"{wid}-patch", patch["slot"], "stored")
            assert pool.read("image-line", i) == f"补丁-{i}"
            log(f"偏移 {i} 覆盖写后读取: {pool.read('image-line', i)!r}")

        log("\n== 增加、移交、撤销承诺，并提交尽力而为写 ==")
        try_op("给 image-line 增加 1 个承诺",
               lambda: pool.change_guarantee("g-add", "image-line", 1))
        try_op("把 1 个未用承诺移交给 best-effort",
               lambda: pool.move_commitment("m-commit", "image-line", "best-effort", 1))
        try_op("撤销 best-effort 的 1 个未用承诺",
               lambda: pool.change_guarantee("g-revoke", "best-effort", -1))
        bw = pool.write("be-0", "best-effort", 0, "scratch-data")
        pool.ack_write("be-0", bw["slot"], "stored")
        log(f"有剩余承诺时，首写自动按保护路径兑现: {bw}")
        be = pool.write("be-1", "best-effort", 1, "best-effort-data")
        pool.ack_write("be-1", be["slot"], "stored")
        log(f"承诺用完后，撤销承诺释放出的槽可承接尽力而为覆盖外的新首写: {be}")

        log("\n== 缩盘、重启、迟到 stored 回执不得复活越界数据 ==")
        late = pool.write("late-write", "image-line", 5, "late-obsolete")
        pool.ack_write("late-write", late["slot"], "unknown")
        pool.resize_volume("shrink-demo", "image-line", 3)
        pool.resize_volume("reextend-demo", "image-line", 6)
        pool = restart()
        ack = pool.ack_write("late-write", late["slot"], "stored")
        log(f"重启后处理迟到回执: {ack}")
        assert ack["visible"] is False
        assert pool.read("image-line", 5) is None
        pool.ack_erase("shrink-demo", late["slot"], "done")

        log("\n== 删除/擦除/重建回收循环 ==")
        pool.discard("recycle-d", "image-line", 2, keep_guarantee=False)
        assert pool.slots[104]["state"] == "erase_pending"
        pool.ack_erase("recycle-d", 104, "done")
        rebuilt = pool.write("rebuild-w", "image-line", 2, "rebuilt")
        assert rebuilt["slot"] == 104
        pool.ack_write("rebuild-w", 104, "stored")
        assert pool.read("image-line", 2) == "rebuilt"
        log("偏移 2 已完成 删除→待擦除→done→复用→重写")

        log("\n== 永久退役造成缺口，未保护首写先停 ==")
        pool.change_guarantee("g-gap", "image-line", 1)  # 使用刚归还的 106
        pool.retire_slot(106, "合成设备通报坏块永久退役")
        try_op("退役导致承诺缺口后，普通首写必须停止",
               lambda: pool.write("blocked", "best-effort", 2, "no"))

        report = pool.inspect()
        log("\n" + format_text_report(report))
        save()
        log(f"\n持久化状态保留在临时目录: {state_path}")
        return report


def main() -> int:
    run_demo()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
