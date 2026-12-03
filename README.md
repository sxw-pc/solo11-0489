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

### 单层混装与混装评估凭证

`blend_water` 把两个**不同的普通处理产品批**（混装批不得再作来源）各自的正整数升**未承诺**水量泵入同一容器，生成带独立批号和固定配比的混装批；任一来源批处于扣留、或取水量超过该批可用量时整笔拒绝，拒绝不改动任何来源余额、承诺或新批号。来源批的原产量、既有承诺和历史交付原样保留，泵走的水量从该批可用量中扣除，因此混装前后站内产品总量不变（例如 A、B 各 50 升、A 已承诺 15 升，各泵 20 升后，A、B 和混装批的可用量分别为 15、30、40 升）。

混匀后的容器可直接用 `record_quality` 登记化验，化验规则与普通批完全一致。容器尚无直接化验时，可用 `register_blend_report` 登记化验室发出的、带编号和采样时刻的混装评估报告：报告按源批标明读数，每一行是一组可能同时成立的读数，覆盖报告支持的全部情况；离线数据要求报告明确确认均匀混合后两个指标按取水升数加权，登记时以精确分数比较限值。行是可能值，不能任选一行或把各行平均后当作一次容器化验。

承诺和每次发运仍通过 `allocate_water` / `ship_water` 逐次核对，混装批须用关键字 `basis` 选择一种可签发的凭证：

- `basis="joint"`：保留每行内两个源批读数的配对关系，对每行计算加权读数后取所有行的最大值；能证明某组同时超标的情况不可能出现（例如两行细菌 (4,14)/(14,4)、各取 20 升时，加权细菌读数恰为 9，可接受工艺用水承诺）。
- `basis="bounds"`：只依赖各来源跨全部行的独立上界再加权，无需跨批关联保证；同一份报告只能证明细菌不超过 14，可签发灌溉凭证，工艺用水须等容器实测。

凭证同样受 `quality_max_age_seconds` 约束，年龄自报告采样时刻起算，泵水和开承诺单都不续期；年龄恰等于上限仍可用。`withdraw_blend_report` 撤回报告后，已发车次保留其交付量和当次采用的报告凭证，新发运被拒绝且未发水量仍为原客户保留；登记直接化验后，直接化验（含其最新性、年龄和扣留规则）始终优先，报告不能绕过过期或不合格的直接化验。撤回与发运同秒时按实际登记先后生效。每个 `Shipment` 记录当次依据的样本/报告编号及 `basis`（`direct`、`joint` 或 `bounds`），装车员可逐车次查询。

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

独立完整班次演示为 `python3 -B -m rainworks.demo`，使用演示内自行建立的原水池；它展示进水、处理、部分交付、产品扣留、客户退水、消耗调查及再处理。全套验证为 `python3 -B -m unittest -v`，包括原台账回归及 `test_rainworks.py` 的现场隔离、同秒化验、部分交付、追缴、退水、并发承诺和水量守恒用例，以及 `test_blending.py` 的混装原子性、固定配比、双层凭证、报告撤回、同秒顺序、样本年龄和混装守恒用例。
