# 薄置备卷池的承诺转换与物理回收

每个物理块用设备内整数槽号标识；卷内偏移独立计数。保底额度以未分配逻辑地址个数计。回执可在命令之后延迟到达。 模拟设备接受服务安排后回报被使用的具体槽号。

## 输入消息

每个 JSONL 文件是一段独立输入记录。每行包括整数秒点 at、消息名称 kind 与对象 record。at 代表中间件收到消息的时刻，同一秒内按行序提交。业务时间和对应回执引用写在 record 中。

- **pool**　槽号集合 slots，可以包含非连续槽号。
- **volume**　name、size 与初始未使用保底 guarantee。
- **move**　id 在 from/to 两卷间移动 units 个未用承诺。
- **guarantee**　id 对 volume 增减 delta 个未用承诺。
- **resize**　id 修改 volume 的 size。
- **write**　id 写 volume/off/text，首次写通过介质结算。
- **write_ack**　按 id 及 slot 返回 stored、unknown 或 absent。
- **discard**　id 删除 volume/off，包含 keep_guarantee（是否继续要求该地址计入保底）。
- **erase_ack**　id 对 slot 返回 done 或 failed；id 对应触发擦除的 discard 或 resize。
- **retire**　slot 被永久移出分配池。
- **restart**　服务进程重启。
- **read**　读取 volume/off。
- **inspect**　查看卷与池可分配量、承诺和阻碍。

## 示例

- shrink-before-late-write.jsonl
- retirement-during-erase.jsonl

## 读取演练资料

运行环境为 Python 3.11，只使用标准库。在根目录运行以下命令可核对文件格式及读取接口。

    python3 scenario_reader.py examples
    python3 -m unittest discover -v

资料读取器会按文件统计各类参与方消息的数量。演练记录只描述各参与方交给系统的输入。
