"""JSONL replay 入口兼容名。"""

from scenario_runner import ReplayEngine, main, run, run_scenario

__all__ = ["ReplayEngine", "main", "run", "run_scenario"]


if __name__ == "__main__":
    raise SystemExit(main())
