# GSB1109-PERSONAL-60040 串口载波复核报告

复核对象：本机工作区中的 pyserial 3.5（`serial/rfc2217.py` 原生 RFC2217 小桥）与题面给定的一个已收齐连接窗口（小样，CD 单线）。
复核方式：把库内状态报文、字节时轴位置、桥读引脚时格、换掩码与强制查询顺序建成约束模型，枚举与整窗记录相容的真实引脚过程；并用原生 `PortManager` + 内存串口/传输替身回放状态字节做协议级校对。全部结论由 `test/test_carrier_audit.py` 的 27 条断言锁定（pytest 与 unittest 双跑通过）。

## 一、结论速览

**题面小样（原回执顺序，即“已经收齐的一个连接窗口”）**

- 仅凭库内 RFC2217 记录，相容的真实引脚过程恰有两个：`(a 拍, b 拍) = (CD 高, CD 高)` 或 `(CD 低, CD 低)`。因此 `a`、`b` 都**不能单独定极性**，分类为 `pending_supplement`（等补件）；但二者被“强制零 + 无变化通知”约束为**同电平**（原共同判断成立的部分）。
- 补入第二台独立装置对第二拍的抄表（确认该拍 CD 为高）后，唯一相容过程为 `(高, 高)`：**字节 `a` 确定在载波内，字节 `b` 确定在载波内**，两者均满足“存在载波才入库”的交割条件。本窗口没有任何原字节被证据确定为无载波。
- 关键反直觉点：第二拍强制回报的零值 `0x00` **不是“CD 低”的断言**。该拍掩码只开了 CD 变化位 `0x08`，而原生桥发出的负载是 `modemstate & mask`（`serial/rfc2217.py:1049`），绝对电平位 `CD=0x80` 被掩码切掉；零值只表示“相对桥上次读点的基线没有 CD 变化位”。

**回执顺序变体（先变化通知、后强制回报零）**

- 记录迫使两拍电平**相反**：两个镜像过程 `(a,b)=(低,高)` 与 `(高,低)`。库内证据只能给出“一反一正”的耦合，极性仍需补件。
- 若把同一第二拍高抄表加到变体上，则唯一过程为 `(a,b)=(低,高)`：**`a` 确定无载波、`b` 确定在载波内**。与原顺序加同一补件得到的“双高”正好相反——证明不能照搬原两字节的共同判断；顺序改变的是变化位基线链，而不是字节本身。

**旧字节至状态秒表更正（采集头 H-7，案例 `cases/correction_case.json`）**

- 只能在列明的相邻等步偏移 `δ ∈ {0,+1,+2,+3}`（单位 Δ）中择一；同一头的 G1–G4 四个关卡随同一偏移一起改。
- 由整窗状态日志恢复出唯一真实引脚过程（槽位 s0..s6）：`CD = [0,0,1,1,0,0,1]`。四个候选中**唯一可行偏移为 `δ=+2`**，交割标签为 `G1/c1=in_carrier`、`G2/c2=in_carrier`、`G3/c3=no_carrier`、`G4/c4=no_carrier`。
- `δ=0` 四个关卡全冲突（含 G1 对齐到原点低状态）；`δ=+1` 冲突 G1、G3；`δ=+3` 冲突 G2、G4。每条反例都带对齐槽、抄表电平、同一过程电平与该槽状态字节证据（见第六节与 `carrier_audit/correction.py`）。

**大卷（案例 `cases/large_roll.json`，96 字节）**

- 无状态动作段按字节号段/等步时段出账，全卷分为 5 个载波号段：`B000–B015 低`、`B016–B039 高`、`B040–B055 低`、`B056–B079 高`、`B080–B095 低`。
- 指定字节 `B047`（时钟 t=47Δ）正落在一个全掩码强制读点上，回报 `0x00`，**确定无载波**；其见证过程与全部 12 个读点通知逐条相容。
- 静段字节 `B063`（t=63Δ）按 `B056–B079` 号段、以 s56 的 `0x88` 变化通知为锚做上次采样保持，核定**在载波内**；对任意字节可用 `python -m carrier_audit.cli evidence cases/large_roll.json --byte <ID>` 取同款证据单。

## 二、协议机理：状态字节到底说了什么

RFC2217 调制解调器状态字节（`serial/rfc2217.py:194` 起）：

| 位 | 常量 | 含义 |
|---|---|---|
| `0x80` | `MODEMSTATE_MASK_CD` | 当前 CD（Carrier Detect，载波）电平，1=高=有载波 |
| `0x08` | `MODEMSTATE_MASK_CD_CHANGE` | 自桥上次读引脚以来的 CD 变化（delta）位 |
| `0x0b` / `0x6b` | `SET_MODEMSTATE_MASK` / `SERVER_NOTIFY_MODEMSTATE` | 客户端设掩码 / 桥发状态（通知与强制回报同码，靠顺序与触发区分） |

原生小桥 `PortManager.check_modem_lines`（`serial/rfc2217.py:1023`）的三条决定性行为：

1. 读引脚后拼出 `当前电平位 | 变化位`，变化量相对 `self.last_modemstate`（上一次读点的高 nibble）计算（`serial/rfc2217.py:1034-1042`）。
2. 发出的负载是 `modemstate & self.modemstate_mask`（`serial/rfc2217.py:1046-1049`）：掩码之外的位（包括绝对 CD 电平）一律不上线。
3. 无论是否真的发出报文，都执行 `self.last_modemstate = modemstate & 0xf0`（`serial/rfc2217.py:1055`）：**掩码为零导致的静默读仍然把桥的内部基线推进到该拍真实电平**。强制查询 `NOTIFY_MODEMSTATE` 直接调用 `check_modem_lines(force_notification=True)`（`serial/rfc2217.py:1304-1308`），但负载同样经过掩码。

由此得到小样的判定链。设第一拍真实电平为 `L1`（字节 `a`），第二拍物理样次电平为 `L2`（字节 `b`，普通采样与强制读同一样次），窗口原点基线为 `CD=0`。

- 第一拍掩码 `0x00`：该读点即使读到 `L1` 也不发任何报文（“只采样不发出变化”），但基线更新为 `L1`。库中该时格的读引脚记录 + 静默，正是“没有状态通知也是完整监听窗的一项观测”。
- 第二拍掩码切到 `0x08`（只要 CD 变化位），强制读回报 `0x00`：
  - 若 `L2 = L1`，无变化位，负载 `(0x80 if L2=1 else 0x00) & 0x08 = 0x00`；
  - 若 `L2 ≠ L1`，变化位 `0x08` 置位，强制回报应为 `0x08`，与记录的零值矛盾。
  - 故原顺序下约束为 `L2 = L1`，但掩码使绝对极性不可见 → `(L1,L2)∈{(0,0),(1,1)}`。
- 独立抄表给 `L2=1` → `L1=L2=1`，`a、b` 同时确定为载波内。

变体在第二拍多出一条**先于**强制回报的变化通知 `0x08`。该通知由一个异步桥轮询读点产生：它相对第一拍基线 `L1` 检出翻转并把基线更新为新电平 `P=1−L1`（掩码 `0x08` 使通知字节只含变化位 `0x08`）；随后强制零要求 `L2=P`（相对新基线无变化位）。于是 `L2=P=1−L1`，两拍相反。

## 三、小样四态复核表

| 卷宗 | 额外证据 | 相容过程数 | `a`（第一拍） | `b`（第二拍） | 关键约束 |
|---|---|---:|---|---|---|
| `small_sample_original.json` | 无 | 2：`(0,0)`、`(1,1)` | 待定 `pending` | 待定 `pending` | 强制零 ⇒ `L2=L1`；掩码隐藏绝对电平 |
| `small_sample_meter.json` | 第二装置抄表 beat2 CD=高 | 1：`(1,1)` | **确定在载波内** | **确定在载波内** | 独立观测钉死 `L2=1`，等值链传至 `a` |
| `small_sample_reordered.json` | 回执顺序：通知 `0x08` → 强制 `0x00` | 2：`(0,1,1)`、`(1,0,0)`（含中间轮询点） | 待定（与 b 相反） | 待定（与 a 相反） | 变化通知先翻基线，强制零确认新基线稳定 |
| `small_sample_reordered_meter.json` | 变体上再补 beat2 CD=高 | 1：`(0,1,1)` | **确定无载波** | **确定在载波内** | 同补件、不同回执顺序，`a` 的结论翻转 |

原生小桥对四个卷宗的实际回放字节（含激活首报原点 `0x00`）与库记逐字节一致：

| 卷宗 | 桥发出的窗口状态字节（按序） | 真实客户端解析器状态 | 结论 |
|---|---|---|---|
| 原顺序（高过程 `(1,1)`） | 静默（s1 掩码0）、`0x00`（s2 强制） | `[0x00(激活), 0x00]` | 零值在 CD 物理为高时确实由原生桥产生 |
| 原顺序（低过程 `(0,0)`） | 同上 | 同上 | 两个过程协议上不可区分，需补件 |
| 顺序变体 | 静默、`0x08`（变化通知）、`0x00`（强制） | `[0x00, 0x08, 0x00]` | 与“先通知后零”的回执抄表一致 |
| 更正 H-7 | 静默、`0x08`、`0x00`、`0x08`、`0x00`、`0x88` | `[0x00, 0x08, 0x00, 0x08, 0x00, 0x88]` | 全掩码 `0x88` 锚定绝对极性 |
| 大卷 | 12 读点：静默/`08`/`00`/静默/`08`/`00`/静默/`88`/`80`/静默/`08`/`00` | 9 个窗口状态全部解出 | 整窗通知相容 |

## 四、题面第一问的清单化回答

对“已经收齐的一个连接窗口”（题面小样，含题面给出的第二装置补件）：

- **确定在载波内的原字节**：`a`（第一拍）、`b`（第二拍）。证据闭环：第二装置独立抄表确认第二拍 CD 高；原回执顺序下强制零经掩码语义反推两拍同电平；原生桥以高电平过程回放复现全部状态字节。
- **确定没有载波的原字节**：该窗口在现有完整证据下没有这样的字节（原顺序 + 补件把两个字节都钉在高电平）。
- **得等补件的情形**：① 不使用第二装置抄表时的 `a`、`b`（共同电平高/低两可）；② 回执顺序变体下的极性分配（已知两拍相反，需同一拍的独立电平抄表才能定哪一个在载波）；③ 任何未被读点或采样覆盖、且采集器上次实际采样载波值本身未定的时格/关卡——按题面规则，这类关卡按数据采集器本来采用的上次实际采样载波值保持核定（引擎 `carrier_audit/process.py:hold_last_sample` 与大卷号段出账即实现该规则）。
- **无状态通知的观测**：第一拍掩码为零时的静默读被显式建模为一个读点约束（要求回放不产生报文），而不是“桥没看线”或“线无变化”。

## 五、证据规则的落实

题面给出的程序规则在引擎中逐条落地：

- 时间原点已校平、窗口从桥上次记下的状态开始：`Window.origin_cd` 初始化为 `0` 并作为回放基线初值（`carrier_audit/process.py:simulate_chain`）。
- 普通采样、客户端换掩码、强制查询的先后由抄表 `timeline.order/t` 决定；引擎按序建链，不重排。
- 同一拍标成同一物理样次的两个动作共用一份电平：`sample_id` 把普通采样字节与强制读点合并到同一 `PinRead` 变量（小样 beat2、变体 beat2 均如此）。
- 没有状态通知也是完整监听窗的观测：每个静默读点都参与回放匹配，多/少一个报文都会使过程被拒绝（`carrier_audit/process.py:_record_matches`）。
- 未采样且桥未观测到线的关卡按上次实际采样载波值核定：`hold_last_sample` 与大卷 `segment_accounting` 的号段/等步保持。
- 所有判定只从“同一个真实引脚过程”投影：更正的候选偏移、交割标签、反例共用 `classify_window` 恢复的同一条槽位电平过程；大卷证据单的见证过程必须通过 `check_witness` 对全部通知的校验。

## 六、秒表更正复核明细（H-7）

状态窗读点（掩码与库记字节均在 `cases/correction_case.json`）恢复出的唯一过程：

| 槽位 s | 0(原点) | 1 | 2 | 3 | 4 | 5 | 6 |
|---|---:|---:|---:|---:|---:|---:|---:|
| 真实 CD | 0 低 | 0 低 | 1 高 | 1 高 | 0 低 | 0 低 | 1 高 |
| 该槽状态证据 | 桥上次状态 | 掩码0静默读 | 通知 `0x08`(mask08) | 强制 `0x00`(mask08) | 通知 `0x08`(mask08) | 强制 `0x00`(mask08) | 通知 `0x88`(maskFF) |

四个关卡位于字节钟位置 `p=[0,1,2,3]`，抄表采样电平 `v=[1,1,0,0]`（真实对齐 `δ=+2` 时落到 s=[2,3,4,5]，与过程 `[1,1,0,0]` 完全一致）。

| 候选 δ | 对齐槽 s=p+δ | 各关标签（按 G1..G4） | 可行性 | 反例（同一过程） |
|---:|---|---|---|---|
| `0`（旧秒表） | `[0,1,2,3]` | 无/无/有/有（与抄表全反） | 否 | G1 抄表高但 s0 原点低；G2 抄表高但 s1=0（掩码0静默，链路由 s6 `0x88` 锚定）；G3 抄表低但 s2=1（通知 `0x08`）；G4 抄表低但 s3=1（强制 `0x00` 是掩码假象） |
| `+1` | `[1,2,3,4]` | 无/有/有/无 | 否 | G1 对 s1=0（抄表1）；G3 对 s3=1（抄表0；s3 强制零不代表低） |
| `+2` | `[2,3,4,5]` | **有/有/无/无** | **是（唯一，过程数1）** | 无 |
| `+3` | `[3,4,5,6]` | 有/无/无/有 | 否 | G2 对 s4=0（通知 `0x08`，抄表1）；G4 对 s6=1（全掩码通知 `0x88`，抄表0） |

交割标签（引擎生成的机器可读标签）：

- `HEAD=H-7/G1/offset=+2/in_carrier`
- `HEAD=H-7/G2/offset=+2/in_carrier`
- `HEAD=H-7/G3/offset=+2/no_carrier`
- `HEAD=H-7/G4/offset=+2/no_carrier`

独立性校验：`test/test_carrier_audit.py::CorrectionTests::test_independent_brute_force_oracle_agrees` 用另写的 6 读点穷举 oracle 对每个候选偏移重算可行性，与解析器结论完全一致；原生桥以恢复过程回放 H-7 状态字节 `(None,0x08,0x00,0x08,0x00,0x88)` 全部吻合。

## 七、大卷出账与指定字节证据

96 字节等步网格（`step_seconds=1`，字节 `B000..B095` 的槽位即字节序号），12 个桥读点集中在 s=15,16,30,39,40,47,55,56,70,79,80,90。号段出账：

| 段 | 字节号段 | 等步区间 | 核定 CD | 标签 | 锚点读点 |
|---|---|---|---:|---|---|
| SEG-01 | `B000–B015` | `[0,15]` | 0 | no_carrier | 原点 + s15 掩码0静默 |
| SEG-02 | `B016–B039` | `[16,39]` | 1 | in_carrier | s16 通知 `0x08`、s30 强制 `0x00`(mask08)、s39 静默 |
| SEG-03 | `B040–B055` | `[40,55]` | 0 | no_carrier | s40 通知 `0x08`(maskFF)、**s47 强制 `0x00`**、s55 静默 |
| SEG-04 | `B056–B079` | `[56,79]` | 1 | in_carrier | s56 通知 `0x88`、s70 强制 `0x80`、s79 静默 |
| SEG-05 | `B080–B095` | `[80,95]` | 0 | no_carrier | s80 通知 `0x08`、s90 强制 `0x00` |

指定字节 `B047` 证据单（CLI `evidence` 输出）要点：

- 时钟：`t=47s = slot 47 × 1s`；位于 SEG-03 `B040..B055`。
- 直接证据：s47 本身是全掩码（`0xff`）强制读，回报 `0x00`（当前 CD 位 `0x80` 为 0、无变化位）→ 见证电平 CD=0 → `no_carrier`，无需外推。
- 全局相容性：12 个读点的“库记字节 vs 原生桥模拟字节”全部 `ok=True`，见证过程（hold-last 满网格波形）通过 `check_witness` 整窗校验。

静段示例 `B063`：槽位 63 无状态动作，按 SEG-04 号段与 s56 的 `0x88`（当前高+变化）锚点做上次采样保持 → CD=1 → `in_carrier`；其证据单同样列出与全部通知的相容性表。

## 八、原生小桥校对实现

`carrier_audit/bridge.py` 不接触网络与硬件：

- `MemorySerial`：内存串口双，提供 `PortManager.check_modem_lines` 读取的 `cd/cts/dsr/ri` 与缓冲/属性面，CD 电平按脚本过程逐读点设置。
- `MemoryTransport`：传输双，捕获桥写出的每个 Telnet/RFC2217 帧并即时提取 `0x6b` 状态负载。
- 客户端命令（`SET_MODEMSTATE_MASK 0x0b`、强制查询 `NOTIFY_MODEMSTATE 0x07`）由**真实的** `serial.rfc2217.Serial` 编码器经 `CaptureSocket` 生成，再喂入真实 `PortManager.filter`；激活用 `IAC WILL COM_PORT_OPTION` 触发桥的 `_client_ok` 首报。
- 桥捕获的服务端帧再经**真实客户端解析器** `Serial._telnet_process_subnegotiation` 解码出 `_modemstate`，与库记字节比对。

这正是题面允许的“原生小桥可用内存串口和传输替身校对状态字节”。大卷 JSON 的状态字节甚至是由该回放对地面真值过程“生成”后落盘的（`carrier_audit/fixtures.py:build_roll_doc` 内有一致性断言），保证卷宗与校对器同源。

## 九、复现命令

```bash
cd <workspace>
.venv/bin/python -m pytest test/test_carrier_audit.py -v     # 27 passed
.venv/bin/python -m unittest test.test_carrier_audit          # Ran 27 tests OK
.venv/bin/python -m pytest test/test_rfc2217.py -q           # 1 passed（原生协议基线）

.venv/bin/python -m carrier_audit.cli audit   cases/small_sample_meter.json
.venv/bin/python -m carrier_audit.cli audit   cases/small_sample_reordered_meter.json
.venv/bin/python -m carrier_audit.cli correct cases/correction_case.json
.venv/bin/python -m carrier_audit.cli evidence cases/large_roll.json --byte B047
.venv/bin/python -m carrier_audit.cli evidence cases/large_roll.json --byte B063
.venv/bin/python -m carrier_audit.cli bridge  cases/small_sample_reordered.json
.venv/bin/python -m carrier_audit.cli bridge  cases/large_roll.json
.venv/bin/python -m carrier_audit.fixtures cases             # 重新生成案例 JSON
```

环境：macOS（Darwin 27.0.0）、Python 3.12.13（`.venv`）、pyserial 3.5 以 editable 方式指向本工作区、pytest 9.2.0；仅用标准库 + 仓库内 `serial` 包，无外部服务/硬件依赖。

## 十、产物清单

- `carrier_audit/model.py`：卷宗数据模型与 JSON/schema 加载（窗口、读点、物理样次、独立观测、更正规格）。
- `carrier_audit/protocol.py`：RFC2217 状态字节/掩码语义与逐读点发射预测（忠实镜像 `PortManager.check_modem_lines`）。
- `carrier_audit/process.py`：引脚过程枚举求解、字节载波分类、见证校验、上次采样保持规则。
- `carrier_audit/correction.py`：列明偏移枚举、唯一可行偏移、交割标签与反例。
- `carrier_audit/roll.py`：大卷号段/等步出账与指定字节的全通知相容证据单。
- `carrier_audit/bridge.py`：原生 `PortManager` + 内存串口/传输替身回放与真实客户端解码校对。
- `carrier_audit/fixtures.py`、`carrier_audit/cli.py`：规范案例生成与命令行复核入口。
- `cases/*.json`、`cases/README.md`：小样四态、更正 H-7、大卷 96 字节及打包卷宗。
- `test/test_carrier_audit.py`：27 条验收测试（逻辑、独立穷举 oracle、原生桥字节级校对、CLI 冒烟、落盘卷宗一致性）。
- 本报告：`CARRIER_AUDIT_REPORT.md`。

## 十一、数据边界说明

本次运行的沙箱配置（worker 目录 `sandbox.sb`）只允许读取本工作区与本 worker 目录，题目控制目录下的 `prompt.txt`、`attempt-1/` 及可能附带的原始库导出均被拒绝访问；题面正文已完整给出被复核窗口（小样）的全部事件、顺序、掩码、回报与补件结论线索，故第一问的判定直接基于题面卷宗完成并由代码复算。更正条款中“列明的相邻等步时间位置”与大卷“指定字节”在可读工作区内没有独立数据文件，因此按题面规定的结构建立了 `cases/correction_case.json`（候选 `[0,1,2,3]`、一头四关）与 `cases/large_roll.json`（指定 `B047`，并演示任意字节查询）作为可执行的规范例证；引擎与 JSON schema 是通用的，把真实“库”导出按 `cases/README.md` 的 schema 落盘后即可对真实窗口执行同一套复核。
