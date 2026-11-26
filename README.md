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

## 可运行实现

本仓库现在包含一个仅使用标准库的薄置备块池实现：

- `thinpool.py`：核心 `ThinPool`、JSON 快照/恢复、合成块设备 `SyntheticBlockDevice`；
- `scenario_runner.py`：按输入契约回放 JSONL，并输出每条操作结果与 inspect 报告；
- `demo_workload.py`：本地合成设备上的反复扩缩、写/覆盖写、承诺增加/撤销/移交、读取、删除、擦除、退役和重启演练；
- `solution.py`、`main.py`、`thin_pool.py`、`pool.py`：兼容入口；
- `test_thinpool.py`：承诺容量、移交限制、缩盘栅栏、unknown/stored/absent 回执、重启幂等、擦除和退役测试。

运行：

```bash
# 原有资料格式检查
python3 scenario_reader.py examples

# 全部单元测试
python3 -m unittest discover -v

# 不依赖外部文件的合成负载演练
python3 demo_workload.py
python3 solution.py

# 回放契约中的两个场景；--text 会附加中文控制台解释
python3 scenario_runner.py examples/shrink-before-late-write.jsonl --text
python3 scenario_runner.py examples/retirement-during-erase.jsonl --text

# 也支持标准输入和纯 inspect/read 输出
cat examples/retirement-during-erase.jsonl | python3 solution.py --inspect-only
```

## 核心模型

### 逻辑地址与物理槽

卷的 `size` 是可寻址逻辑块数；多个卷的逻辑容量之和可以超过物理槽数。只有以下容量会被立即落实：

1. 已确认首写：占用一个真实槽并形成逻辑映射；
2. 未用保底承诺：接受申请时就预留一个健康空闲槽，槽状态为 `reserved`，只能由所属卷的首写兑现；
3. 在途首写/覆盖写：槽状态为 `writing`，`unknown` 回执也继续占用；
4. 删除或缩盘后的槽：状态为 `erase_pending`，在对应 `erase_ack done` 前不会放回普通空闲池；若擦除已 done 但原首写仍是 `unknown`/未回执，槽会进入带 `waiting_for=write_receipt` 的 `writing` 状态，仍然不空闲，直到写请求也给出 `stored`/`absent` 结论；
5. 擦除失败或永久退役：分别进入 `erase_failed`、`retired`，不会被当作可分配块。

没有保底承诺的首写是尽力而为写，只能使用未预留的 `free` 槽。只要所有健康空闲槽都已为现有承诺背书，未保护首写就会停止；这也解释了控制台里“看起来空闲”的槽为何不能给普通卷使用。

### 承诺、缺口和移交

每个未用承诺是一个独立 credit：

- 创建卷时的 `guarantee` 和 `guarantee` 正增量都会先检查逻辑上限：未用承诺数不能超过当前未分配逻辑地址数；
- 同时检查物理容量：新承诺必须有未预留真实槽；无法同时满足旧承诺和新申请时，整个请求被拒绝；
- 首写提交后对应 credit 进入 `held`，因此不能被 `move` 移走；
- `stored` 回执确认首写生效后消耗 credit；
- 结论为 `absent` 且没有其他同槽未结回执时，credit 恢复为 `available`，原健康槽继续为它背书；
- `move` 只移动 `available` credit 及其预留槽；接收方最终承诺数不能超过其未分配逻辑地址；
- 缩盘会立即移除越界映射，并把无法再用于合法未分配地址的 excess credit 解除。

卷 inspect 中同时给出：

```text
reserved / reserved_slots       当前健康物理预留数和槽号
unused_guarantees               未用承诺总数（可能大于 reserved）
in_flight / writing_slots       未结论写请求和槽
erase_pending / ..._slots       待擦除槽
gap / shortfall                 没有健康槽背书的承诺数
```

因此 `unused_guarantees = reserved + gap`。池级报告还包含每个槽的中文 `reason`，说明它是已预留、回执不明、待擦除、擦除失败还是永久退役。

### 缩盘栅栏与迟到回执

缩盘或 `discard` 会立刻从当前可读 `mappings` 删除目标映射，并把同一逻辑偏移上的写请求标记 `detached_by=<resize/discard id>`。之后即使：

- 同一范围重新扩出；
- 进程从 JSON 状态重启；
- 旧 `write_ack stored` 迟到或重复；

旧回执也不会重建映射，读取仍为空。旧槽继续由原 `resize`/`discard` 请求的擦除流程处理；如果擦除已经 `done` 且槽被新承诺或新写复用，旧回执不会改变新所有者。

所有写/擦除回执均按请求 ID 幂等处理。首次终态结论生效，后续重复或冲突回执只记录为 duplicate，不重复消耗承诺、不重复释放槽。

### 持久化与合成设备

`ThinPool.save(path)` 原子写入 JSON；`ThinPool.load(path)` 或 `pool.restart()` 会重建卷映射、credit、未结写、擦除操作、回执历史和 `SyntheticBlockDevice`。回放器默认使用临时状态文件，并在每条消息后保存；收到 `restart` 时真正从磁盘重新加载。

可在 Python 中直接使用：

```python
from thinpool import ThinPool

pool = ThinPool(slots=[7, 8, 9, 10])
pool.create_volume("station-a", size=4, guarantee=2)
pool.write("x", "station-a", off=3, text="image-block")
pool.ack_write("x", slot=7, outcome="unknown")

pool.resize_volume("lower", "station-a", 3)
pool.resize_volume("raise", "station-a", 4)
pool = pool.restart()

pool.ack_write("x", 7, "stored")
assert pool.read("station-a", 3) is None       # 缩盘栅栏：旧数据不复活
pool.ack_erase("lower", 7, "done")
print(pool.inspect())
```
