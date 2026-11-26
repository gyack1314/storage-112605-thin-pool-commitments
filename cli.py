"""命令行入口兼容名。"""

from scenario_runner import main, run, run_scenario

__all__ = ["main", "run", "run_scenario"]


if __name__ == "__main__":
    raise SystemExit(main())
