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

在仓库根目录运行 `python3 -m unittest` 执行基线测试。

## 处理站与回用作业

`rainworks.StormwaterWorks` 在同一处设施中管理处理工单、回用水产品和客户保管责任，使用 Python 标准库。将现有 `FacilityLedger` 传给处理站，原有进水、跨池转移、采样和受控外排接口仍可使用。所有新作业通过同一 `StormwaterWorks` 实例执行；各返回对象是不可变快照，查询返回独立视图。状态仍保存在内存中，未提供跨进程共享或重启恢复。

处理列车有单批容量、滤料累计处理寿命、当前工单和物理隔离状态。`begin_treatment` 从指定池真实取走原水，并同时占用列车；它不是设施外排，不消耗统一外排额度。`finish_treatment` 记录产品量及损耗，产品量不能超过原水。滤料寿命按启动时的原水量消耗，工单中止也不返还寿命。运行中隔离的列车不得签发产品，须先用 `abort_treatment` 处置在制水，再完成有引用号的维修服务。维修后寿命复位，原中止工单和损耗保留。

每个产品批次独立化验。`record_quality` 的浊度及细菌计数使用非负整数，结果不与原池水样互相代替。灌溉用途限值为浊度不超过 20、细菌不超过 100；工艺用水限值为 5 和 10。分配和每次实际发运都重新核对用途、最新化验及样本年龄。样本年龄恰等于配置上限仍可用。达不到灌溉限值的结果会扣留产品并对已交付部分建立追缴，人工 `hold_product` 也执行相同处置。解除扣留必须有扣留之后实际登记的新合格化验，同秒按登记顺序判断；解除库存扣留不会自行关闭客户追缴。

`request_water` 保存客户、用途、申请量和交付期限。`allocate_water` 形成真实产品承诺，防止同批水重复分给不同客户；`ship_water` 支持分次交付，记录当次实际采用的样本。取消申请仅释放未交付承诺，已经送到客户的水仍保留保管责任。超期不伪造交付，而是在交班查询中展示尚未交付的升数。

客户实际使用以 `record_consumption` 登记，退水以 `receive_return` 登记。退回的水进入独立待处理区，不直接变成新产品，也不恢复原批的可承诺量。`begin_reprocessing` 将退水转入真实处理工单，重新签发的产品批次必须另取新样。每笔退水不能重复消耗。

追缴后禁止继续使用尚在客户处的水。保管客户须以自身身份确认追缴，实际退回在手水量；追缴前已经消耗的部分需要现场调查引用，不能用退回不存在的水抵销。`close_recall` 同时检查确认、实际保管余额和消耗调查。原发运、样本、消耗、退水及追缴记录分别保留。`handover` 汇总未交付申请、未结保管/追缴、在制工单、扣留产品及待处理退水。

`water_balance` 对原水池、产品、在制水、客户在手水、消耗、退水、处理损耗、溢流及受控外排作整升守恒核对。内部转移、取水处理和退水再处理不重复算作外来入水。`history` 保存处理站每次成功操作的顺序、时刻及参数；业务拒绝不推进操作时钟。

```python
from rainworks import StormwaterWorks

works = StormwaterWorks(ledger, quality_max_age_seconds=600)
works.register_train("line-A", 100, 1000, at=100)
works.begin_treatment("job-1", "line-A", "north", 100, at=101)
works.finish_treatment("job-1", "product-1", 90, at=102)
works.record_quality("lab-1", "product-1", 3, 5, at=103)
works.request_water("parks-1", "parks", "irrigation", 60, 200, at=104)
works.allocate_water("allocation-1", "parks-1", "product-1", 60, at=105)
works.ship_water("shipment-1", "allocation-1", 40, at=106)
assert works.water_balance()["difference"] == 0
```

## 雨区预报防溢承诺

`StormwaterWorks.commit_rain_protection` 把雨区预报、允许取水的班次与既有两本账（`FacilityLedger` 池容/来水/溢流、`AssetBook` 滤机占用/滤料寿命）连起来。值班员提交若干**互斥**的整升预报分支（`RainForecast` 含若干 `RainInflow(at, pond, liters)`）、雨区报定时刻 `zone_at` 和班次列表（`RainShift(id, train_id, start, end, ponds, max_liters)`）。

确认时系统对所有分支做穷尽排班证明：每个分支的每笔来水都必须在当时池容内**全部蓄下、溢流为零**；同一秒取水与来水按“先记来水”的保守顺序判定；班次按半开区间 `[start, end)` 检查同机重叠；每个班次只开一张工单、只从一座接通池取水；滤料消耗按当前 `used_liters` 加计划用量核对，不跨班次重复花用。`start < zone_at` 的班次是报定前决策，其“是否开机、从哪池取多少”在所有尚未排除的分支中必须完全相同；报定后的班次可按实际分支接续。找不到这样的共同决定时提交抛 `OperationRejected("rain_forecast_unprotectable", ...)`，且不产生承诺、动作、取水或滤料变化。

站内默认安排是**尽量延后**：只要报定后班次能覆盖各分支，报定前不预设任何取水；报定后按班次提交顺序选择最早可用的滤机班次和最小够用升数。也可把 `plan_rain_protection` 的结果或手工构造的 `RainPlan` 通过 `plan=` 传入，提交时会按实时台账重新验证（例如“第 2 秒先从 A 取 6 升、报定 B 后第 6 秒用 Y 腾 B”的提前安排）。

承诺成立后不移动任何水。`works.register_rain_zone("B", at=4)` 登记实际雨区分支；报定前已通过普通 `begin_treatment` 开出的真实工单（取水、滤料、工单身份）原样保留，报定只锁定剩余班次。此后普通 `begin_treatment` 与 `begin_reprocessing` 在扣原水/退水**之前**都会核对本次开工对已确认班次的占用与滤料预留：会破坏承诺的开工抛 `OperationRejected`（如 `rain_filter_life_reserved`、`rain_shift_time_overlap`、`rain_shift_pond_mismatch`），不先扣水再补回；不占用承诺资源的开工照常办理，滤机寿命已尽的开工仍由原有 `filter_service_required` 规则拒绝。承诺班次仍用原入口派工：`begin_treatment` 的 `(train_id, at)` 与计划班次精确匹配并自动关联工单，重复用工单 ID 派工由原有 `work_order_exists` 拦截，不会二次取水或扣滤料。

最后正常登记实际来水，再用 `works.verify_rain_commitment(at=10)` 核对：所选分支每笔来水都有对应入流事件且 `stored == liters、overflow == 0`，每个计划班次都有关联的已完工工单和 `treatment_withdrawal` 台账事件。返回 `RainVerification(fulfilled, inflow_checks, usage_checks, reasons)`；兑现后承诺阶段变为 `fulfilled`，可用 `close_rain_commitment(at=...)` 释放唯一承诺槽位。没有活动承诺的处理站，所有既有入口行为不变。`works.rain_commitment()` 返回不可变快照；`commit_rain`、`reserve_rain_capacity`、`confirm_rain_zone`、`check_rain_commitment`、`active_rain_commitment` 是同义别名。

```python
from rainworks import RainForecast, RainInflow, RainShift

forecasts = [
    RainForecast("A", (RainInflow(10, "A", 6),)),
    RainForecast("B", (RainInflow(10, "B", 6),)),
]
shifts = [
    RainShift("X-early", "X", 2, 3, ("A", "B"), 6),
    RainShift("X-late", "X", 6, 7, ("A", "B"), 6),
    RainShift("Y-late", "Y", 6, 7, ("A", "B"), 6),
]
view = works.commit_rain_protection("rain-commit-1", forecasts, shifts, zone_at=4, at=1)
works.register_rain_zone("B", at=4)
works.begin_treatment("rain-B-job", "X", "B", 6, at=6)   # matches the confirmed X-late shift
works.finish_treatment("rain-B-job", "rain-B-product", 6, at=7)
ledger.inflow("B", 6, at=10)                              # stored 6, overflow 0
assert works.verify_rain_commitment(at=10).fulfilled
assert works.water_balance()["difference"] == 0
```

独立完整班次演示为 `python3 -B -m rainworks.demo`，使用演示内自行建立的原水池；它展示进水、处理、部分交付、产品扣留、客户退水、消耗调查及再处理。全套验证为 `python3 -B -m unittest -v`，包括原台账回归、`test_rainworks.py` 的现场隔离、同秒化验、部分交付、追缴、退水、并发承诺和水量守恒用例，以及 `test_rain_commitment.py` 覆盖的不可接单提交原子失败、两种排班安排、守卫拒单与退水未处理、报定前真实工单保留、原入口派工与重复派工、同秒先来水规则和承诺兑现核对。
