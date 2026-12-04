# 载波复核案例数据（GSB1109-PERSONAL-60040）

这些 JSON 是 `carrier_audit` 引擎的输入卷宗，字段对应题面描述的“库”：

- `timeline`：按抄表顺序排列的时间轴条目。
  - `mask_change`：客户端换掩码（RFC2217 `SET_MODEMSTATE_MASK`，选项号 `0x0b`）。
  - `pin_read`：桥在某个时格读过引脚（对应原生 `PortManager.check_modem_lines`）。
    - `mask`：该读点生效的调制解调器状态掩码；
    - `status_byte`：桥发出的 `SERVER_NOTIFY_MODEMSTATE`（`0x6b`）负载字节；`null` 表示该时格静默（没有状态报文，本身也是一项观测）；
    - `forced=true` + `trigger="forced"`：强制状态查询的回报；`trigger="notify"`：桥主动变化通知；
    - `sample_id` 相同的动作声明为同一物理样次，必须共用一份电平；
    - `byte_id`：该物理样次带走的原字节（如 `a`、`b`）。
  - `independent_reading`：另一台独立装置的抄表（补件证据）。
- `origin.cd`：窗口起点“桥上次记下的状态”，小样为 CD 低（`0`）。
- `bytes`（大卷）：等步长字节号序列，`slot` 与时间轴格位对齐。
- 更正案例的 `candidates` 是列明的相邻等步偏移位置（槽位单位 Δ），`gates` 是同一采集头的多个关卡及其抄表采样电平。

文件清单：

- `small_sample_original.json`：题面小样原回执顺序（仅库内记录）。
- `small_sample_meter.json`：同上，补入第二装置确认第二拍 CD 高。
- `small_sample_reordered.json`：回执改为先变化通知 `0x08`、后强制零 `0x00`。
- `small_sample_reordered_meter.json`：变体再补第二拍 CD 高。
- `correction_case.json`：H-7 旧字节至状态秒表更正，候选偏移 `[0,1,2,3]`，四个关卡。
- `large_roll.json`：96 字节大卷，12 个桥读点，指定字节 `B047`。
- `carrier_audit_bundle.json`：上述全部案例的打包文档（`load_bundle` 可一次读入）。

重新生成（大卷状态字节由原生 `PortManager` 回放地面真值引脚过程产生）：

```bash
.venv/bin/python -m carrier_audit.fixtures cases
```

真实库导出只要按同一 schema 落盘，即可直接用：

```bash
.venv/bin/python -m carrier_audit.cli audit   cases/small_sample_meter.json
.venv/bin/python -m carrier_audit.cli correct cases/correction_case.json
.venv/bin/python -m carrier_audit.cli evidence cases/large_roll.json --byte B063
.venv/bin/python -m carrier_audit.cli bridge cases/large_roll.json
```
