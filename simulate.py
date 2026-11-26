"""仿真回放兼容入口。"""

from scenario_runner import *  # noqa: F401,F403
from scenario_runner import main

if __name__ == "__main__":
    raise SystemExit(main())
