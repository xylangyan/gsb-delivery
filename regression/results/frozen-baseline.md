# 门店订单 Geocoder 继承离线回归 —— 冻结版本实际对照（基线）

任务：`GSB1109-PERSONAL-43888`

## 运行环境

| 项 | 值 |
| --- | --- |
| 生成时间 (UTC) | 2026-12-01T19:27:58Z |
| Ruby | 4.0.7 (arm64-darwin23) |
| Geocoder | 1.8.6（仓库快照 `lib/geocoder.rb`） |
| Git 提交 | `74309b84f3397a0bee93970175c07059c6ed9b5a` |
| 运行方式 | `BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby regression/run_regression.rb` |
| 网络 | 无；`none (all requests served by ScriptedDouble at Lookup::Base#make_api_request)` |

## 总体结论

- 检查项：38，通过 30，失败 8。
- 分类器自检（C1/C2/C3 三种失败可分清）：3/3 通过。
- 冻结版本真实场景中检出的缺陷码：`C1_CHILD_LOST_PARENT_FORWARD_DECLARATION`, `C2_DECLARATIONS_SHARE_ONE_ROUTE`, `C3_REVERSE_READS_JUST_WRITTEN_PICKUP_COORDS`, `TWIN_TRACE_DIVERGENCE`（无则表示规范轨迹在冻结版本已全部通过）。

| 失败码 | 含义 | 冻结版本是否检出 |
| --- | --- | --- |
| `C1_CHILD_LOST_PARENT_FORWARD_DECLARATION` | 子类只声明反查后丢失父类正查声明：`geocode` 不发请求 | **是（见下方场景）** |
| `C2_DECLARATIONS_SHARE_ONE_ROUTE` | 两套声明仍在同一类，但共用一份 geocoder_options，后声明覆盖供应方/语言/参数路由 | **是（见下方场景）** |
| `C3_REVERSE_READS_JUST_WRITTEN_PICKUP_COORDS` | 反查坐标绑定被正查列覆盖，读到刚写入的 pickup_lat/pickup_lon 而非 verify_lat/verify_lon | **是（见下方场景）** |

## 场景轨迹与实际对照

### parent_forward — 父类 StorePickupOrder：中文 Nominatim(countrycodes=cn) 正查“松路 10 号”

模型：`StorePickupOrder`；实际发出定位请求 1 次。

类级 `geocoder_options`（实际声明状态，块以 has_*_block 表示）：

```ruby
{
  "geocode": true,
  "reverse_geocode": null,
  "user_address": "input_address",
  "fetched_address": null,
  "latitude": "pickup_lat",
  "longitude": "pickup_lon",
  "lookup": "nominatim",
  "language": "zh",
  "params": {
    "countrycodes": "cn"
  },
  "has_geocode_block": true,
  "has_reverse_block": false
}
```

| 步骤 | 动作 | 预期供应方/查询 | 实际供应方/方向 | 实际查询 URL / 参数 | 替身标记(匹配) | 回调结果 | 步骤后写列快照 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `parent.geocode` | `geocode` | Nominatim 正查 zh/cn “松路 10 号” → N-CN (31,121) | `nominatim` forward (Nominatim) | `https://nominatim.openstreetmap.org/search?accept-language=zh&addressdetails=1&countrycodes=cn&format=json&q=%E6%9D%BE%E8%B7%AF+10+%E5%8F%B7` | N-CN (matched) | forward_pickup_cn；n=1；marker=N-CN；addr="松路 10 号, 上海市, 中国"；writes={"pickup_lat":31.0,"pickup_lon":121.0} | {"input_address":"松路 10 号","pickup_lat":31.0,"pickup_lon":121.0,"review_address":"旧审核地址"} |

最终列快照：`{"input_address":"松路 10 号","pickup_lat":31.0,"pickup_lon":121.0,"review_address":"旧审核地址","verify_lat":null,"verify_lon":null}`

判定：

| 检查 | 结果 | 失败码 | 说明 / 证据 |
| --- | --- | --- | --- |
| `parent.route` | ✅ pass | `PASS` | 父类正查必须走中文 Nominatim(cn) 并查询“松路 10 号”<br>证据：https://nominatim.openstreetmap.org/search?accept-language=zh&addressdetails=1&countrycodes=cn&format=json&q=%E6%9D%BE%E8%B7%AF+10+%E5%8F%B7 |
| `parent.marker` | ✅ pass | `PASS` | 替身标记必须为 N-CN 且回调收到该结果<br>证据：call marker="N-CN" |
| `parent.pickup_written` | ✅ pass | `PASS` | 父类回调只写 pickup_lat/pickup_lon=(31,121) |
| `parent.review_untouched` | ✅ pass | `PASS` | 父类正查不得改动 review_address（保持“旧审核地址”） |
| `parent.callback_scope` | ✅ pass | `PASS` | 回调写列范围：每个回调只允许写其声明拥有的列 |

### audit_inherited — 审核子类 AuditReviewOrder：先继承父类 CN 正查拿 N-CN，再用 (30,120) 走英文 Photon 反查两次

模型：`AuditReviewOrder`；实际发出定位请求 2 次。

类级 `geocoder_options`（实际声明状态，块以 has_*_block 表示）：

```ruby
{
  "geocode": null,
  "reverse_geocode": true,
  "user_address": null,
  "fetched_address": "review_address",
  "latitude": "verify_lat",
  "longitude": "verify_lon",
  "lookup": "photon",
  "language": "en",
  "params": null,
  "has_geocode_block": false,
  "has_reverse_block": true
}
```

| 步骤 | 动作 | 预期供应方/查询 | 实际供应方/方向 | 实际查询 URL / 参数 | 替身标记(匹配) | 回调结果 | 步骤后写列快照 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `audit.geocode` | `geocode` | Nominatim 正查 zh/cn “松路 10 号” → N-CN (31,121) | **无请求** | — | — | — | {"input_address":"松路 10 号","pickup_lat":22,"pickup_lon":113,"review_address":"旧审核地址","verify_lat":30,"verify_lon":120} |
| `audit.reverse_geocode.1` | `reverse_geocode` | Photon 反查 en (30,120) → R-EN / 空保留 | `photon` reverse (Photon) | `https://photon.komoot.io/reverse?lang=en&lat=30&lon=120` | R-EN (matched) | reverse_review_en；n=1；marker=R-EN；name="R-EN"；addr="R-EN, , , "；writes={"review_address":"R-EN"} | {"input_address":"松路 10 号","pickup_lat":22,"pickup_lon":113,"review_address":"R-EN","verify_lat":30,"verify_lon":120} |
| `audit.reverse_geocode.2` | `reverse_geocode` | Photon 反查 en (30,120) → R-EN / 空保留 | `photon` reverse (Photon) | `https://photon.komoot.io/reverse?lang=en&lat=30&lon=120` | EMPTY-AFTER-R-EN (matched) | reverse_review_en；n=0；writes={"review_address":"R-EN"} | {"input_address":"松路 10 号","pickup_lat":22,"pickup_lon":113,"review_address":"R-EN","verify_lat":30,"verify_lon":120} |

最终列快照：`{"input_address":"松路 10 号","pickup_lat":22,"pickup_lon":113,"review_address":"R-EN","verify_lat":30,"verify_lon":120}`

判定：

| 检查 | 结果 | 失败码 | 说明 / 证据 |
| --- | --- | --- | --- |
| `audit.forward_inherited` | ❌ fail | `C1_CHILD_LOST_PARENT_FORWARD_DECLARATION` | 审核子类先正查：必须继承父类声明，发出中文 Nominatim(cn) 查询并拿到 N-CN<br>证据：AuditReviewOrder 实际 options={geocode: nil, reverse_geocode: true, user_address: nil, fetched_address: :review_address, latitude: :verify_lat, longitude: :verify_lon, lookup: :photon, language: "en", params: nil, has_geocode_block: false, has_reverse_block: true} \|\| StorePickupOrder options={geocode: true, reverse_geocode: nil, user_address: :input_address, fetched_address: nil, latitude: :pickup_lat, longitude: :pickup_lon, lookup: :nominatim, language: "zh", params: {countrycodes: "cn"}, has_geocode_block: true, has_reverse_block: false} \|\| 该步骤调用数=0；子类自有 options 缺少 :geocode/:user_address=true，父类存在=true |
| `audit.reverse_route_1` | ✅ pass | `PASS` | 第 1 次反查必须向英文 Photon 发送 (30,120)（不得使用揽收列坐标）<br>证据：https://photon.komoot.io/reverse?lang=en&lat=30&lon=120 \|  \| 反查前揽收快照={pickup_lat: 22, pickup_lon: 113} |
| `audit.reverse_marker_1` | ✅ pass | `PASS` | 第 1 次反查替身标记应为 R-EN<br>证据：callback event={direction: :reverse_review_en, result_count: 1, marker: "R-EN", first_name: "R-EN", first_latitude: 30.0, first_longitude: 120.0, first_address: "R-EN, , , ", writes: {review_address: "R-EN"}} |
| `audit.reverse_route_2` | ✅ pass | `PASS` | 第 2 次反查必须向英文 Photon 发送 (30,120)（不得使用揽收列坐标）<br>证据：https://photon.komoot.io/reverse?lang=en&lat=30&lon=120 \|  \| 反查前揽收快照={pickup_lat: 22, pickup_lon: 113} |
| `audit.reverse_marker_2` | ✅ pass | `PASS` | 第 2 次反查替身标记应为 EMPTY-AFTER-R-EN<br>证据：callback event={direction: :reverse_review_en, result_count: 0, marker: nil, first_name: nil, first_latitude: nil, first_longitude: nil, first_address: nil, writes: {review_address: "R-EN"}} |
| `audit.first_reverse_writes_r_en` | ✅ pass | `PASS` | 首次反查回调只写 review_address=R-EN<br>证据：first event={direction: :reverse_review_en, result_count: 1, marker: "R-EN", first_name: "R-EN", first_latitude: 30.0, first_longitude: 120.0, first_address: "R-EN, , , ", writes: {review_address: "R-EN"}} |
| `audit.empty_second_keeps_r_en` | ✅ pass | `PASS` | 第二次反查替身回空时，回调不得清空 review_address，必须保留 R-EN<br>证据：second event={direction: :reverse_review_en, result_count: 0, marker: nil, first_name: nil, first_latitude: nil, first_longitude: nil, first_address: nil, writes: {review_address: "R-EN"}} |
| `audit.pickup_columns_final` | ❌ fail | `C1_CHILD_LOST_PARENT_FORWARD_DECLARATION` | 揽收两列全程保留正查结果 (31,121)，反查不得改写<br>证据：揽收两列最终值 pickup_lat: expected 31.0, actual 22; 揽收两列最终值 pickup_lon: expected 121.0, actual 113 |
| `audit.verify_columns_untouched` | ✅ pass | `PASS` | 人工确认坐标 verify_lat/verify_lon 保持 (30,120) |
| `audit.reverse_callback_scope` | ✅ pass | `PASS` | 回调写列范围：每个回调只允许写其声明拥有的列 |

> **根因 `C1_CHILD_LOST_PARENT_FORWARD_DECLARATION`**：审核子类只声明反查后，子类自己的 geocoder_options 只剩反查键，父类正查声明在子类层面丢失，audit.geocode 成为空操作。  
> AuditReviewOrder.geocoder_options 不含 :geocode/:user_address；正查步骤 0 次请求。

### sibling_japan — 兄弟子类 JapanPickupOrder：重新声明完整正查，日文 Nominatim(countrycodes=jp) 回 (35,139)/N-JP

模型：`JapanPickupOrder`；实际发出定位请求 1 次。

类级 `geocoder_options`（实际声明状态，块以 has_*_block 表示）：

```ruby
{
  "geocode": true,
  "reverse_geocode": null,
  "user_address": "input_address",
  "fetched_address": null,
  "latitude": "pickup_lat",
  "longitude": "pickup_lon",
  "lookup": "nominatim",
  "language": "ja",
  "params": {
    "countrycodes": "jp"
  },
  "has_geocode_block": true,
  "has_reverse_block": false
}
```

| 步骤 | 动作 | 预期供应方/查询 | 实际供应方/方向 | 实际查询 URL / 参数 | 替身标记(匹配) | 回调结果 | 步骤后写列快照 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `sibling.geocode` | `geocode` | Nominatim 正查 ja/jp “松路 10 号” → N-JP (35,139) | `nominatim` forward (Nominatim) | `https://nominatim.openstreetmap.org/search?accept-language=ja&addressdetails=1&countrycodes=jp&format=json&q=%E6%9D%BE%E8%B7%AF+10+%E5%8F%B7` | N-JP (matched) | forward_pickup_jp；n=1；marker=N-JP；addr="松路 10 号, 東京都, 日本"；writes={"pickup_lat":35.0,"pickup_lon":139.0} | {"input_address":"松路 10 号","pickup_lat":35.0,"pickup_lon":139.0,"review_address":"旧审核地址"} |

最终列快照：`{"input_address":"松路 10 号","pickup_lat":35.0,"pickup_lon":139.0,"review_address":"旧审核地址","verify_lat":null,"verify_lon":null}`

判定：

| 检查 | 结果 | 失败码 | 说明 / 证据 |
| --- | --- | --- | --- |
| `sibling.jp_route` | ✅ pass | `PASS` | 兄弟子类重声明的正查必须走日文 Nominatim(countrycodes=jp) 查询同一文本<br>证据：https://nominatim.openstreetmap.org/search?accept-language=ja&addressdetails=1&countrycodes=jp&format=json&q=%E6%9D%BE%E8%B7%AF+10+%E5%8F%B7 |
| `sibling.marker` | ✅ pass | `PASS` | 兄弟子类替身标记必须为 N-JP |
| `sibling.pickup_written` | ✅ pass | `PASS` | 兄弟子类回调写 pickup_lat/pickup_lon=(35,139) |
| `sibling.review_untouched` | ✅ pass | `PASS` | 兄弟子类正查不得改动 review_address |
| `sibling.parent_declaration_independent` | ✅ pass | `PASS` | 跑完兄弟子类后，父类声明仍是 Nominatim/zh/cn + pickup 列（未被 JP 声明改写）<br>证据：StorePickupOrder options={geocode: true, reverse_geocode: nil, user_address: :input_address, fetched_address: nil, latitude: :pickup_lat, longitude: :pickup_lon, lookup: :nominatim, language: "zh", params: {countrycodes: "cn"}, has_geocode_block: true, has_reverse_block: false} |
| `sibling.callback_scope` | ✅ pass | `PASS` | 回调写列范围：每个回调只允许写其声明拥有的列 |

### recheck_parent_cn — 复查：新建父类实例再正查一次，供应方/路由仍为 Nominatim zh/cn

模型：`StorePickupOrder`；实际发出定位请求 1 次。

类级 `geocoder_options`（实际声明状态，块以 has_*_block 表示）：

```ruby
{
  "geocode": true,
  "reverse_geocode": null,
  "user_address": "input_address",
  "fetched_address": null,
  "latitude": "pickup_lat",
  "longitude": "pickup_lon",
  "lookup": "nominatim",
  "language": "zh",
  "params": {
    "countrycodes": "cn"
  },
  "has_geocode_block": true,
  "has_reverse_block": false
}
```

| 步骤 | 动作 | 预期供应方/查询 | 实际供应方/方向 | 实际查询 URL / 参数 | 替身标记(匹配) | 回调结果 | 步骤后写列快照 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `recheck_parent.geocode` | `geocode` | Nominatim 正查 zh/cn “松路 10 号” → N-CN (31,121) | `nominatim` forward (Nominatim) | `https://nominatim.openstreetmap.org/search?accept-language=zh&addressdetails=1&countrycodes=cn&format=json&q=%E6%9D%BE%E8%B7%AF+10+%E5%8F%B7` | N-CN (matched) | forward_pickup_cn；n=1；marker=N-CN；addr="松路 10 号, 上海市, 中国"；writes={"pickup_lat":31.0,"pickup_lon":121.0} | {"input_address":"松路 10 号","pickup_lat":31.0,"pickup_lon":121.0,"review_address":"旧审核地址"} |

最终列快照：`{"input_address":"松路 10 号","pickup_lat":31.0,"pickup_lon":121.0,"review_address":"旧审核地址","verify_lat":null,"verify_lon":null}`

判定：

| 检查 | 结果 | 失败码 | 说明 / 证据 |
| --- | --- | --- | --- |
| `independence.recheck_parent_route` | ✅ pass | `PASS` | 复查父类：新实例正查仍走 N-CN 路由并写 (31,121)<br>证据：https://nominatim.openstreetmap.org/search?accept-language=zh&addressdetails=1&countrycodes=cn&format=json&q=%E6%9D%BE%E8%B7%AF+10+%E5%8F%B7 |

### recheck_audit_reverse — 复查：新建审核实例只反查一次，仍把 (30,120) 送给英文 Photon 并写 R-EN

模型：`AuditReviewOrder`；实际发出定位请求 1 次。

类级 `geocoder_options`（实际声明状态，块以 has_*_block 表示）：

```ruby
{
  "geocode": null,
  "reverse_geocode": true,
  "user_address": null,
  "fetched_address": "review_address",
  "latitude": "verify_lat",
  "longitude": "verify_lon",
  "lookup": "photon",
  "language": "en",
  "params": null,
  "has_geocode_block": false,
  "has_reverse_block": true
}
```

| 步骤 | 动作 | 预期供应方/查询 | 实际供应方/方向 | 实际查询 URL / 参数 | 替身标记(匹配) | 回调结果 | 步骤后写列快照 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `recheck_audit.reverse_geocode` | `reverse_geocode` | Photon 反查 en (30,120) → R-EN / 空保留 | `photon` reverse (Photon) | `https://photon.komoot.io/reverse?lang=en&lat=30&lon=120` | R-EN (matched) | reverse_review_en；n=1；marker=R-EN；name="R-EN"；addr="R-EN, , , "；writes={"review_address":"R-EN"} | {"input_address":"松路 10 号","pickup_lat":22,"pickup_lon":113,"review_address":"R-EN","verify_lat":30,"verify_lon":120} |

最终列快照：`{"input_address":"松路 10 号","pickup_lat":22,"pickup_lon":113,"review_address":"R-EN","verify_lat":30,"verify_lon":120}`

判定：

| 检查 | 结果 | 失败码 | 说明 / 证据 |
| --- | --- | --- | --- |
| `independence.recheck_audit_route` | ✅ pass | `PASS` | 复查审核子类：新实例反查仍走 Photon/en (30,120) 且回调写 R-EN<br>证据：https://photon.komoot.io/reverse?lang=en&lat=30&lon=120 |
| `independence.recheck_audit_address` | ✅ pass | `PASS` | 复查审核反查写入 review_address=R-EN |

### twin_forward_first — 双向声明 A：先 geocoded_by(CN) 后 reverse_geocoded_by(EN)

模型：`BidirectionalForwardFirstOrder`；实际发出定位请求 3 次。

类级 `geocoder_options`（实际声明状态，块以 has_*_block 表示）：

```ruby
{
  "geocode": true,
  "reverse_geocode": true,
  "user_address": "input_address",
  "fetched_address": "review_address",
  "latitude": "verify_lat",
  "longitude": "verify_lon",
  "lookup": "photon",
  "language": "en",
  "params": null,
  "has_geocode_block": true,
  "has_reverse_block": true
}
```

| 步骤 | 动作 | 预期供应方/查询 | 实际供应方/方向 | 实际查询 URL / 参数 | 替身标记(匹配) | 回调结果 | 步骤后写列快照 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `twin_bf.geocode.1` | `geocode` | Nominatim 正查 zh/cn “松路 10 号” → N-CN (31,121) | `photon` forward (Photon) | `https://photon.komoot.io/api?lang=en&q=%E6%9D%BE%E8%B7%AF+10+%E5%8F%B7` | UNMATCHED-PHOTON-FORWARD-en-松路 10 号 (UNMATCHED) | forward_pickup_cn；n=0；writes={"pickup_lat":22,"pickup_lon":113} | {"input_address":"松路 10 号","pickup_lat":22,"pickup_lon":113,"review_address":"旧审核地址","verify_lat":30,"verify_lon":120} |
| `twin_bf.reverse_geocode.2` | `reverse_geocode` | Photon 反查 en (30,120) → R-EN / 空保留 | `photon` reverse (Photon) | `https://photon.komoot.io/reverse?lang=en&lat=30&lon=120` | R-EN (matched) | reverse_review_en；n=1；marker=R-EN；name="R-EN"；addr="R-EN, , , "；writes={"review_address":"R-EN"} | {"input_address":"松路 10 号","pickup_lat":22,"pickup_lon":113,"review_address":"R-EN","verify_lat":30,"verify_lon":120} |
| `twin_bf.reverse_geocode.3` | `reverse_geocode` | Photon 反查 en (30,120) → R-EN / 空保留 | `photon` reverse (Photon) | `https://photon.komoot.io/reverse?lang=en&lat=30&lon=120` | EMPTY-AFTER-R-EN (matched) | reverse_review_en；n=0；writes={"review_address":"R-EN"} | {"input_address":"松路 10 号","pickup_lat":22,"pickup_lon":113,"review_address":"R-EN","verify_lat":30,"verify_lon":120} |

最终列快照：`{"input_address":"松路 10 号","pickup_lat":22,"pickup_lon":113,"review_address":"R-EN","verify_lat":30,"verify_lon":120}`

判定：

| 检查 | 结果 | 失败码 | 说明 / 证据 |
| --- | --- | --- | --- |
| `twin_forward_first.step1_route` | ❌ fail | `C2_DECLARATIONS_SHARE_ONE_ROUTE` | 双向声明 A：先 geocoded_by(CN) 后 reverse_geocoded_by(EN) 第 1 步（geocode）应符合规范轨迹<br>证据：https://photon.komoot.io/api?lang=en&q=%E6%9D%BE%E8%B7%AF+10+%E5%8F%B7 \| provider :photon != expected :nominatim; param accept-language=nil != expected "zh"; param countrycodes=nil != expected "cn" |
| `twin_forward_first.step2_route` | ✅ pass | `PASS` | 双向声明 A：先 geocoded_by(CN) 后 reverse_geocoded_by(EN) 第 2 步（reverse_geocode）应符合规范轨迹<br>证据：https://photon.komoot.io/reverse?lang=en&lat=30&lon=120 |
| `twin_forward_first.step3_route` | ✅ pass | `PASS` | 双向声明 A：先 geocoded_by(CN) 后 reverse_geocoded_by(EN) 第 3 步（reverse_geocode）应符合规范轨迹<br>证据：https://photon.komoot.io/reverse?lang=en&lat=30&lon=120 |
| `twin_forward_first.final_snapshot` | ❌ fail | `C2_DECLARATIONS_SHARE_ONE_ROUTE` | 双向声明 A：先 geocoded_by(CN) 后 reverse_geocoded_by(EN) 最终列状态必须等于规范审核轨迹<br>证据：pickup_lat: expected 31.0, actual 22; pickup_lon: expected 121.0, actual 113 |

### twin_reverse_first — 双向声明 B：声明顺序为先反查(EN)后正查(CN)；运行次序与 A 相同（先正查再反查两次）

模型：`BidirectionalReverseFirstOrder`；实际发出定位请求 3 次。

类级 `geocoder_options`（实际声明状态，块以 has_*_block 表示）：

```ruby
{
  "geocode": true,
  "reverse_geocode": true,
  "user_address": "input_address",
  "fetched_address": "review_address",
  "latitude": "pickup_lat",
  "longitude": "pickup_lon",
  "lookup": "nominatim",
  "language": "zh",
  "params": {
    "countrycodes": "cn"
  },
  "has_geocode_block": true,
  "has_reverse_block": true
}
```

| 步骤 | 动作 | 预期供应方/查询 | 实际供应方/方向 | 实际查询 URL / 参数 | 替身标记(匹配) | 回调结果 | 步骤后写列快照 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `twin_br.geocode.1` | `geocode` | Nominatim 正查 zh/cn “松路 10 号” → N-CN (31,121) | `nominatim` forward (Nominatim) | `https://nominatim.openstreetmap.org/search?accept-language=zh&addressdetails=1&countrycodes=cn&format=json&q=%E6%9D%BE%E8%B7%AF+10+%E5%8F%B7` | N-CN (matched) | forward_pickup_cn；n=1；marker=N-CN；addr="松路 10 号, 上海市, 中国"；writes={"pickup_lat":31.0,"pickup_lon":121.0} | {"input_address":"松路 10 号","pickup_lat":31.0,"pickup_lon":121.0,"review_address":"旧审核地址","verify_lat":30,"verify_lon":120} |
| `twin_br.reverse_geocode.2` | `reverse_geocode` | Photon 反查 en (30,120) → R-EN / 空保留 | `nominatim` reverse (Nominatim) | `https://nominatim.openstreetmap.org/reverse?accept-language=zh&addressdetails=1&countrycodes=cn&format=json&lat=31.0&lon=121.0` | UNMATCHED-NOMINATIM-REVERSE-31.0,121.0 (UNMATCHED) | reverse_review_en；n=1；writes={"review_address":"旧审核地址"} | {"input_address":"松路 10 号","pickup_lat":31.0,"pickup_lon":121.0,"review_address":"旧审核地址","verify_lat":30,"verify_lon":120} |
| `twin_br.reverse_geocode.3` | `reverse_geocode` | Photon 反查 en (30,120) → R-EN / 空保留 | `nominatim` reverse (Nominatim) | `https://nominatim.openstreetmap.org/reverse?accept-language=zh&addressdetails=1&countrycodes=cn&format=json&lat=31.0&lon=121.0` | UNMATCHED-NOMINATIM-REVERSE-31.0,121.0 (UNMATCHED) | reverse_review_en；n=1；writes={"review_address":"旧审核地址"} | {"input_address":"松路 10 号","pickup_lat":31.0,"pickup_lon":121.0,"review_address":"旧审核地址","verify_lat":30,"verify_lon":120} |

最终列快照：`{"input_address":"松路 10 号","pickup_lat":31.0,"pickup_lon":121.0,"review_address":"旧审核地址","verify_lat":30,"verify_lon":120}`

判定：

| 检查 | 结果 | 失败码 | 说明 / 证据 |
| --- | --- | --- | --- |
| `twin_reverse_first.step1_route` | ✅ pass | `PASS` | 双向声明 B：声明顺序为先反查(EN)后正查(CN)；运行次序与 A 相同（先正查再反查两次） 第 1 步（geocode）应符合规范轨迹<br>证据：https://nominatim.openstreetmap.org/search?accept-language=zh&addressdetails=1&countrycodes=cn&format=json&q=%E6%9D%BE%E8%B7%AF+10+%E5%8F%B7 |
| `twin_reverse_first.step2_route` | ❌ fail | `C3_REVERSE_READS_JUST_WRITTEN_PICKUP_COORDS` | 双向声明 B：声明顺序为先反查(EN)后正查(CN)；运行次序与 A 相同（先正查再反查两次） 第 2 步（reverse_geocode）应符合规范轨迹<br>证据：https://nominatim.openstreetmap.org/reverse?accept-language=zh&addressdetails=1&countrycodes=cn&format=json&lat=31.0&lon=121.0 \| provider :nominatim != expected :photon; param lang=nil != expected "en"; reverse coords [31.0, 121.0] != expected [30.0, 120.0] |
| `twin_reverse_first.step3_route` | ❌ fail | `C3_REVERSE_READS_JUST_WRITTEN_PICKUP_COORDS` | 双向声明 B：声明顺序为先反查(EN)后正查(CN)；运行次序与 A 相同（先正查再反查两次） 第 3 步（reverse_geocode）应符合规范轨迹<br>证据：https://nominatim.openstreetmap.org/reverse?accept-language=zh&addressdetails=1&countrycodes=cn&format=json&lat=31.0&lon=121.0 \| provider :nominatim != expected :photon; param lang=nil != expected "en"; reverse coords [31.0, 121.0] != expected [30.0, 120.0] |
| `twin_reverse_first.final_snapshot` | ❌ fail | `C3_REVERSE_READS_JUST_WRITTEN_PICKUP_COORDS` | 双向声明 B：声明顺序为先反查(EN)后正查(CN)；运行次序与 A 相同（先正查再反查两次） 最终列状态必须等于规范审核轨迹<br>证据：review_address: expected "R-EN", actual "旧审核地址" |

## 独立性与类级隔离判定（兄弟子类跑完后复查父类/审核子类）

| 检查 | 结果 | 失败码 | 说明 / 证据 |
| --- | --- | --- | --- |
| `independence.parent_instance_untouched_by_sibling` | ✅ pass | `PASS` | 兄弟子类运行不得改写已完成的父类订单实例（供应方/地址/坐标独立）<br>证据：before={input_address: "松路 10 号", pickup_lat: 31.0, pickup_lon: 121.0, review_address: "旧审核地址", verify_lat: nil, verify_lon: nil} after={input_address: "松路 10 号", pickup_lat: 31.0, pickup_lon: 121.0, review_address: "旧审核地址", verify_lat: nil, verify_lon: nil} |
| `independence.audit_instance_untouched_by_sibling` | ✅ pass | `PASS` | 兄弟子类运行不得改写已完成的审核订单实例<br>证据：before={input_address: "松路 10 号", pickup_lat: 22, pickup_lon: 113, review_address: "R-EN", verify_lat: 30, verify_lon: 120} after={input_address: "松路 10 号", pickup_lat: 22, pickup_lon: 113, review_address: "R-EN", verify_lat: 30, verify_lon: 120} |
| `independence.parent_options_stable` | ✅ pass | `PASS` | 父类类级声明在全部场景运行后保持 CN/zh/cn/pickup 列<br>证据：before={geocode: true, reverse_geocode: nil, user_address: :input_address, fetched_address: nil, latitude: :pickup_lat, longitude: :pickup_lon, lookup: :nominatim, language: "zh", params: {countrycodes: "cn"}, has_geocode_block: true, has_reverse_block: false} now={geocode: true, reverse_geocode: nil, user_address: :input_address, fetched_address: nil, latitude: :pickup_lat, longitude: :pickup_lon, lookup: :nominatim, language: "zh", params: {countrycodes: "cn"}, has_geocode_block: true, has_reverse_block: false} |
| `independence.audit_options_stable` | ✅ pass | `PASS` | 审核子类类级声明在全部场景运行后保持 Photon/en/verify 列<br>证据：before={geocode: nil, reverse_geocode: true, user_address: nil, fetched_address: :review_address, latitude: :verify_lat, longitude: :verify_lon, lookup: :photon, language: "en", params: nil, has_geocode_block: false, has_reverse_block: true} now={geocode: nil, reverse_geocode: true, user_address: nil, fetched_address: :review_address, latitude: :verify_lat, longitude: :verify_lon, lookup: :photon, language: "en", params: nil, has_geocode_block: false, has_reverse_block: true} |
| `independence.japan_options_distinct` | ✅ pass | `PASS` | 兄弟子类类级声明与父类相互独立（JP/ja/jp，且不共享选项哈希对象） |

## 双向声明顺序对照（先正查 vs 先反查，两份应给相同轨迹）

| 检查 | 结果 | 失败码 | 说明 / 证据 |
| --- | --- | --- | --- |
| `twin.declaration_order_equivalent` | ❌ fail | `TWIN_TRACE_DIVERGENCE` | 先正查/先反查两份同类双向声明必须给出相同查询轨迹（供应方、方向、参数、查询/坐标）<br>证据：forward_first=[[:photon, :forward, {"lang" => "en"}, "松路 10 号"], [:photon, :reverse, {"lang" => "en"}, [30.0, 120.0]], [:photon, :reverse, {"lang" => "en"}, [30.0, 120.0]]] ; reverse_first=[[:nominatim, :forward, {"accept-language" => "zh", "countrycodes" => "cn"}, "松路 10 号"], [:nominatim, :reverse, {"accept-language" => "zh", "countrycodes" => "cn"}, [31.0, 121.0]], [:nominatim, :reverse, {"accept-language" => "zh", "countrycodes" => "cn"}, [31.0, 121.0]]] |

> **根因 `C2_DECLARATIONS_SHARE_ONE_ROUTE`**：双向声明 A：先 geocoded_by(CN) 后 reverse_geocoded_by(EN) 第 1 步（geocode）应符合规范轨迹  
> https://photon.komoot.io/api?lang=en&q=%E6%9D%BE%E8%B7%AF+10+%E5%8F%B7 | provider :photon != expected :nominatim; param accept-language=nil != expected "zh"; param countrycodes=nil != expected "cn"

> **根因 `C3_REVERSE_READS_JUST_WRITTEN_PICKUP_COORDS`**：双向声明 B：声明顺序为先反查(EN)后正查(CN)；运行次序与 A 相同（先正查再反查两次） 第 2 步（reverse_geocode）应符合规范轨迹  
> https://nominatim.openstreetmap.org/reverse?accept-language=zh&addressdetails=1&countrycodes=cn&format=json&lat=31.0&lon=121.0 | provider :nominatim != expected :photon; param lang=nil != expected "en"; reverse coords [31.0, 121.0] != expected [30.0, 120.0]

> **根因 `TWIN_TRACE_DIVERGENCE`**：两份双向声明因声明顺序不同而产生不同轨迹：冻结版本的共享 options 哈希让后声明方向覆盖先声明方向。  
> BF=[[:photon, :forward, {"lang" => "en"}, "松路 10 号"], [:photon, :reverse, {"lang" => "en"}, [30.0, 120.0]], [:photon, :reverse, {"lang" => "en"}, [30.0, 120.0]]] BR=[[:nominatim, :forward, {"accept-language" => "zh", "countrycodes" => "cn"}, "松路 10 号"], [:nominatim, :reverse, {"accept-language" => "zh", "countrycodes" => "cn"}, [31.0, 121.0]], [:nominatim, :reverse, {"accept-language" => "zh", "countrycodes" => "cn"}, [31.0, 121.0]]]

> **根因 `C2_DECLARATIONS_SHARE_ONE_ROUTE`**：先正查的双向类：正查步骤被后声明的反查路由覆盖（实际走 Photon/en），两份声明仍在同一 options 哈希中共用路由。  
> BF 正查实际 URL=https://photon.komoot.io/api?lang=en&q=%E6%9D%BE%E8%B7%AF+10+%E5%8F%B7；options={geocode: true, reverse_geocode: true, user_address: :input_address, fetched_address: :review_address, latitude: :verify_lat, longitude: :verify_lon, lookup: :photon, language: "en", params: nil, has_geocode_block: true, has_reverse_block: true}

> **根因 `C3_REVERSE_READS_JUST_WRITTEN_PICKUP_COORDS`**：先反查的双向类：后声明的正查覆盖了共享 options 的坐标列绑定与路由，反查读到了正查回调刚写入的 pickup 坐标。  
> BR 反查1 实际 URL=https://nominatim.openstreetmap.org/reverse?accept-language=zh&addressdetails=1&countrycodes=cn&format=json&lat=31.0&lon=121.0；反查前 pickup={pickup_lat: 31.0, pickup_lon: 121.0}；verify=(30,120)；options={geocode: true, reverse_geocode: true, user_address: :input_address, fetched_address: :review_address, latitude: :pickup_lat, longitude: :pickup_lon, lookup: :nominatim, language: "zh", params: {countrycodes: "cn"}, has_geocode_block: true, has_reverse_block: true}

> **根因 `C3_REVERSE_READS_JUST_WRITTEN_PICKUP_COORDS`**：先反查的双向类：后声明的正查覆盖了共享 options 的坐标列绑定与路由，反查读到了正查回调刚写入的 pickup 坐标。  
> BR 反查2 实际 URL=https://nominatim.openstreetmap.org/reverse?accept-language=zh&addressdetails=1&countrycodes=cn&format=json&lat=31.0&lon=121.0；反查前 pickup={pickup_lat: 31.0, pickup_lon: 121.0}；verify=(30,120)；options={geocode: true, reverse_geocode: true, user_address: :input_address, fetched_address: :review_address, latitude: :pickup_lat, longitude: :pickup_lon, lookup: :nominatim, language: "zh", params: {countrycodes: "cn"}, has_geocode_block: true, has_reverse_block: true}

## 三类失败的区分能力（分类器自检）

用三份手工构造的“坏轨迹”分别喂给同一个分类器，确认每种缺陷得到互不混淆的稳定代码：

| 探针 | 期望代码 | 分类器实际给出的失败码 | 结果 |
| --- | --- | --- | --- |
| C1 子类丢失父类声明 | `C1_CHILD_LOST_PARENT_FORWARD_DECLARATION` | `C1_CHILD_LOST_PARENT_FORWARD_DECLARATION` | ✅ 正确区分 |
| C2 声明共用路由（正查被反查参数覆盖） | `C2_DECLARATIONS_SHARE_ONE_ROUTE` | `C2_DECLARATIONS_SHARE_ONE_ROUTE` | ✅ 正确区分 |
| C3 反查误读刚写入的揽收坐标 | `C3_REVERSE_READS_JUST_WRITTEN_PICKUP_COORDS` | `C3_REVERSE_READS_JUST_WRITTEN_PICKUP_COORDS` | ✅ 正确区分 |

## 冻结版本已通过项（实际对照保留）

- **parent_forward**
  - `parent.route` — 父类正查必须走中文 Nominatim(cn) 并查询“松路 10 号”
  - `parent.marker` — 替身标记必须为 N-CN 且回调收到该结果
  - `parent.pickup_written` — 父类回调只写 pickup_lat/pickup_lon=(31,121)
  - `parent.review_untouched` — 父类正查不得改动 review_address（保持“旧审核地址”）
  - `parent.callback_scope` — 回调写列范围：每个回调只允许写其声明拥有的列
- **audit_inherited**
  - `audit.reverse_route_1` — 第 1 次反查必须向英文 Photon 发送 (30,120)（不得使用揽收列坐标）
  - `audit.reverse_marker_1` — 第 1 次反查替身标记应为 R-EN
  - `audit.reverse_route_2` — 第 2 次反查必须向英文 Photon 发送 (30,120)（不得使用揽收列坐标）
  - `audit.reverse_marker_2` — 第 2 次反查替身标记应为 EMPTY-AFTER-R-EN
  - `audit.first_reverse_writes_r_en` — 首次反查回调只写 review_address=R-EN
  - `audit.empty_second_keeps_r_en` — 第二次反查替身回空时，回调不得清空 review_address，必须保留 R-EN
  - `audit.verify_columns_untouched` — 人工确认坐标 verify_lat/verify_lon 保持 (30,120)
  - `audit.reverse_callback_scope` — 回调写列范围：每个回调只允许写其声明拥有的列
- **sibling_japan**
  - `sibling.jp_route` — 兄弟子类重声明的正查必须走日文 Nominatim(countrycodes=jp) 查询同一文本
  - `sibling.marker` — 兄弟子类替身标记必须为 N-JP
  - `sibling.pickup_written` — 兄弟子类回调写 pickup_lat/pickup_lon=(35,139)
  - `sibling.review_untouched` — 兄弟子类正查不得改动 review_address
  - `sibling.parent_declaration_independent` — 跑完兄弟子类后，父类声明仍是 Nominatim/zh/cn + pickup 列（未被 JP 声明改写）
  - `sibling.callback_scope` — 回调写列范围：每个回调只允许写其声明拥有的列
- **independence**
  - `independence.parent_instance_untouched_by_sibling` — 兄弟子类运行不得改写已完成的父类订单实例（供应方/地址/坐标独立）
  - `independence.audit_instance_untouched_by_sibling` — 兄弟子类运行不得改写已完成的审核订单实例
  - `independence.parent_options_stable` — 父类类级声明在全部场景运行后保持 CN/zh/cn/pickup 列
  - `independence.audit_options_stable` — 审核子类类级声明在全部场景运行后保持 Photon/en/verify 列
  - `independence.japan_options_distinct` — 兄弟子类类级声明与父类相互独立（JP/ja/jp，且不共享选项哈希对象）
- **recheck_parent_cn**
  - `independence.recheck_parent_route` — 复查父类：新实例正查仍走 N-CN 路由并写 (31,121)
- **recheck_audit_reverse**
  - `independence.recheck_audit_route` — 复查审核子类：新实例反查仍走 Photon/en (30,120) 且回调写 R-EN
  - `independence.recheck_audit_address` — 复查审核反查写入 review_address=R-EN
- **twin_forward_first**
  - `twin_forward_first.step2_route` — 双向声明 A：先 geocoded_by(CN) 后 reverse_geocoded_by(EN) 第 2 步（reverse_geocode）应符合规范轨迹
  - `twin_forward_first.step3_route` — 双向声明 A：先 geocoded_by(CN) 后 reverse_geocoded_by(EN) 第 3 步（reverse_geocode）应符合规范轨迹
- **twin_reverse_first**
  - `twin_reverse_first.step1_route` — 双向声明 B：声明顺序为先反查(EN)后正查(CN)；运行次序与 A 相同（先正查再反查两次） 第 1 步（geocode）应符合规范轨迹

## 复跑与升级门禁

```bash
# 离线复跑（使用仓库锁定的 .gsb bundle；不访问网络）
BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby regression/run_regression.rb

# 经典 Test::Unit 回归（失败断言携带 C1/C2/C3 代码）
BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby regression/regression_test.rb

# 升级后门禁：任一规范检查失败则以非零状态退出
BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby regression/run_regression.rb --strict
```

本报告由 `regression/lib/suite.rb` 针对当前工作区的 Geocoder 快照生成；
完整逐次请求/回调/写列数据见同目录 `trace.json`。
