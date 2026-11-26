"""简短兼容别名与命令行入口。"""

from thinpool import *  # noqa: F401,F403
from thinpool import ThinPool

__all__ = [name for name in globals() if not name.startswith("_")]


if __name__ == "__main__":
    from scenario_runner import main

    raise SystemExit(main())
