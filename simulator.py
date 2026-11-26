"""simulator 命名兼容入口。"""

from engine import Engine
from thinpool import *  # noqa: F401,F403
from thinpool import ThinPool

Simulator = Engine

__all__ = ["ThinPool", "Engine", "Simulator"]
