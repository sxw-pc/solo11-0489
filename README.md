# 设施雨洪台账

`stormwater.FacilityLedger` 使用 Python 3.10+ 标准库。每个实例管理一处设施，接收各池的容量和设施的统一排放配置。各池初始为空，台账保存在当前进程内。

```python
from stormwater import FacilityLedger

ledger = FacilityLedger(
    {"north": 1000, "south": 600},
    period_origin=0,
    period_seconds=86400,
    discharge_limit=300,
    sample_max_age_seconds=3600,
)
ledger.inflow("north", 1200, at=0)
ledger.transfer("north", "south", 250, at=30)
ledger.record_sample("south", passed=True, at=60)
ledger.discharge("south", 200, at=90)
assert ledger.volume("south") == 50
assert ledger.period_totals(90).remaining == 100
assert ledger.period_totals(90).overflow == 200
```

- 所有水量均以整升计。入流先填充可用库容，剩余水量记为溢流。转移必须整笔满足源池存量和目标池剩余容量。
- 入流和跨池转入使受纳池原有样本失效。同一秒内按操作顺序判断是否取了新样。排放要求最近的有效样本合格，且年龄不超过配置上限。
- `at` 和 `period_origin` 使用同一整数秒时间轴。记账按时间非递减顺序进行。计量周期从 `period_origin` 开始，含起点且不含终点。各池共用控制排放额度，溢流单独累计。
- `RequestRejected.reasons` 提供业务阻断代码，包括 `sample_required`、`sample_expired` 和 `sample_failed`。业务拒绝不改变存量、额度或历史。`history()` 返回已记账的入流、转移、样本和排放事件。

在仓库根目录运行 `python3 -m unittest` 执行全部测试（基线 6 个 + 来源限排场景 12 个）。

## 可选的来源限排能力

默认行为与旧版完全一致。需要对“受限来源水”的单笔排放设限时，在构造时显式开启：

```python
ledger = FacilityLedger(
    {"A": 100, "B": 100, "C": 100, "D": 100},
    period_origin=0, period_seconds=86400,
    discharge_limit=20,                 # 设施共享周期总额度（按实际总排放扣减）
    sample_max_age_seconds=10**9,
    source_limits=True,                # 开启来源限排
    restricted_discharge_limit=5,      # 单笔排放中“受限水”的最大允许升数
)
```

也可以先按原接口建账，稍后调用 `ledger.enable_source_limits(5)` 开启。未开启时调用任何新入口（或 `inflow(..., restricted=True)`）都会得到 `RequestRejected("source_limits_disabled")`，原接口与原行为不变。

### 标记受限整笔来流

每笔入流是一个不可拆分的来源批次；用关键字 `restricted=True` 标记整笔属于受限来源（该笔实际蓄入池中的升数全部按受限水计；全部溢出的部分不进入任何池，只照常计入周期溢流）：

```python
ledger.inflow("A", 5, at=0, restricted=True)   # 5 升受限水
ledger.inflow("A", 5, at=1)                    # 5 升普通水
```

### 同秒转移的分别指认

每个事件都有单调递增的 `seq`（`Event.seq`），`transfer()` 返回的事件对象可直接作为转移凭据；即使两笔转移发生在同一秒（`at` 相同），`seq` 也不同：

```python
t1 = ledger.transfer("A", "B", 5, at=10)
t2 = ledger.transfer("A", "C", 5, at=10)      # t1.at == t2.at, t1.seq != t2.seq
```

### 补录转移实测读数

对一笔**已成功**的转移补录管线上实测到的受限水升数。`transfer` 参数接受转移 `Event` 或其 `seq`：

```python
ledger.record_transfer_reading(t1, 3, at=20)          # A->B 这笔泵送实测含 3 升受限水
ledger.record_transfer_reading(t2.seq, 0, at=20)     # 也可用序号指认
```

读数是该笔转移受限水量的**精确等式约束**。读数必须是 `0..转移升数` 的整数，并且加入后仍存在与全部既有水量事件、此前读数相容的整升分配；否则抛出 `RequestRejected`，原因码为：

- `reading_already_recorded`：该转移已有 accepted 读数（一笔转移只接受一份实测；重复/矛盾补录被拒）；
- `reading_incompatible`：读数与已记水量、此前读数或守恒事实不相容。

拒绝是原子的：原有上界、存量、历史和周期额度都不受影响，仍可照常查询。读数本身作为 `kind="source_reading"` 的事件进入 `history()`，其 `ref` 字段指向转移的 `seq`，`liters` 为实测值。

### 只读来源上界

```python
ledger.source_upper_bound("D", 10)   # -> int
```

返回“拟议排放 10 升”在**所有**与全部水量事件和已接受实测相容的整升分配中，本笔最多可能带出的受限水升数。这是只读入口，不修改任何状态；别名 `restricted_upper_bound(pond, liters)` 等价。

上界由一个精确的整数流求解器计算：把受限升数视为单一商品，在按事件边界展开的时间网络上做带下界的最大流可行性检验，再对查询弧做二分搜索取最大值（实现见 `stormwater.py` 中的 `source_allocation_feasible` / `source_restricted_upper_bound`，并用穷举枚举做过随机对拍）。池内没有来源分配证据时，所有满足整升守恒的分配都允许——例如 A 只有 5 升受限水时，分别查询 B、C 各得 5，但 A→B、A→C 之后再全部汇入 D，D 排 10 升的联合上界仍是 5，两个极端不能同时成立。

### 实际排放的判定

`discharge(pond, liters, *, at)` 沿用原有全部检查（样本存在/合格/未过期、存量、设施共享周期余额），在来源限排开启时**用提交当时的状态重新计算**该笔的来源上界：

- 若 `source_upper_bound(...) > restricted_discharge_limit`，追加阻断原因 `restricted_limit_exceeded`，整笔排放不记账、不扣额度；
- 边界相等（上界恰等于单笔上限）放行；
- 放行后仍按**实际总排放升数**扣减共享周期额度；
- 实际排放的来源份额**不做指定**：排放只是一笔未标注组成的出流，之后所有仍可能的余水组成都保留。因此不能把“按上界放行”误记成“已经排走上界对应的受限水”——首次无实测排放后，余水组成的可能性必须原样保留，后续上界才不会被算错。

## 现场单表位取证路线（测试中的选型说明）

现场有时只够在一段管线上装来源计量。推荐的实用取证路线是：**把计量表装在“进入待排放池的最后一段跨池管线”上**（验收例子里的第二段 `B -> C`，即末端表位）。

- 末端读数直接固定了末端排放池**实际收到**的那批水的受限组成：第二段读到 `0`，则 C 的 5 升全部为普通水，`source_upper_bound("C", 5) == 0`，在单笔上限 2 下应放 C；
- 同一读数经全网守恒与时间链回传约束上游，但它**不约束** A 池中尚未转出的 5 升：A→B 那一笔在本次验收中没有读数，A 留下的 5 升仍可能全是受限水，`source_upper_bound("A", 5) == 5 > 2`，应拦 A；
- 若控制点是上游源池 A 的排空，则应把表装在第一段 `A -> B`：读到 `3` 时，由 A 原有 `5R + 5N` 的守恒可直接推出 A 留下 `2R + 3N`，排空 A 5 升的上界为 2（等于上限，放行 A）；而 C 经过 B 中新增 5 升普通水后的二次混合，5 升中最多仍可含 3 升受限水（上界 3，拦截 C）。

两份读数可以来自**同一次真实分配**：`A->B` 携 `3R+2N`；B 补入 5 升普通水后持有 `3R+7N`；`B->C` 携 `0R+5N`；于是 B 留 `3R+2N`、A 留 `2R+3N`。测试 `MeterPlacementTests.test_both_readings_together_are_one_coherent_allocation` 证明两份读数同时补录被接受且边界自洽；而两个表位的独立验收（每次只提交所选位置的那份读数）由 `test_first_segment_meter_reading_3_releases_A_blocks_C` 与 `test_second_segment_meter_reading_0_releases_C_blocks_A` 对照，体现仪表位置如何改变“哪一池可以放行”。随后对已记录第二段 `0` 读数的台账补报该笔带走 `1` 升的读数会被拒绝（`reading_already_recorded`），C 仍按原证据获准排放并正常消耗额度。

## 测试覆盖的验收场景

`test_stormwater.py` 中新增三类测试：

- `SourceLimitAcceptanceTests`：A 蓄 5R+5N、各转 5 到 B/C 再全部汇入 D；D 排 10 上界 5（含 B/C 极端互斥）；D 合格样、单笔上限 5、周期额度 20，实排 8 后 D 剩 2、周期只扣 8；A 新蓄 3R 并转 D、重采样后排空 D 上界 5 且获准、累计控制排放 13；满池接收全溢流受限来水时溢流照计、样本失效、重采样后上界只反映池内余水；部分溢流；提交时重新判定。
- `MeterPlacementTests`：上述两段表位对照、冲突读数拒绝后原证据仍可放行 C 并扣额度、双读数相容、跨证据不相容读数拒绝、越界/类型错误。
- `TransferIdentityAndOptInTests`：同秒两笔转移按 `seq` 分别指认、未启用设施保持原接口原行为、启用必须配置上限及别名查询。
