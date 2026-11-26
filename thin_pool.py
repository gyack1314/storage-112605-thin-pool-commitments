"""下划线命名兼容入口；既可导入，也可直接运行场景。"""

from thinpool import *  # noqa: F401,F403
from thinpool import ThinPool

__all__ = [name for name in globals() if not name.startswith("_")]


if __name__ == "__main__":
    from scenario_runner import main

    raise SystemExit(main())
