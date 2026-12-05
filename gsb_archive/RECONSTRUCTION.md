# GSB1109-PERSONAL-60099 归档回包重定向核对报告（离线重建）

- 任务：对照归档保存的多台 Ruby HTTP 接收端合成回包与当时真正跟过的重定向，找回每份日报实际提到的正文；不以 URL 外形相同签单。
- 约束：全部使用本仓库内的本机合成回包；重放只经过 `GSBArchive::OfflineTransport` 内存替身与仓库自带的 `HTTP::Redirector` / `HTTP::Request`，**不请求任何主机**（`*.invalid` 仅为合成标识）。
- 库行为来源：`lib/http/redirector.rb`（策略、方法降级、strict 拦截、跳数/环检测）与 `lib/http/request.rb` 的 `Request#redirect`（`@uri.join(uri)`，即 `HTTP::URI#join` → 标准库 `URI.join` 的 RFC 3986 合并）。
- 初始工作台设置：`strict=true`、`max_hops=5`（即 `HTTP::Redirector.new` 的库默认值）。

## 一、结论速览（日报 → 实际正文）

| 日报 | 登记 URL | 判定 | 归属请求 | 终点捕获 | 实际最终 URI | 正文 SHA-256（前 16） |
| --- | --- | --- | --- | --- | --- | --- |
| RIBO-01 《2026-12-01 总站日报》 | `https://source.invalid/pack` | 签定 ATTRIBUTED | REQ-ROOT-01 | CAP-ROOT-03 | https://source.invalid/pack | b6bbc9c20bc20329 |
| RIBO-02 《2026-12-02 冷站日报》 | `pack` | 签定 ATTRIBUTED | REQ-COLD-01 | CAP-COLD-02 | https://source.invalid/cold/pack | a5d38c7cb9d6403b |
| RIBO-03 《2026-12-03 总站补采日报》 | `pack` | 签定 ATTRIBUTED | REQ-ROOT-01 | CAP-ROOT-03 | https://source.invalid/pack | b6bbc9c20bc20329 |
| RIBO-04 《2026-12-04 合订草稿（未签）》 | `pack` | 多完整匹配·不直接猜 AMBIGUOUS | —（挂起） | — | — | — |

关键事实（均由库代码实际跑出，非手工推算）：

- 主样本 `REQ-ROOT-01`：合成 `POST https://source.invalid/inbox/start` → 捕获 `CAP-ROOT-01` 为 **303 / `Location: start`**；303 把 POST 改为 **GET**，而 `start` 以当前请求 URI `https://source.invalid/inbox/start` 为基址合并后仍是 **`https://source.invalid/inbox/start`**——第二次请求是对同一绝对地址的 **GET**，不是重放 POST。
- 该 GET 由 `CAP-ROOT-02` 应答 **302 / `Location: ../pack`**；以 `https://source.invalid/inbox/start` 为基址，`Request#redirect` 解析到 **`https://source.invalid/pack`**，`CAP-ROOT-03` 返回 ROOT 正文。
- 独立采集 `REQ-COLD-01`：`GET https://source.invalid/cold/inbox/start` 收到同形 **302 / `../pack`**（`CAP-COLD-01`），基址不同，库解析到 **`https://source.invalid/cold/pack`**（`CAP-COLD-02`，COLD 正文）。两份曾只登记为 `pack` 的最终副本由此被实际请求链区分。
- 反事实实验 A（第一跳 303→302，`strict=true`）：`HTTP::Redirector` 对 POST + 302 抛出 `HTTP::StateError`，**题述那个 GET 本次不发**，替身调用记录只有初始 POST。
- 反事实实验 B（同变体，`strict=false` 重放）：策略把 POST 降级为 GET 并继续，完整走完 `GET /inbox/start → 302 ../pack → GET /pack`，回到 ROOT 正文。
- `RIBO-02`（冷站日报，签摘要=COLD）与 `RIBO-03`（总站补采日报，签摘要=ROOT）登记 URL 都是裸 `pack`；URL-only 的互换猜配（RIBO-02→ROOT、RIBO-03→COLD）被两份报告的已签摘要与签单校验排除。
- `RIBO-04` 无已签摘要，在允许归属表内存在三条完整匹配且落到三份不同正文；本报告只并列给出三份前后动作，判定挂起，不直接签。

## 二、初始 strict 与跳数设置

| 项 | 值 | 来源 |
| --- | --- | --- |
| 重建主回放 strict | `true` | 工单初始设置 = 库默认 `HTTP::Redirector.new(strict: true)` |
| 重建主回放 max_hops | `5` | 库默认 `max_hops: 5`（`Integer(max_hops)`） |
| 实验 A（303→302）strict | `true` | 题面“strict 模式本次不发那个 GET” |
| 实验 B（303→302）strict | `false` | 题面“允许跟随的非 strict 实验重放才会跟进” |
| 重定向状态码集合 | `[300, 301, 302, 303, 307, 308]` | `HTTP::Redirector::REDIRECT_CODES` |
| strict 敏感码 | `[300, 301, 302]` | `HTTP::Redirector::STRICT_SENSITIVE_CODES`（300/301/302） |
| strict 不安全方法 | `[PUT, DELETE, POST]` | `HTTP::Redirector::UNSAFE_VERBS`（PUT/DELETE/POST） |

strict 拦截规则（`Redirector#redirect_to` 现有行为，未改动库代码）：当原方法 ∈ 不安全方法且响应码 ∈ strict 敏感码时，`strict=true` 直接 `raise StateError, "can't follow <status> redirect"`；`strict=false` 时把方法降级为 GET。此外任何非 GET/HEAD 方法遇到 303 都会被改为 GET。

## 三、允许归属的请求表（初始 HTTP 请求）

| 请求号 | 说明 | 接收端 | 初始方法 | 初始请求 URI | 链路捕获号（按序） |
| --- | --- | --- | --- | --- | --- |
| `REQ-ROOT-01` | 主样本：合成 POST 总站入库起点 | `https://source.invalid` | `POST` | `https://source.invalid/inbox/start` | `CAP-ROOT-01` → `CAP-ROOT-02` → `CAP-ROOT-03` |
| `REQ-COLD-01` | 独立采集：cold 分支 GET 入库起点 | `https://source.invalid/cold` | `GET` | `https://source.invalid/cold/inbox/start` | `CAP-COLD-01` → `CAP-COLD-02` |
| `REQ-ALDER-01` | 候选请求：第三台接收端 alder GET 入库起点 | `https://alder.invalid` | `GET` | `https://alder.invalid/inbox/start` | `CAP-ALDER-01` → `CAP-ALDER-02` |

每张日报的 `allowed_initiation_ids` 只允许在本表内归属（见第六节）。同一捕获号在本表中只出现于一条真实发起链；`Archive#validate_capture_uniqueness!` 在装载时强制校验。

## 四、各次响应捕获号、状态与 Location

| 捕获号 | 类型 | 接收端 | 状态 | Location（原始头） | 最终正文 SHA-256 | 说明 |
| --- | --- | --- | --- | --- | --- | --- |
| `CAP-ROOT-01` | 真实采集 | `https://source.invalid` | 303 | `start` | —（空回包） | 主样本第一跳：合成 POST /inbox/start 的 See Other；Location 为相对引用 start（RFC3986 合并到 /inbox/ 后仍为 /inbox/start） |
| `CAP-ROOT-02` | 真实采集 | `https://source.invalid` | 302 | `../pack` | —（空回包） | 对同一绝对地址 https://source.invalid/inbox/start 的 GET 收到的 302；../pack 经基址解析到 /pack |
| `CAP-ROOT-03` | 真实采集 | `https://source.invalid` | 200 | — | `b6bbc9c20bc2032938f8b13efa1c8fcfd15eed75321ad8104c3b1a4b4b5c01b6` | root 站最终落档正文 https://source.invalid/pack（ROOT-PACK） |
| `CAP-COLD-01` | 真实采集 | `https://source.invalid/cold` | 302 | `../pack` | —（空回包） | 独立冷采集 https://source.invalid/cold/inbox/start 收到与 root 第二跳相同的 ../pack |
| `CAP-COLD-02` | 真实采集 | `https://source.invalid/cold` | 200 | — | `a5d38c7cb9d6403b26dd4f9d9758c1122af953d86c760ec9513c03134a050172` | cold 站最终落档正文 https://source.invalid/cold/pack（COLD-PACK）；索引一度只登记 basename pack |
| `CAP-ALDER-01` | 真实采集 | `https://alder.invalid` | 302 | `../pack` | —（空回包） | 第三台接收端 alder.invalid 的同形跳转，构成候选请求表中的另一条完整匹配 |
| `CAP-ALDER-02` | 真实采集 | `https://alder.invalid` | 200 | — | `067721af41fe80dcf80c1ab002cbfd58b5482c8f58a8a8a731ad6c6559987da1` | alder 站最终落档正文 https://alder.invalid/pack（ALDER-PACK） |
| `EXP-CAP-ROOT-01-302` | 实验变体（derived `CAP-ROOT-01`） | `https://source.invalid` | 302 | `start` | —（空回包） | 反事实变体：把主样本第一跳状态从 303 换成 302；使用独立捕获号，不重复占用 CAP-ROOT-01 |

## 五、确知的最终落档签单

签单为离线 HMAC-SHA256（合成本机密钥 `GSBArchive::LOCAL_SIGNING_KEY`，仅用于本夹具），签名串为 `capture_id|final_url|body_sha256`；`Receipt#valid?` 重算校验，装载时全部通过。

| 签单号 | 终点捕获 | 登记最终 URL | 正文摘要 SHA-256 | 签名（HMAC-SHA256） | 校验 |
| --- | --- | --- | --- | --- | --- |
| `RCPT-ROOT` | `CAP-ROOT-03` | `https://source.invalid/pack` | `b6bbc9c20bc2032938f8b13efa1c8fcfd15eed75321ad8104c3b1a4b4b5c01b6` | `3dead638058bfe3d399c0848…` | ✅ 通过 |
| `RCPT-COLD` | `CAP-COLD-02` | `https://source.invalid/cold/pack` | `a5d38c7cb9d6403b26dd4f9d9758c1122af953d86c760ec9513c03134a050172` | `365073da9d9217cbd63745c4…` | ✅ 通过 |
| `RCPT-ALDER` | `CAP-ALDER-02` | `https://alder.invalid/pack` | `067721af41fe80dcf80c1ab002cbfd58b5482c8f58a8a8a731ad6c6559987da1` | `29cf140a9b7be0b1e94c8dfc…` | ✅ 通过 |

完整签名与载荷见 `gsb_archive/out/audit_trace.json` 的 `archive.receipts`。

## 六、真实发起的离线重放跟踪（库 Redirector 实际执行）

### 6.1 `REQ-ROOT-01` — 主样本：合成 POST 总站入库起点

初始请求：`POST https://source.invalid/inbox/start`；配置 `strict=true`、`max_hops=5`。

| 跳 | 捕获号 | 状态 | Location 原始 | 实际方法 | 当前请求 URI（=转向基址） | 下一跳方法 | 下一跳 URI | 是否跟随 / 停止原因 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `CAP-ROOT-01` | 303 | `start` | POST | `https://source.invalid/inbox/start` | GET | `https://source.invalid/inbox/start` | 是 → GET https://source.invalid/inbox/start |
| 2 | `CAP-ROOT-02` | 302 | `../pack` | GET | `https://source.invalid/inbox/start` | GET | `https://source.invalid/pack` | 是 → GET https://source.invalid/pack |
| 3 | `CAP-ROOT-03` | 200 | — | GET | `https://source.invalid/pack` | — | — | 否：响应状态 200 不在 Redirector::REDIRECT_CODES=[300, 301, 302, 303, 307, 308] 中，重定向链在本跳自然结束，返回最终正文 |


**前后动作（逐跳）：**

```
1. POST https://source.invalid/inbox/start
   捕获 CAP-ROOT-01 → 303 Location: "start"
   以基址 https://source.invalid/inbox/start 转向 → 下一跳 GET https://source.invalid/inbox/start
```
```
2. GET https://source.invalid/inbox/start
   捕获 CAP-ROOT-02 → 302 Location: "../pack"
   以基址 https://source.invalid/inbox/start 转向 → 下一跳 GET https://source.invalid/pack
```
```
3. GET https://source.invalid/pack
   捕获 CAP-ROOT-03 → 200
   未发生下一跳：响应状态 200 不在 Redirector::REDIRECT_CODES=[300, 301, 302, 303, 307, 308] 中，重定向链在本跳自然结束，返回最终正文
```
终点：`CAP-ROOT-03` → `https://source.invalid/pack`；正文摘要 `b6bbc9c20bc2032938f8b13efa1c8fcfd15eed75321ad8104c3b1a4b4b5c01b6`。

### 6.2 `REQ-COLD-01` — 独立采集：cold 分支 GET 入库起点

初始请求：`GET https://source.invalid/cold/inbox/start`；配置 `strict=true`、`max_hops=5`。

| 跳 | 捕获号 | 状态 | Location 原始 | 实际方法 | 当前请求 URI（=转向基址） | 下一跳方法 | 下一跳 URI | 是否跟随 / 停止原因 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `CAP-COLD-01` | 302 | `../pack` | GET | `https://source.invalid/cold/inbox/start` | GET | `https://source.invalid/cold/pack` | 是 → GET https://source.invalid/cold/pack |
| 2 | `CAP-COLD-02` | 200 | — | GET | `https://source.invalid/cold/pack` | — | — | 否：响应状态 200 不在 Redirector::REDIRECT_CODES=[300, 301, 302, 303, 307, 308] 中，重定向链在本跳自然结束，返回最终正文 |


**前后动作（逐跳）：**

```
1. GET https://source.invalid/cold/inbox/start
   捕获 CAP-COLD-01 → 302 Location: "../pack"
   以基址 https://source.invalid/cold/inbox/start 转向 → 下一跳 GET https://source.invalid/cold/pack
```
```
2. GET https://source.invalid/cold/pack
   捕获 CAP-COLD-02 → 200
   未发生下一跳：响应状态 200 不在 Redirector::REDIRECT_CODES=[300, 301, 302, 303, 307, 308] 中，重定向链在本跳自然结束，返回最终正文
```
终点：`CAP-COLD-02` → `https://source.invalid/cold/pack`；正文摘要 `a5d38c7cb9d6403b26dd4f9d9758c1122af953d86c760ec9513c03134a050172`。

### 6.3 `REQ-ALDER-01` — 候选请求：第三台接收端 alder GET 入库起点

初始请求：`GET https://alder.invalid/inbox/start`；配置 `strict=true`、`max_hops=5`。

| 跳 | 捕获号 | 状态 | Location 原始 | 实际方法 | 当前请求 URI（=转向基址） | 下一跳方法 | 下一跳 URI | 是否跟随 / 停止原因 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `CAP-ALDER-01` | 302 | `../pack` | GET | `https://alder.invalid/inbox/start` | GET | `https://alder.invalid/pack` | 是 → GET https://alder.invalid/pack |
| 2 | `CAP-ALDER-02` | 200 | — | GET | `https://alder.invalid/pack` | — | — | 否：响应状态 200 不在 Redirector::REDIRECT_CODES=[300, 301, 302, 303, 307, 308] 中，重定向链在本跳自然结束，返回最终正文 |


**前后动作（逐跳）：**

```
1. GET https://alder.invalid/inbox/start
   捕获 CAP-ALDER-01 → 302 Location: "../pack"
   以基址 https://alder.invalid/inbox/start 转向 → 下一跳 GET https://alder.invalid/pack
```
```
2. GET https://alder.invalid/pack
   捕获 CAP-ALDER-02 → 200
   未发生下一跳：响应状态 200 不在 Redirector::REDIRECT_CODES=[300, 301, 302, 303, 307, 308] 中，重定向链在本跳自然结束，返回最终正文
```
终点：`CAP-ALDER-02` → `https://alder.invalid/pack`；正文摘要 `067721af41fe80dcf80c1ab002cbfd58b5482c8f58a8a8a731ad6c6559987da1`。

## 七、303→302 变体实验重放

### `EXP-STRICT-ROOT-302` — 实验 A：第一跳 303→302，strict=true（库默认）

| 跳 | 捕获号 | 状态 | Location 原始 | 实际方法 | 当前请求 URI（=转向基址） | 下一跳方法 | 下一跳 URI | 是否跟随 / 停止原因 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `EXP-CAP-ROOT-01-302` | 302 | `start` | POST | `https://source.invalid/inbox/start` | — | — | 否：strict=true 策略拦截：当前方法 POST 属于 UNSAFE_VERBS=[PUT/DELETE/POST]，状态 302 属于 STRICT_SENSITIVE_CODES=[300, 301, 302]；Redirector#redirect_to 抛出 HTTP::StateError（can't follow 302 Found redirect），下一跳请求未构造、跟随块未调用——替身调用记录中只有初始请求 POST https://source.invalid/inbox/start，因此题述的那个 GET 本次没有发出 |


替身实际收到的请求序列（证明 strict 下 GET 是否发出）：

| # | 方法 | 实际请求 URI | 命中捕获 | 状态 | Location |
| --- | --- | --- | --- | --- | --- |
| 1 | POST | `https://source.invalid/inbox/start` | `EXP-CAP-ROOT-01-302` | 302 | `start` |

```
1. POST https://source.invalid/inbox/start
   捕获 EXP-CAP-ROOT-01-302 → 302 Location: "start"
   未发生下一跳：strict=true 策略拦截：当前方法 POST 属于 UNSAFE_VERBS=[PUT/DELETE/POST]，状态 302 属于 STRICT_SENSITIVE_CODES=[300, 301, 302]；Redirector#redirect_to 抛出 HTTP::StateError（can't follow 302 Found redirect），下一跳请求未构造、跟随块未调用——替身调用记录中只有初始请求 POST https://source.invalid/inbox/start，因此题述的那个 GET 本次没有发出
```
重放结果：**未走完全链**，异常 `HTTP::StateError`：can't follow 302 Found redirect

### `EXP-LAX-ROOT-302` — 实验 B：第一跳 303→302，strict=false 重放

| 跳 | 捕获号 | 状态 | Location 原始 | 实际方法 | 当前请求 URI（=转向基址） | 下一跳方法 | 下一跳 URI | 是否跟随 / 停止原因 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `EXP-CAP-ROOT-01-302` | 302 | `start` | POST | `https://source.invalid/inbox/start` | GET | `https://source.invalid/inbox/start` | 是 → GET https://source.invalid/inbox/start |
| 2 | `CAP-ROOT-02` | 302 | `../pack` | GET | `https://source.invalid/inbox/start` | GET | `https://source.invalid/pack` | 是 → GET https://source.invalid/pack |
| 3 | `CAP-ROOT-03` | 200 | — | GET | `https://source.invalid/pack` | — | — | 否：响应状态 200 不在 Redirector::REDIRECT_CODES=[300, 301, 302, 303, 307, 308] 中，重定向链在本跳自然结束，返回最终正文 |


替身实际收到的请求序列（证明 strict 下 GET 是否发出）：

| # | 方法 | 实际请求 URI | 命中捕获 | 状态 | Location |
| --- | --- | --- | --- | --- | --- |
| 1 | POST | `https://source.invalid/inbox/start` | `EXP-CAP-ROOT-01-302` | 302 | `start` |
| 2 | GET | `https://source.invalid/inbox/start` | `CAP-ROOT-02` | 302 | `../pack` |
| 3 | GET | `https://source.invalid/pack` | `CAP-ROOT-03` | 200 | — |

```
1. POST https://source.invalid/inbox/start
   捕获 EXP-CAP-ROOT-01-302 → 302 Location: "start"
   以基址 https://source.invalid/inbox/start 转向 → 下一跳 GET https://source.invalid/inbox/start
```
```
2. GET https://source.invalid/inbox/start
   捕获 CAP-ROOT-02 → 302 Location: "../pack"
   以基址 https://source.invalid/inbox/start 转向 → 下一跳 GET https://source.invalid/pack
```
```
3. GET https://source.invalid/pack
   捕获 CAP-ROOT-03 → 200
   未发生下一跳：响应状态 200 不在 Redirector::REDIRECT_CODES=[300, 301, 302, 303, 307, 308] 中，重定向链在本跳自然结束，返回最终正文
```
重放结果：**全链跟随完成**，终点 `CAP-ROOT-03` → `https://source.invalid/pack`。

## 八、没有发生下一跳的位置与原因

| 场景 | 跳序 | 捕获号 | 状态 | 是否有下一跳 | 原因 |
| --- | --- | --- | --- | --- | --- |
| `REQ-ROOT-01` | 3 | `CAP-ROOT-03` | 200 | 否 | 响应状态 200 不在 Redirector::REDIRECT_CODES=[300, 301, 302, 303, 307, 308] 中，重定向链在本跳自然结束，返回最终正文 |
| `REQ-COLD-01` | 2 | `CAP-COLD-02` | 200 | 否 | 响应状态 200 不在 Redirector::REDIRECT_CODES=[300, 301, 302, 303, 307, 308] 中，重定向链在本跳自然结束，返回最终正文 |
| `REQ-ALDER-01` | 2 | `CAP-ALDER-02` | 200 | 否 | 响应状态 200 不在 Redirector::REDIRECT_CODES=[300, 301, 302, 303, 307, 308] 中，重定向链在本跳自然结束，返回最终正文 |
| `EXP-STRICT-ROOT-302` | 1 | `EXP-CAP-ROOT-01-302` | 302 | 否 | strict=true 策略拦截：当前方法 POST 属于 UNSAFE_VERBS=[PUT/DELETE/POST]，状态 302 属于 STRICT_SENSITIVE_CODES=[300, 301, 302]；Redirector#redirect_to 抛出 HTTP::StateError（can't follow 302 Found redirect），下一跳请求未构造、跟随块未调用——替身调用记录中只有初始请求 POST https://source.invalid/inbox/start，因此题述的那个 GET 本次没有发出 |
| `EXP-LAX-ROOT-302` | 3 | `CAP-ROOT-03` | 200 | 否 | 响应状态 200 不在 Redirector::REDIRECT_CODES=[300, 301, 302, 303, 307, 308] 中，重定向链在本跳自然结束，返回最终正文 |

说明：三条真实链的最后一跳都是 200（不在 `REDIRECT_CODES`），属正常结束；实验 A 在第一跳即被 strict 策略拦截（`StateError`），原因已在上表与第七节给出。本合成用例未触发 `TooManyRedirectsError` / `EndlessRedirectError`。

## 九、每份日报的归属判定与多匹配前后动作

### `RIBO-01` 《2026-12-01 总站日报》

- 登记 URL：`https://source.invalid/pack`；允许归属请求：`REQ-ROOT-01`。
- 登记实物摘要：`b6bbc9c20bc2032938f8b13efa1c8fcfd15eed75321ad8104c3b1a4b4b5c01b6`；签单：`RCPT-ROOT`。
- URL 完整匹配：`REQ-ROOT-01`（终点 `https://source.invalid/pack` / `CAP-ROOT-03`）。
- 摘要命中：`REQ-ROOT-01`；签单校验：REQ-ROOT-01=通过。
- 判定：**签定 ATTRIBUTED**。理由：完整链路重放终点正文的 SHA-256 与日报已签摘要一致，且签单 RCPT-ROOT 对 CAP-ROOT-03/https://source.invalid/pack 的 HMAC 校验通过

命中链前后动作：

```
1. POST https://source.invalid/inbox/start
   捕获 CAP-ROOT-01 → 303 Location: "start"
   以基址 https://source.invalid/inbox/start 转向 → 下一跳 GET https://source.invalid/inbox/start
```
```
2. GET https://source.invalid/inbox/start
   捕获 CAP-ROOT-02 → 302 Location: "../pack"
   以基址 https://source.invalid/inbox/start 转向 → 下一跳 GET https://source.invalid/pack
```
```
3. GET https://source.invalid/pack
   捕获 CAP-ROOT-03 → 200
   未发生下一跳：响应状态 200 不在 Redirector::REDIRECT_CODES=[300, 301, 302, 303, 307, 308] 中，重定向链在本跳自然结束，返回最终正文
```

### `RIBO-02` 《2026-12-02 冷站日报》

- 登记 URL：`pack`；允许归属请求：`REQ-ROOT-01`、`REQ-COLD-01`。
- 登记实物摘要：`a5d38c7cb9d6403b26dd4f9d9758c1122af953d86c760ec9513c03134a050172`；签单：`RCPT-COLD`。
- URL 完整匹配：`REQ-ROOT-01`（终点 `https://source.invalid/pack` / `CAP-ROOT-03`）；`REQ-COLD-01`（终点 `https://source.invalid/cold/pack` / `CAP-COLD-02`）。
- 摘要命中：`REQ-COLD-01`；签单校验：REQ-ROOT-01=不适用/失败，REQ-COLD-01=通过。
- 判定：**签定 ATTRIBUTED**。理由：完整链路重放终点正文的 SHA-256 与日报已签摘要一致，且签单 RCPT-COLD 对 CAP-COLD-02/https://source.invalid/cold/pack 的 HMAC 校验通过

该报告存在多份完整匹配并落到不同正文，按工单要求并列给出对应的前后动作（不直接猜）：

**候选 1：`REQ-ROOT-01` → 正文 `CAP-ROOT-03`（https://source.invalid/pack）**

```
1. POST https://source.invalid/inbox/start
   捕获 CAP-ROOT-01 → 303 Location: "start"
   以基址 https://source.invalid/inbox/start 转向 → 下一跳 GET https://source.invalid/inbox/start
```
```
2. GET https://source.invalid/inbox/start
   捕获 CAP-ROOT-02 → 302 Location: "../pack"
   以基址 https://source.invalid/inbox/start 转向 → 下一跳 GET https://source.invalid/pack
```
```
3. GET https://source.invalid/pack
   捕获 CAP-ROOT-03 → 200
   未发生下一跳：响应状态 200 不在 Redirector::REDIRECT_CODES=[300, 301, 302, 303, 307, 308] 中，重定向链在本跳自然结束，返回最终正文
```
终点摘要 `b6bbc9c20bc2032938f8b13efa1c8fcfd15eed75321ad8104c3b1a4b4b5c01b6`。

**候选 2：`REQ-COLD-01` → 正文 `CAP-COLD-02`（https://source.invalid/cold/pack）**

```
1. GET https://source.invalid/cold/inbox/start
   捕获 CAP-COLD-01 → 302 Location: "../pack"
   以基址 https://source.invalid/cold/inbox/start 转向 → 下一跳 GET https://source.invalid/cold/pack
```
```
2. GET https://source.invalid/cold/pack
   捕获 CAP-COLD-02 → 200
   未发生下一跳：响应状态 200 不在 Redirector::REDIRECT_CODES=[300, 301, 302, 303, 307, 308] 中，重定向链在本跳自然结束，返回最终正文
```
终点摘要 `a5d38c7cb9d6403b26dd4f9d9758c1122af953d86c760ec9513c03134a050172`。

### `RIBO-03` 《2026-12-03 总站补采日报》

- 登记 URL：`pack`；允许归属请求：`REQ-ROOT-01`、`REQ-COLD-01`。
- 登记实物摘要：`b6bbc9c20bc2032938f8b13efa1c8fcfd15eed75321ad8104c3b1a4b4b5c01b6`；签单：`RCPT-ROOT`。
- URL 完整匹配：`REQ-ROOT-01`（终点 `https://source.invalid/pack` / `CAP-ROOT-03`）；`REQ-COLD-01`（终点 `https://source.invalid/cold/pack` / `CAP-COLD-02`）。
- 摘要命中：`REQ-ROOT-01`；签单校验：REQ-ROOT-01=通过，REQ-COLD-01=不适用/失败。
- 判定：**签定 ATTRIBUTED**。理由：完整链路重放终点正文的 SHA-256 与日报已签摘要一致，且签单 RCPT-ROOT 对 CAP-ROOT-03/https://source.invalid/pack 的 HMAC 校验通过

该报告存在多份完整匹配并落到不同正文，按工单要求并列给出对应的前后动作（不直接猜）：

**候选 1：`REQ-ROOT-01` → 正文 `CAP-ROOT-03`（https://source.invalid/pack）**

```
1. POST https://source.invalid/inbox/start
   捕获 CAP-ROOT-01 → 303 Location: "start"
   以基址 https://source.invalid/inbox/start 转向 → 下一跳 GET https://source.invalid/inbox/start
```
```
2. GET https://source.invalid/inbox/start
   捕获 CAP-ROOT-02 → 302 Location: "../pack"
   以基址 https://source.invalid/inbox/start 转向 → 下一跳 GET https://source.invalid/pack
```
```
3. GET https://source.invalid/pack
   捕获 CAP-ROOT-03 → 200
   未发生下一跳：响应状态 200 不在 Redirector::REDIRECT_CODES=[300, 301, 302, 303, 307, 308] 中，重定向链在本跳自然结束，返回最终正文
```
终点摘要 `b6bbc9c20bc2032938f8b13efa1c8fcfd15eed75321ad8104c3b1a4b4b5c01b6`。

**候选 2：`REQ-COLD-01` → 正文 `CAP-COLD-02`（https://source.invalid/cold/pack）**

```
1. GET https://source.invalid/cold/inbox/start
   捕获 CAP-COLD-01 → 302 Location: "../pack"
   以基址 https://source.invalid/cold/inbox/start 转向 → 下一跳 GET https://source.invalid/cold/pack
```
```
2. GET https://source.invalid/cold/pack
   捕获 CAP-COLD-02 → 200
   未发生下一跳：响应状态 200 不在 Redirector::REDIRECT_CODES=[300, 301, 302, 303, 307, 308] 中，重定向链在本跳自然结束，返回最终正文
```
终点摘要 `a5d38c7cb9d6403b26dd4f9d9758c1122af953d86c760ec9513c03134a050172`。

### `RIBO-04` 《2026-12-04 合订草稿（未签）》

- 登记 URL：`pack`；允许归属请求：`REQ-ROOT-01`、`REQ-COLD-01`、`REQ-ALDER-01`。
- 登记实物摘要：**无**；签单：**无（未签）**。
- URL 完整匹配：`REQ-ROOT-01`（终点 `https://source.invalid/pack` / `CAP-ROOT-03`）；`REQ-COLD-01`（终点 `https://source.invalid/cold/pack` / `CAP-COLD-02`）；`REQ-ALDER-01`（终点 `https://alder.invalid/pack` / `CAP-ALDER-02`）。
- 摘要命中：无；签单校验：REQ-ROOT-01=不适用/失败，REQ-COLD-01=不适用/失败，REQ-ALDER-01=不适用/失败。
- 判定：**多完整匹配·不直接猜 AMBIGUOUS**。理由：登记标识 "pack" 在允许归属表内有 3 条完整匹配，分别落到不同正文 (REQ-ROOT-01→CAP-ROOT-03；REQ-COLD-01→CAP-COLD-02；REQ-ALDER-01→CAP-ALDER-02)；日报无已签摘要可裁决，按要求给出各条前后动作，不直接猜

该报告存在多份完整匹配并落到不同正文，按工单要求并列给出对应的前后动作（不直接猜）：

**候选 1：`REQ-ROOT-01` → 正文 `CAP-ROOT-03`（https://source.invalid/pack）**

```
1. POST https://source.invalid/inbox/start
   捕获 CAP-ROOT-01 → 303 Location: "start"
   以基址 https://source.invalid/inbox/start 转向 → 下一跳 GET https://source.invalid/inbox/start
```
```
2. GET https://source.invalid/inbox/start
   捕获 CAP-ROOT-02 → 302 Location: "../pack"
   以基址 https://source.invalid/inbox/start 转向 → 下一跳 GET https://source.invalid/pack
```
```
3. GET https://source.invalid/pack
   捕获 CAP-ROOT-03 → 200
   未发生下一跳：响应状态 200 不在 Redirector::REDIRECT_CODES=[300, 301, 302, 303, 307, 308] 中，重定向链在本跳自然结束，返回最终正文
```
终点摘要 `b6bbc9c20bc2032938f8b13efa1c8fcfd15eed75321ad8104c3b1a4b4b5c01b6`。

**候选 2：`REQ-COLD-01` → 正文 `CAP-COLD-02`（https://source.invalid/cold/pack）**

```
1. GET https://source.invalid/cold/inbox/start
   捕获 CAP-COLD-01 → 302 Location: "../pack"
   以基址 https://source.invalid/cold/inbox/start 转向 → 下一跳 GET https://source.invalid/cold/pack
```
```
2. GET https://source.invalid/cold/pack
   捕获 CAP-COLD-02 → 200
   未发生下一跳：响应状态 200 不在 Redirector::REDIRECT_CODES=[300, 301, 302, 303, 307, 308] 中，重定向链在本跳自然结束，返回最终正文
```
终点摘要 `a5d38c7cb9d6403b26dd4f9d9758c1122af953d86c760ec9513c03134a050172`。

**候选 3：`REQ-ALDER-01` → 正文 `CAP-ALDER-02`（https://alder.invalid/pack）**

```
1. GET https://alder.invalid/inbox/start
   捕获 CAP-ALDER-01 → 302 Location: "../pack"
   以基址 https://alder.invalid/inbox/start 转向 → 下一跳 GET https://alder.invalid/pack
```
```
2. GET https://alder.invalid/pack
   捕获 CAP-ALDER-02 → 200
   未发生下一跳：响应状态 200 不在 Redirector::REDIRECT_CODES=[300, 301, 302, 303, 307, 308] 中，重定向链在本跳自然结束，返回最终正文
```
终点摘要 `067721af41fe80dcf80c1ab002cbfd58b5482c8f58a8a8a731ad6c6559987da1`。

## 十、用不同报告的已签摘要排除 URL-only 猜配组合

对 `RIBO-02`、`RIBO-03` 在允许表 `[REQ-ROOT-01, REQ-COLD-01]` 上枚举全部归属组合，逐一用两份报告的登记摘要与签单核对：

| 组合 | RIBO-02 指派 | RIBO-03 指派 | RIBO-02 摘要核对 | RIBO-03 摘要核对 | 组合结论 |
| --- | --- | --- | --- | --- | --- |
| RIBO-02=REQ-ROOT-01，RIBO-03=REQ-ROOT-01 | `REQ-ROOT-01` → `CAP-ROOT-03` | `REQ-ROOT-01` → `CAP-ROOT-03` | ❌ 期望 a5d38c7cb9d6… 实际 b6bbc9c20bc2… | ✅ | ❌ 至少一份报告摘要不符 |
| RIBO-02=REQ-ROOT-01，RIBO-03=REQ-COLD-01 | `REQ-ROOT-01` → `CAP-ROOT-03` | `REQ-COLD-01` → `CAP-COLD-02` | ❌ 期望 a5d38c7cb9d6… 实际 b6bbc9c20bc2… | ❌ 期望 b6bbc9c20bc2… 实际 a5d38c7cb9d6… | ❌ URL-only 最可能猜中的互换组合，被两份已签摘要同时排除 |
| RIBO-02=REQ-COLD-01，RIBO-03=REQ-ROOT-01 | `REQ-COLD-01` → `CAP-COLD-02` | `REQ-ROOT-01` → `CAP-ROOT-03` | ✅ | ✅ | ✅ 与两份已签摘要/签单全部一致（真实归属） |
| RIBO-02=REQ-COLD-01，RIBO-03=REQ-COLD-01 | `REQ-COLD-01` → `CAP-COLD-02` | `REQ-COLD-01` → `CAP-COLD-02` | ✅ | ❌ 期望 b6bbc9c20bc2… 实际 a5d38c7cb9d6… | ❌ 至少一份报告摘要不符 |

真实组合为 `RIBO-02 → REQ-COLD-01`（COLD 正文，签单 `RCPT-COLD`）、`RIBO-03 → REQ-ROOT-01`（ROOT 正文，签单 `RCPT-ROOT`）。只看 URL（两者登记串都是裸 `pack`）完全可能猜成互换；正是不同报告各自的已签摘要把该组合排除。

## 十一、捕获号单次使用核对

共享 `UseRegistry` 记录了本次审计所有检出：

| 捕获号 | 真实归属发起 | 本次检出（actor / 类型 / 序号） |
| --- | --- | --- |
| `CAP-ALDER-01` | `REQ-ALDER-01` | REQ-ALDER-01/real_initiation/#6 |
| `CAP-ALDER-02` | `REQ-ALDER-01` | REQ-ALDER-01/real_initiation/#7 |
| `CAP-COLD-01` | `REQ-COLD-01` | REQ-COLD-01/real_initiation/#4 |
| `CAP-COLD-02` | `REQ-COLD-01` | REQ-COLD-01/real_initiation/#5 |
| `CAP-ROOT-01` | `REQ-ROOT-01` | REQ-ROOT-01/real_initiation/#1；REQ-ROOT-01/real_initiation/#12 |
| `CAP-ROOT-02` | `REQ-ROOT-01` | REQ-ROOT-01/real_initiation/#2；EXP-LAX-ROOT-302/experiment_replay/#10 |
| `CAP-ROOT-03` | `REQ-ROOT-01` | REQ-ROOT-01/real_initiation/#3；EXP-LAX-ROOT-302/experiment_replay/#11 |
| `EXP-CAP-ROOT-01-302` | `—（实验变体）` | EXP-STRICT-ROOT-302/experiment_replay/#8；EXP-LAX-ROOT-302/experiment_replay/#9 |

守卫自检：尝试把 `CAP-ROOT-01` 在已由 `REQ-ROOT-01` 使用后再登记给第二个真实发起 `REQ-COLD-01`，注册表抛出 `GSBArchive::CaptureReuseError`：捕获号 CAP-ROOT-01 已由真实发起 REQ-ROOT-01 使用；同一捕获号只能由一次真实发起使用，不能再归属于 REQ-COLD-01

实验重放对 `CAP-ROOT-02`/`CAP-ROOT-03` 的复用以 `experiment_replay` 类型留痕，不转移真实归属；变体首跳使用独立捕获号 `EXP-CAP-ROOT-01-302`。

## 十二、复现与产物

```bash
# 从仓库根目录（使用题目锁定的 .gsb bundle 与本机 .gems）
BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby gsb_archive/run_audit.rb
# 或直接用本机 Ruby（环境已带 GEM_HOME/GEM_PATH 与 workspace/lib 加载路径）
ruby gsb_archive/run_audit.rb
```

- 入口：`gsb_archive/run_audit.rb`（显式把仓库 `lib/` 加入 `$LOAD_PATH`，确保用的是本快照的 `HTTP::Redirector`/`HTTP::Request`）。
- 库代码：`gsb_archive/lib/gsb_archive/archive.rb`（合成捕获/请求表/签单/日报数据）、`transport.rb`（离线替身 + 单次使用账本）、`replay.rb`（驱动真实 Redirector 并记录逐跳事实）、`attribution.rb`（摘要/签单归属与组合枚举）、`report.rb`（本报告）、`runner.rb`（编排）。
- 机器可读轨迹：`gsb_archive/out/audit_trace.json`（全部 hop、调用序列、判定、组合枚举、账本）。
- 回归测试：`test/gsb_archive/archive_reconstruction_test.rb`（`bundle exec ruby -Ilib -Itest test/gsb_archive/archive_reconstruction_test.rb`）。
- 网络边界：重放路径只调用 `HTTP::Redirector#perform` 与 `HTTP::Request#redirect`，传输全部由 `OfflineTransport` 内存替身完成，不实例化 `HTTP::Client`/`HTTP::Connection`、不打开 socket；替身对任何未脚本化请求抛 `UnexpectedOfflineRequest`。`*.invalid` 主机在本重建中从不被解析或连接。

