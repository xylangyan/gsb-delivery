# gsb_archive — GSB1109-PERSONAL-60099 离线归档重定向核对

用仓库自带的 `HTTP::Redirector` 与 `HTTP::Request` 驱动全部本机合成回包，还原归档日报与实际正文的归属；全程无网络。

## 运行

```bash
# 仓库根目录（题目锁定的 .gsb bundle，依赖在 .gems/）
BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby gsb_archive/run_audit.rb

# 或本机 Ruby（本环境已带 GEM_HOME/GEM_PATH；入口会显式加载仓库 lib/）
ruby gsb_archive/run_audit.rb
```

产物：

- `gsb_archive/RECONSTRUCTION.md` — 完整核对报告：初始请求表、捕获号/状态/Location、strict 与跳数设置、签单、逐跳跟踪（实际方法、当前请求 URI、转向基址、下一跳、停止原因）、日报归属、URL-only 互换组合排除、捕获号单次使用核对。
- `gsb_archive/out/audit_trace.json` — 机器可读轨迹（hop、请求调用序列、判定、组合枚举、使用账本）。

测试：

```bash
BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby -Ilib -Itest \
  test/gsb_archive/archive_reconstruction_test.rb
```

## 已核对的结论

| 日报 | 登记 URL | 归属请求 | 终点捕获 / 最终 URI | 正文摘要 |
| --- | --- | --- | --- | --- |
| RIBO-01 总站日报 | `https://source.invalid/pack` | `REQ-ROOT-01` | `CAP-ROOT-03` / `https://source.invalid/pack` | `b6bbc9c2…01b6` |
| RIBO-02 冷站日报 | `pack`（裸登记） | `REQ-COLD-01` | `CAP-COLD-02` / `https://source.invalid/cold/pack` | `a5d38c7c…0172` |
| RIBO-03 总站补采日报 | `pack`（裸登记） | `REQ-ROOT-01` | `CAP-ROOT-03` / `https://source.invalid/pack` | `b6bbc9c2…01b6` |
| RIBO-04 未签草稿 | `pack` | 挂起 | 三条完整匹配（ROOT/COLD/ALDER）落到三份正文，并列前后动作，不直接签 | — |

关键行为均由库代码实际执行并被测试钉住：

- `POST https://source.invalid/inbox/start` → 303 `Location: start`：303 把 POST 改 GET；`Request#redirect` 以当前 URI 为基址 join `start`，仍得到 `https://source.invalid/inbox/start`（第二次是同一绝对地址的 GET，不是重放 POST）。
- 该 GET → 302 `Location: ../pack`：基址 `https://source.invalid/inbox/start` 解析为 `https://source.invalid/pack`。
- 独立采集 `GET https://source.invalid/cold/inbox/start` → 同形 `../pack` 解析为 `https://source.invalid/cold/pack`。
- 第一跳 303 换成 302 后：`strict: true`（库默认）下 POST+302 触发 `HTTP::StateError`，那个 GET 不发出（替身仅记录 1 次请求）；`strict: false` 重放则 POST 降级 GET 并走完全链。
- 同一捕获号只能由一次真实发起使用：`UseRegistry` 与 `Archive` 装载校验双重强制，非法二次归属抛 `CaptureReuseError` / `CaptureOwnershipConflict`。
- RIBO-02/RIBO-03 的 URL-only 互换猜配（02→ROOT、03→COLD）被两份不同报告的已签 SHA-256 摘要与离线 HMAC 签单排除。

## 代码布局

- `lib/gsb_archive/archive.rb` — 合成归档数据：8 个捕获（含 1 个实验变体）、3 条允许归属请求表、3 张 HMAC 签单、4 份日报、2 个实验规格。
- `lib/gsb_archive/transport.rb` — `OfflineTransport` 内存替身（只应答脚本化捕获，未脚本化请求即抛错，杜绝主机访问）与 `UseRegistry` 单次使用账本。
- `lib/gsb_archive/replay.rb` — `ChainReplay`：用真实 `HTTP::Redirector#perform`（`on_redirect` 回调 + 跟随块）驱动，记录 `HopTrace` 与停止原因。
- `lib/gsb_archive/attribution.rb` — URL 匹配、摘要/签单核验、日报判定、全部归属组合枚举。
- `lib/gsb_archive/report.rb` — Markdown 报告渲染。
- `lib/gsb_archive/runner.rb` — `Audit` 编排与 JSON 结果。
- `run_audit.rb` — CLI 入口。

库代码（`lib/http/**`）未做任何修改；本目录与 `test/gsb_archive/` 是新增的离线核对工具与回归测试。
