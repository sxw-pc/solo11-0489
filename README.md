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
