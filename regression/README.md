# 门店订单 Geocoder 继承离线回归（GSB1109-PERSONAL-43888）

升级前的一组**纯离线**回归，针对仓库冻结的 Geocoder `1.8.6` 快照（`lib/`）。
用仓库真实的 `geocoded_by` / `reverse_geocoded_by` 模型钩子与真实的
`Nominatim` / `Photon` Lookup（真实构造请求 URL 与参数、真实解析 JSON），
仅在 HTTP 边界用本地定位替身（`regression/lib/local_double.rb`，替换
`Geocoder::Lookup::Base#make_api_request`）返回脚本化应答；不访问网络，
不依赖 ActiveRecord / SQLite / webmock（`.gsb/Gemfile` 只有 geocoder +
test-unit 等最小 gem）。

## 运行

```bash
# 生成 results/trace.json（完整轨迹）与 results/frozen-baseline.md（对照报告）
BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby regression/run_regression.rb

# 经典 Test::Unit 回归（12 个用例；失败信息携带 C1/C2/C3 代码与证据）
BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby regression/regression_test.rb

# 升级后门禁：任一规范检查失败即非零退出（冻结基线当前为红，升级修复后应变绿）
BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby regression/run_regression.rb --strict
```

或直接 `./regression/run.sh [--strict]`（自动定位仓库根并使用 `.gsb` bundle）。

产物：

- `results/trace.json` —— 每次实际供应方、方向、完整 URL、解码参数、查询文本/坐标、
  替身标记与匹配情况、回调事件（结果数/标记/字段）、每步写列快照、类级
  `geocoder_options`、全部判定与分类器自检。
- `results/frozen-baseline.md` —— 冻结版本的预期 vs 实际对照报告（本目录已附
  本次运行的基线）。
- `results/test-unit-frozen.log` —— 冻结版本下 Test::Unit 的实际输出留档。

## 模型与场景（声明按升级简报原样转录）

| 场景 | 模型 | 原始声明 | 操作次序与脚本应答 |
| --- | --- | --- | --- |
| `parent_forward` | `StorePickupOrder`（父类/旧订单） | `geocoded_by :input_address, latitude: :pickup_lat, longitude: :pickup_lon, lookup: :nominatim, language: 'zh', params: {countrycodes: 'cn'}`，回调只写揽收两列 | 新订单填“松路 10 号”，揽收初始 (22,113)、`review_address='旧审核地址'`；替身回 `(31,121)` + 标记 `N-CN` |
| `audit_inherited` | `AuditReviewOrder < StorePickupOrder`（审核子类） | 只声明 `reverse_geocoded_by :verify_lat, :verify_lon, address: :review_address, lookup: :photon, language: 'en'`，回调只写 `review_address`；正查应继承父类 | 先正查（应得 `N-CN`、揽收写 (31,121)），再反查：把 `(30,120)` 送给英文 Photon，首回 `R-EN`，再反查一次替身回空，回调保留 `R-EN`；揽收两列始终 (31,121) |
| `sibling_japan` | `JapanPickupOrder < StorePickupOrder`（兄弟子类） | 重新给出完整正查声明：同读 `input_address`，列仍为 `pickup_lat/pickup_lon`，回调仅写两列；`nominatim` + `language: 'ja'` + `params: {countrycodes: 'jp'}` | 同一文本回 `(35,139)` + `N-JP`；跑完复查父类与审核子类，供应方/地址/坐标互不串扰 |
| `recheck_parent_cn` / `recheck_audit_reverse` | 父类、审核子类各新建实例 | 同上 | 兄弟子类运行后再各跑一次，验证类级路由与实例状态独立 |
| `twin_forward_first` | `BidirectionalForwardFirstOrder`（同类双向） | 先声明 CN 正查、后声明 EN 反查；字段/参数/回调同上 | 运行次序统一为 正查→反查→反查（R-EN→空保留） |
| `twin_reverse_first` | `BidirectionalReverseFirstOrder`（同类双向） | 先声明 EN 反查、后声明 CN 正查；其余完全相同 | 同上运行次序；两份应给出**相同轨迹** |

预期由 `regression/lib/plan.rb` 从简报的原始声明独立描述，**不**读取
Geocoder 运行时合并出的 `geocoder_options` 来决定“应该怎样”——那份共享
哈希正是受测对象。实际轨迹来自替身钩子对真实 Lookup 的记录。

## 失败分类（`regression/lib/classifier.rb`）

回归不只断言相等，还把红项映射到三个可区分的根因码；另有三份手工坏轨迹
探针（`classifier.self_probes`，报告“分类器自检”表）证明分类器不会混淆：

- `C1_CHILD_LOST_PARENT_FORWARD_DECLARATION` —— **子类丢了父类声明**。
  子类只调用 `reverse_geocoded_by` 时，`Geocoder::Model::Base#geocoder_init`
  为子类新建独立 `@geocoder_options` 并只合并反查键（`:geocode/:user_address`
  缺失，且 `:latitude/:longitude` 被改成 verify 列），父类正查声明在子类
  层面丢失，`audit.geocode` 不发出任何请求。
- `C2_DECLARATIONS_SHARE_ONE_ROUTE` —— **声明仍在却共用了路由**。
  同一类里先后调用两个声明时共用一份 `@geocoder_options`，后一声明的
  `lookup/language/params`（以及 `:latitude/:longitude`）覆盖先声明；
  两个回调块都在，但先执行方向被路由到后声明的供应方（如先正查的双向类
  正查被发往 Photon/en）。
- `C3_REVERSE_READS_JUST_WRITTEN_PICKUP_COORDS` —— **路由正确但反查读了
  刚写的揽收坐标**。先反查后正查的双向类中，正查声明最后把
  `:latitude/:longitude` 覆盖回 `pickup_lat/pickup_lon`；正查回调刚写入
  (31,121)，随后 `reverse_geocode` 的 `to_coordinates` 就读到 (31,121)
  发给（被覆盖成 Nominatim/zh/cn 的）反查路由，而不是 `verify_lat/verify_lon`
  的 (30,120)。
- 另有 `TWIN_TRACE_DIVERGENCE`（两份声明顺序的轨迹不一致）、
  `WRITE_MISMATCH`、`INDEPENDENCE_LEAK`、`TRACE_MISMATCH` 作为次级码。

## 冻结版本（Geocoder 1.8.6 @ `74309b8`）实际对照结论

`run_regression.rb`：38 项检查 30 通过 / 8 失败；分类器探针 3/3 正确区分。
`regression_test.rb`：12 用例 / 101 断言，5 个用例失败，恰好对应上述三类
缺陷（`results/test-unit-frozen.log`）。

**冻结版本已通过、留档对照的行为：**

- 父类单次 CN Nominatim 正查：URL 含 `accept-language=zh&countrycodes=cn&q=松路 10 号`，
  替身 N-CN 回 (31,121)，回调只写 `pickup_lat/pickup_lon`，`review_address`
  保持“旧审核地址”。
- 兄弟子类 JP 重声明独立生效：URL 含 `accept-language=ja&countrycodes=jp`，
  N-JP 回 (35,139) 写揽收两列；父类/审核类的类级选项与已完成实例均不被改写。
- 审核子类的**反查腿**本身正确：两次 Photon 请求均为
  `https://photon.komoot.io/reverse?lang=en&lat=30&lon=120`；首回写
  `review_address=R-EN`，第二次空结果时回调守值保留 `R-EN`；`verify` 列不变，
  反查回调不碰揽收列。
- 类间选项哈希隔离、复查新实例路由一致、替身全程离线且记录完整。

**冻结版本暴露的升级前缺陷（本回归按简报规范判红）：**

1. `audit_inherited` 正查步骤 0 次请求 → C1；审核订单揽收列停在初始 (22,113)，
   未拿到 N-CN/(31,121)。
2. `twin_forward_first` 第 1 步正查实际走 `photon.komoot.io/api?lang=en&q=...`
   → C2；揽收列未被写成 (31,121)。
3. `twin_reverse_first` 第 2/3 步反查实际走 Nominatim reverse 且坐标为
   正查刚写入的 `lat=31.0&lon=121.0`（而非 Photon 的 30,120）→ C3；
   `review_address` 停在“旧审核地址”。
4. 两份双向声明轨迹不一致 → `TWIN_TRACE_DIVERGENCE`。

升级（修复跨父/子类与同类双向声明的选项隔离与按方向绑定字段/路由）后，
预期 `run_regression.rb --strict` 退出 0、`regression_test.rb` 全部通过；
若修复方式只合并父类选项而未按方向隔离 `:latitude/:longitude/:lookup/...`，
C2/C3 检查仍会红并给出对应代码与证据。

## 目录结构

```
regression/
  README.md                     本文件
  run.sh                        便捷入口
  run_regression.rb             报告/JSON 生成器（--strict 门禁）
  regression_test.rb            Test::Unit 包装（失败码即分类）
  lib/
    offline_runtime.rb          最小 ActiveRecord 表面 + 加载仓库 geocoder + Railtie 接线
    local_double.rb             本地定位替身、HTTP 钩子、逐次调用记录、脚本应答
    order_models.rb             门店模型层级与两份双向声明（含记录型回调）
    plan.rb                     从原始声明独立推导的预期轨迹/终态
    classifier.rb               轨迹比对 + C1/C2/C3 分类 + 自检探针
    suite.rb                     场景编排、快照、聚合判定
    report.rb                   trace.json / frozen-baseline.md 渲染
  results/
    trace.json                  完整机器可读轨迹
    frozen-baseline.md           冻结版本实际对照报告
    test-unit-frozen.log         冻结版本 Test::Unit 输出留档
```
