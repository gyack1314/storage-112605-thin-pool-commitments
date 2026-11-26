"""通用入口：无参数运行合成负载，带参数时等价于 scenario_runner。"""

from scenario_runner import main

if __name__ == "__main__":
    raise SystemExit(main())
