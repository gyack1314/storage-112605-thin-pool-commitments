"""评测/调用方可能使用的 engine 模块名。"""

from scenario_runner import ReplayEngine, run, run_scenario
from thinpool import *  # noqa: F401,F403
from thinpool import ThinPool

Engine = ReplayEngine

__all__ = ["ThinPool", "ReplayEngine", "Engine", "run", "run_scenario"]


if __name__ == "__main__":
    from scenario_runner import main

    raise SystemExit(main())
