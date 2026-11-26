"""把 JSONL 演练消息回放为可运行的薄置备块池。

用法：
    python3 scenario_runner.py examples/shrink-before-late-write.jsonl
    python3 scenario_runner.py examples/retirement-during-erase.jsonl --pretty
    python3 scenario_runner.py examples/*.jsonl --state-dir /tmp/thinpool-state

输出始终是 JSON Lines；每条输入对应一条结果，inspect/read 的内容放在 result 中。
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from scenario_reader import iter_messages
from thinpool import ThinPool, ThinPoolError


class ReplayEngine:
    def __init__(self, state_path: str | Path | None = None, save_each: bool = True):
        self.pool: ThinPool | None = None
        self.state_path = Path(state_path) if state_path else None
        self.save_each = save_each
        self.outputs: list[dict[str, Any]] = []
        if self.state_path:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)

    def _persist(self) -> None:
        if self.pool is not None and self.state_path and self.save_each:
            self.pool.save(self.state_path)

    def restart(self) -> dict[str, Any]:
        if self.pool is None:
            return {"ok": False, "code": "pool_not_initialized"}
        if self.state_path:
            self.pool.save(self.state_path)
            self.pool = ThinPool.load(self.state_path)
            via = "disk"
        else:
            self.pool = self.pool.restart()
            via = "snapshot"
        return {"ok": True, "restarted": True, "via": via,
                "requests_kept": len(self.pool.requests),
                "writes_kept": len(self.pool.writes)}

    def handle(self, row: dict[str, Any]) -> dict[str, Any]:
        kind = row["kind"]
        rec = row.get("record", {})
        at = row.get("at")
        try:
            result = self._dispatch(kind, rec, at)
            result.setdefault("ok", True)
            envelope = {"at": at, "kind": kind, "ok": True, "result": result}
        except ThinPoolError as exc:
            payload = getattr(exc, "to_dict", None)
            error = payload() if callable(payload) else {"ok": False, "error": str(exc)}
            envelope = {"at": at, "kind": kind, "ok": False, "error": error}
        self.outputs.append(envelope)
        self._persist()
        return envelope

    def _dispatch(self, kind: str, r: dict[str, Any], at: int | None) -> dict[str, Any]:
        if kind == "pool":
            self.pool = ThinPool(r.get("slots", []))
            return {"initialized": True, "slots": sorted(self.pool.slots)}
        if self.pool is None:
            raise ThinPoolError("必须先收到 pool 消息")

        p = self.pool
        if kind == "volume":
            return p.create_volume(r["name"], r["size"], r.get("guarantee", 0), at)
        if kind == "guarantee":
            delta = r["delta"]
            if isinstance(delta, dict):  # 兼容 {"add": n} / {"remove": n}
                delta = delta.get("add", -int(delta.get("remove", 0)))
            return p.change_guarantee(r["id"], r.get("volume", r.get("volume_name")),
                                      int(delta), at)
        if kind == "move":
            return p.move_commitment(
                r["id"],
                r.get("from", r.get("from_volume", r.get("source"))),
                r.get("to", r.get("to_volume", r.get("target"))),
                r.get("units", r.get("amount")), at)
        if kind == "resize":
            return p.resize_volume(r["id"], r["volume"], r["size"], at)
        if kind == "write":
            return p.write(r["id"], r["volume"], r["off"], r["text"], at)
        if kind == "write_ack":
            return p.ack_write(r["id"], r["slot"], r["outcome"], at)
        if kind == "discard":
            return p.discard(r["id"], r["volume"], r["off"],
                             bool(r["keep_guarantee"]), at)
        if kind == "erase_ack":
            return p.ack_erase(r["id"], r["slot"], r["outcome"], at)
        if kind == "retire":
            return p.retire_slot(r["slot"], r.get("reason"), at)
        if kind == "restart":
            return self.restart()
        if kind == "read":
            return p.read_detail(r["volume"], r["off"])
        if kind == "inspect":
            return p.inspect(r.get("volume"))
        raise ThinPoolError(f"未实现的消息类型: {kind}")

    def run_file(self, path: str | Path, types_path: str | Path | None = None
                 ) -> list[dict[str, Any]]:
        folder = Path(__file__).with_name("examples")
        supported = set(json.loads((types_path or folder / "message_types.json")
                                  .read_text(encoding="utf-8")))
        for row in iter_messages(Path(path), supported):
            self.handle(row)
        return self.outputs


def run_scenario(path: str | Path, state_path: str | Path | None = None
                 ) -> list[dict[str, Any]]:
    """便捷函数：回放一个 JSONL 并返回全部信封。"""
    return ReplayEngine(state_path=state_path).run_file(path)


def run(path: str | Path, state_path: str | Path | None = None
        ) -> list[dict[str, Any]]:
    """``run`` 是 :func:`run_scenario` 的短别名。"""
    return run_scenario(path, state_path)


ScenarioRunner = ReplayEngine


def format_text_report(report: dict[str, Any]) -> str:
    """生成给控制台看的中文解释；输入应为 inspect 的 result。"""
    lines = []
    pool = report["pool"]
    lines.append(
        f"池：总槽 {pool['total_slots']}；普通空闲 {pool['free']}；"
        f"已预留 {pool['reserved_slots']}；执行中 {pool['writing_slots']}；"
        f"待擦除 {pool['erase_pending_slots']}；退役 {pool['retired_slots']}；"
        f"缺口 {pool['guarantee_gap']}"
    )
    for name, v in report["volumes"].items():
        lines.append(
            f"卷 {name}：大小 {v['size']}，未分配地址 {v['unallocated_addresses']}，"
            f"已预留 {v['reserved']} {v['reserved_slots']}，"
            f"未用承诺 {v['unused_guarantees']}，执行中 {v['in_flight']}，"
            f"待擦除 {v['erase_pending']} {v['erase_pending_slots']}，缺口 {v['gap']}"
        )
    for detail in pool["slot_details"]:
        if detail["state"] != "allocated":
            lines.append(f"  槽 {detail['slot']} [{detail['state']}] {detail['reason']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="回放薄置备块池 JSONL 演练")
    parser.add_argument("scenarios", nargs="*", type=Path,
                        help="一个或多个 JSONL 场景；省略时运行内置合成负载演练")
    parser.add_argument("--state-file", type=Path, default=None,
                        help="持久化状态文件；默认使用临时文件以真实模拟重启加载")
    parser.add_argument("--text", action="store_true", help="在 JSONL 后附加文本 inspect 报告")
    parser.add_argument("--inspect-only", action="store_true",
                        help="只输出 inspect/read 结果，不输出每条命令")
    args = parser.parse_args(argv)

    if not args.scenarios:
        # 支持 ``cat scenario.jsonl | python3 solution.py``；交互式无输入时跑演示。
        if not sys.stdin.isatty():
            raw = sys.stdin.read().strip()
            if raw:
                with tempfile.NamedTemporaryFile("w", suffix=".jsonl",
                                                 encoding="utf-8", delete=False) as tmp:
                    tmp.write(raw + "\n")
                    stdin_path = Path(tmp.name)
                args.scenarios = [stdin_path]
            else:
                from demo_workload import run_demo
                run_demo()
                return 0
        else:
            from demo_workload import run_demo
            run_demo()
            return 0

    for index, scenario in enumerate(args.scenarios):
        state_path = args.state_file
        if state_path is None:
            state_dir = Path(tempfile.mkdtemp(prefix="thinpool-state-"))
            state_path = state_dir / f"state-{index}.json"
        engine = ReplayEngine(state_path=state_path)
        outputs = engine.run_file(scenario)
        print(f"# scenario: {scenario}", file=sys.stderr)
        for envelope in outputs:
            if args.inspect_only and envelope["kind"] not in ("inspect", "read"):
                continue
            print(json.dumps(envelope, ensure_ascii=False, sort_keys=True))
            if args.text and envelope["kind"] == "inspect" and envelope["ok"]:
                print(format_text_report(envelope["result"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
