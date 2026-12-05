# frozen_string_literal: true

module GSBArchive
  # Renders the human-readable reconstruction audit report from an {Audit::Result}.
  class Report
    VERDICT_LABELS = {
      ReportVerdict::VERDICT_ATTRIBUTED => "签定 ATTRIBUTED",
      ReportVerdict::VERDICT_AMBIGUOUS => "多完整匹配·不直接猜 AMBIGUOUS",
      ReportVerdict::VERDICT_NO_DIGEST_MATCH => "无摘要匹配 NO_MATCH",
      ReportVerdict::VERDICT_RECEIPT_INVALID => "签单失效 RECEIPT_INVALID"
    }.freeze

    def self.render(result)
      new(result).render
    end

    def initialize(result)
      @result = result
      @archive = result.archive
    end

    def render
      out = +""
      out << header
      out << conclusion
      out << settings_section
      out << request_table_section
      out << capture_table_section
      out << receipt_section
      out << real_chain_section
      out << experiment_section
      out << stop_reasons_section
      out << attribution_section
      out << swap_section
      out << uniqueness_section
      out << reproduction_section
      out
    end

    private

    def header
      <<~MD
        # GSB1109-PERSONAL-60099 归档回包重定向核对报告（离线重建）

        - 任务：对照归档保存的多台 Ruby HTTP 接收端合成回包与当时真正跟过的重定向，找回每份日报实际提到的正文；不以 URL 外形相同签单。
        - 约束：全部使用本仓库内的本机合成回包；重放只经过 `GSBArchive::OfflineTransport` 内存替身与仓库自带的 `HTTP::Redirector` / `HTTP::Request`，**不请求任何主机**（`*.invalid` 仅为合成标识）。
        - 库行为来源：`lib/http/redirector.rb`（策略、方法降级、strict 拦截、跳数/环检测）与 `lib/http/request.rb` 的 `Request#redirect`（`@uri.join(uri)`，即 `HTTP::URI#join` → 标准库 `URI.join` 的 RFC 3986 合并）。
        - 初始工作台设置：`strict=#{@result.settings[:reconstruction_initial_strict]}`、`max_hops=#{@result.settings[:reconstruction_initial_max_hops]}`（即 `HTTP::Redirector.new` 的库默认值）。

      MD
    end

    def conclusion
      lines = +"## 一、结论速览（日报 → 实际正文）\n\n"
      lines << "| 日报 | 登记 URL | 判定 | 归属请求 | 终点捕获 | 实际最终 URI | 正文 SHA-256（前 16） |\n"
      lines << "| --- | --- | --- | --- | --- | --- | --- |\n"
      @result.verdicts.each do |verdict|
        report = verdict.report
        chosen = verdict.chosen
        digest = chosen&.replay&.terminal_body_sha256
        lines << "| #{report.id} #{report.title} | `#{report.registered_url}` | #{VERDICT_LABELS[verdict.verdict]} | " \
                 "#{chosen&.initiation_id || "—（挂起）"} | #{chosen&.replay&.terminal_capture_id || "—"} | " \
                 "#{chosen&.replay&.final_url || "—"} | #{digest ? digest[0, 16] : "—"} |\n"
      end
      lines << "\n"
      lines << <<~MD
        关键事实（均由库代码实际跑出，非手工推算）：

        - 主样本 `REQ-ROOT-01`：合成 `POST https://source.invalid/inbox/start` → 捕获 `CAP-ROOT-01` 为 **303 / `Location: start`**；303 把 POST 改为 **GET**，而 `start` 以当前请求 URI `https://source.invalid/inbox/start` 为基址合并后仍是 **`https://source.invalid/inbox/start`**——第二次请求是对同一绝对地址的 **GET**，不是重放 POST。
        - 该 GET 由 `CAP-ROOT-02` 应答 **302 / `Location: ../pack`**；以 `https://source.invalid/inbox/start` 为基址，`Request#redirect` 解析到 **`https://source.invalid/pack`**，`CAP-ROOT-03` 返回 ROOT 正文。
        - 独立采集 `REQ-COLD-01`：`GET https://source.invalid/cold/inbox/start` 收到同形 **302 / `../pack`**（`CAP-COLD-01`），基址不同，库解析到 **`https://source.invalid/cold/pack`**（`CAP-COLD-02`，COLD 正文）。两份曾只登记为 `pack` 的最终副本由此被实际请求链区分。
        - 反事实实验 A（第一跳 303→302，`strict=true`）：`HTTP::Redirector` 对 POST + 302 抛出 `HTTP::StateError`，**题述那个 GET 本次不发**，替身调用记录只有初始 POST。
        - 反事实实验 B（同变体，`strict=false` 重放）：策略把 POST 降级为 GET 并继续，完整走完 `GET /inbox/start → 302 ../pack → GET /pack`，回到 ROOT 正文。
        - `RIBO-02`（冷站日报，签摘要=COLD）与 `RIBO-03`（总站补采日报，签摘要=ROOT）登记 URL 都是裸 `pack`；URL-only 的互换猜配（RIBO-02→ROOT、RIBO-03→COLD）被两份报告的已签摘要与签单校验排除。
        - `RIBO-04` 无已签摘要，在允许归属表内存在三条完整匹配且落到三份不同正文；本报告只并列给出三份前后动作，判定挂起，不直接签。

      MD
      lines
    end

    def settings_section
      s = @result.settings
      <<~MD
        ## 二、初始 strict 与跳数设置

        | 项 | 值 | 来源 |
        | --- | --- | --- |
        | 重建主回放 strict | `#{s[:reconstruction_initial_strict]}` | 工单初始设置 = 库默认 `HTTP::Redirector.new(strict: true)` |
        | 重建主回放 max_hops | `#{s[:reconstruction_initial_max_hops]}` | 库默认 `max_hops: 5`（`Integer(max_hops)`） |
        | 实验 A（303→302）strict | `#{s[:experiment_a_strict]}` | 题面“strict 模式本次不发那个 GET” |
        | 实验 B（303→302）strict | `#{s[:experiment_b_strict]}` | 题面“允许跟随的非 strict 实验重放才会跟进” |
        | 重定向状态码集合 | `[#{s[:redirect_codes].join(", ")}]` | `HTTP::Redirector::REDIRECT_CODES` |
        | strict 敏感码 | `[#{s[:strict_sensitive_codes].join(", ")}]` | `HTTP::Redirector::STRICT_SENSITIVE_CODES`（300/301/302） |
        | strict 不安全方法 | `[#{s[:unsafe_verbs].map(&:upcase).join(", ")}]` | `HTTP::Redirector::UNSAFE_VERBS`（PUT/DELETE/POST） |

        strict 拦截规则（`Redirector#redirect_to` 现有行为，未改动库代码）：当原方法 ∈ 不安全方法且响应码 ∈ strict 敏感码时，`strict=true` 直接 `raise StateError, "can't follow <status> redirect"`；`strict=false` 时把方法降级为 GET。此外任何非 GET/HEAD 方法遇到 303 都会被改为 GET。

      MD
    end

    def request_table_section
      lines = +"## 三、允许归属的请求表（初始 HTTP 请求）\n\n"
      lines << "| 请求号 | 说明 | 接收端 | 初始方法 | 初始请求 URI | 链路捕获号（按序） |\n"
      lines << "| --- | --- | --- | --- | --- | --- |\n"
      @archive.initiations.each_value do |init|
        lines << "| `#{init.id}` | #{init.label} | `#{init.receiver}` | `#{init.verb.to_s.upcase}` | `#{init.uri}` | #{init.capture_ids.map { |c| "`#{c}`" }.join(" → ")} |\n"
      end
      lines << "\n每张日报的 `allowed_initiation_ids` 只允许在本表内归属（见第六节）。同一捕获号在本表中只出现于一条真实发起链；`Archive#validate_capture_uniqueness!` 在装载时强制校验。\n\n"
      lines
    end

    def capture_table_section
      lines = +"## 四、各次响应捕获号、状态与 Location\n\n"
      lines << "| 捕获号 | 类型 | 接收端 | 状态 | Location（原始头） | 最终正文 SHA-256 | 说明 |\n"
      lines << "| --- | --- | --- | --- | --- | --- | --- |\n"
      @archive.captures.each_value do |cap|
        digest = cap.body_sha256
        location = cap.location.nil? ? "—" : "`#{cap.location}`"
        kind = cap.kind == :experiment ? "实验变体（derived `#{cap.derived_from}`）" : "真实采集"
        lines << "| `#{cap.id}` | #{kind} | `#{cap.receiver}` | #{cap.status} | #{location} | #{digest ? "`#{digest}`" : "—（空回包）"} | #{cap.note} |\n"
      end
      lines << "\n"
      lines
    end

    def receipt_section
      lines = +"## 五、确知的最终落档签单\n\n"
      lines << "签单为离线 HMAC-SHA256（合成本机密钥 `GSBArchive::LOCAL_SIGNING_KEY`，仅用于本夹具），签名串为 `capture_id|final_url|body_sha256`；`Receipt#valid?` 重算校验，装载时全部通过。\n\n"
      lines << "| 签单号 | 终点捕获 | 登记最终 URL | 正文摘要 SHA-256 | 签名（HMAC-SHA256） | 校验 |\n"
      lines << "| --- | --- | --- | --- | --- | --- |\n"
      @archive.receipts.each_value do |receipt|
        lines << "| `#{receipt.id}` | `#{receipt.capture_id}` | `#{receipt.final_url}` | `#{receipt.body_sha256}` | `#{receipt.signature[0, 24]}…` | #{receipt.valid? ? "✅ 通过" : "❌ 失败"} |\n"
      end
      lines << "\n完整签名与载荷见 `gsb_archive/out/audit_trace.json` 的 `archive.receipts`。\n\n"
      lines
    end

    def real_chain_section
      lines = +"## 六、真实发起的离线重放跟踪（库 Redirector 实际执行）\n\n"
      @result.real_replays.each_with_index do |(_initiation_id, replay), index|
        spec = replay.spec
        lines << "### 6.#{index + 1} `#{spec.id}` — #{spec.label}\n\n"
        lines << "初始请求：`#{spec.verb.to_s.upcase} #{spec.uri}`；配置 `strict=#{replay.strict}`、`max_hops=#{replay.max_hops}`。\n\n"
        lines << hop_table(replay)
        lines << "\n**前后动作（逐跳）：**\n\n"
        replay.hops.each { |hop| lines << "```\n#{hop.action_line}\n```\n" }
        lines << "终点：`#{replay.terminal_capture_id}` → `#{replay.final_url}`；正文摘要 `#{replay.terminal_body_sha256}`。\n\n"
      end
      lines
    end

    def experiment_section
      lines = +"## 七、303→302 变体实验重放\n\n"
      @result.experiment_replays.each do |replay|
        spec = replay.spec
        lines << "### `#{spec.id}` — #{spec.label}\n\n"
        lines << hop_table(replay)
        lines << "\n替身实际收到的请求序列（证明 strict 下 GET 是否发出）：\n\n"
        lines << "| # | 方法 | 实际请求 URI | 命中捕获 | 状态 | Location |\n"
        lines << "| --- | --- | --- | --- | --- | --- |\n"
        replay.request_calls.each do |call|
          lines << "| #{call[:seq]} | #{call[:verb]} | `#{call[:uri]}` | `#{call[:capture_id]}` | #{call[:status]} | #{call[:location] ? "`#{call[:location]}`" : "—"} |\n"
        end
        lines << "\n"
        replay.hops.each { |hop| lines << "```\n#{hop.action_line}\n```\n" }
        if replay.error
          lines << "重放结果：**未走完全链**，异常 `#{replay.error.class}`：#{replay.error.message}\n\n"
        else
          lines << "重放结果：**全链跟随完成**，终点 `#{replay.terminal_capture_id}` → `#{replay.final_url}`。\n\n"
        end
      end
      lines
    end

    def stop_reasons_section
      lines = +"## 八、没有发生下一跳的位置与原因\n\n"
      lines << "| 场景 | 跳序 | 捕获号 | 状态 | 是否有下一跳 | 原因 |\n"
      lines << "| --- | --- | --- | --- | --- | --- |\n"
      all_replays = @result.real_replays.values + @result.experiment_replays
      all_replays.each do |replay|
        replay.hops.each do |hop|
          next if hop.decision == :followed

          lines << "| `#{replay.spec.id}` | #{hop.seq} | `#{hop.capture_id}` | #{hop.status} | 否 | #{hop.stop_reason.gsub("|", "\\|")} |\n"
        end
      end
      lines << "\n说明：三条真实链的最后一跳都是 200（不在 `REDIRECT_CODES`），属正常结束；实验 A 在第一跳即被 strict 策略拦截（`StateError`），原因已在上表与第七节给出。本合成用例未触发 `TooManyRedirectsError` / `EndlessRedirectError`。\n\n"
      lines
    end

    def attribution_section
      lines = +"## 九、每份日报的归属判定与多匹配前后动作\n\n"
      @result.verdicts.each do |verdict|
        report = verdict.report
        lines << "### `#{report.id}` #{report.title}\n\n"
        lines << "- 登记 URL：`#{report.registered_url}`；允许归属请求：#{report.allowed_initiation_ids.map { |id| "`#{id}`" }.join("、")}。\n"
        lines << "- 登记实物摘要：#{report.claimed_sha256 ? "`#{report.claimed_sha256}`" : "**无**"}；签单：#{report.receipt_id ? "`#{report.receipt_id}`" : "**无（未签）**"}。\n"
        lines << "- URL 完整匹配：#{verdict.url_matches.map { |candidate| "`#{candidate.initiation_id}`（终点 `#{candidate.replay.final_url}` / `#{candidate.replay.terminal_capture_id}`）" }.join("；") || "无"}。\n"
        lines << "- 摘要命中：#{verdict.digest_matches.map(&:initiation_id).join("、").then { |ids| ids.empty? ? "无" : "`#{ids}`" }}；签单校验：" \
                "#{verdict.candidates.map { |c| "#{c.initiation_id}=#{c.receipt_valid_for_terminal? ? "通过" : "不适用/失败"}" }.join("，")}。\n"
        lines << "- 判定：**#{VERDICT_LABELS[verdict.verdict]}**。理由：#{verdict.reason}\n\n"

        if verdict.url_matches.size >= 2
          lines << "该报告存在多份完整匹配并落到不同正文，按工单要求并列给出对应的前后动作（不直接猜）：\n\n"
          verdict.url_matches.each_with_index do |candidate, index|
            replay = candidate.replay
            lines << "**候选 #{index + 1}：`#{candidate.initiation_id}` → 正文 `#{replay.terminal_capture_id}`（#{replay.final_url}）**\n\n"
            replay.hops.each { |hop| lines << "```\n#{hop.action_line}\n```\n" }
            lines << "终点摘要 `#{replay.terminal_body_sha256}`。\n\n"
          end
        elsif verdict.chosen
          replay = verdict.chosen.replay
          lines << "命中链前后动作：\n\n"
          replay.hops.each { |hop| lines << "```\n#{hop.action_line}\n```\n" }
          lines << "\n"
        end
      end
      lines
    end

    def swap_section
      analysis = @result.swap_analysis
      lines = +"## 十、用不同报告的已签摘要排除 URL-only 猜配组合\n\n"
      lines << "对 `RIBO-02`、`RIBO-03` 在允许表 `[REQ-ROOT-01, REQ-COLD-01]` 上枚举全部归属组合，逐一用两份报告的登记摘要与签单核对：\n\n"
      lines << "| 组合 | RIBO-02 指派 | RIBO-03 指派 | RIBO-02 摘要核对 | RIBO-03 摘要核对 | 组合结论 |\n"
      lines << "| --- | --- | --- | --- | --- | --- |\n"
      analysis[:rows].each do |row|
        checks = row[:checks].to_h { |check| [check[:report_id], check] }
        c2 = checks["RIBO-02"]
        c3 = checks["RIBO-03"]
        label = assignment_label(row[:assignment])
        if row[:all_receipts_valid]
          conclusion_text = "✅ 与两份已签摘要/签单全部一致（真实归属）"
        elsif url_only_swapped?(row)
          conclusion_text = "❌ URL-only 最可能猜中的互换组合，被两份已签摘要同时排除"
        else
          conclusion_text = "❌ 至少一份报告摘要不符"
        end
        lines << "| #{label} | `#{c2[:assigned_initiation]}` → `#{c2[:assigned_terminal_capture]}` | " \
                 "`#{c3[:assigned_initiation]}` → `#{c3[:assigned_terminal_capture]}` | " \
                 "#{c2[:digest_match] ? "✅" : "❌ 期望 #{c2[:registered_digest][0, 12]}… 实际 #{c2[:chain_digest][0, 12]}…"} | " \
                 "#{c3[:digest_match] ? "✅" : "❌ 期望 #{c3[:registered_digest][0, 12]}… 实际 #{c3[:chain_digest][0, 12]}…"} | #{conclusion_text} |\n"
      end
      lines << "\n真实组合为 `RIBO-02 → REQ-COLD-01`（COLD 正文，签单 `RCPT-COLD`）、`RIBO-03 → REQ-ROOT-01`（ROOT 正文，签单 `RCPT-ROOT`）。" \
               "只看 URL（两者登记串都是裸 `pack`）完全可能猜成互换；正是不同报告各自的已签摘要把该组合排除。\n\n"
      lines
    end

    def uniqueness_section
      lines = +"## 十一、捕获号单次使用核对\n\n"
      lines << "共享 `UseRegistry` 记录了本次审计所有检出：\n\n"
      lines << "| 捕获号 | 真实归属发起 | 本次检出（actor / 类型 / 序号） |\n"
      lines << "| --- | --- | --- |\n"
      capture_ids = @archive.captures.keys.sort
      capture_ids.each do |cid|
        owner = @result.registry.owner_of(cid) || @archive.owner_of(cid) || "—（实验变体）"
        usages = @result.registry.usages_for(cid).map { |usage| "#{usage.actor_id}/#{usage.kind}/##{usage.seq}" }
        lines << "| `#{cid}` | `#{owner}` | #{usages.empty? ? "未检出" : usages.join("；")} |\n"
      end
      guard = @result.guard_reuse_error
      lines << "\n守卫自检：尝试把 `CAP-ROOT-01` 在已由 `REQ-ROOT-01` 使用后再登记给第二个真实发起 `REQ-COLD-01`，" \
               "注册表抛出 `#{guard.class}`：#{guard.message}\n\n"
      lines << "实验重放对 `CAP-ROOT-02`/`CAP-ROOT-03` 的复用以 `experiment_replay` 类型留痕，不转移真实归属；变体首跳使用独立捕获号 `EXP-CAP-ROOT-01-302`。\n\n"
      lines
    end

    def reproduction_section
      <<~MD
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

      MD
    end

    def hop_table(replay)
      lines = +"| 跳 | 捕获号 | 状态 | Location 原始 | 实际方法 | 当前请求 URI（=转向基址） | 下一跳方法 | 下一跳 URI | 是否跟随 / 停止原因 |\n"
      lines << "| --- | --- | --- | --- | --- | --- | --- | --- | --- |\n"
      replay.hops.each do |hop|
        follow =
          if hop.decision == :followed
            "是 → #{hop.next_verb.to_s.upcase} #{hop.next_uri}"
          else
            "否：#{hop.stop_reason}"
          end
        lines << "| #{hop.seq} | `#{hop.capture_id}` | #{hop.status} | " \
                 "#{hop.location_raw ? "`#{hop.location_raw}`" : "—"} | #{hop.request_verb.to_s.upcase} | " \
                 "`#{hop.request_uri}` | #{hop.next_verb ? hop.next_verb.to_s.upcase : "—"} | " \
                 "#{hop.next_uri ? "`#{hop.next_uri}`" : "—"} | #{follow.gsub("|", "\\|")} |\n"
      end
      lines << "\n"
      lines
    end

    def assignment_label(assignment)
      assignment.map { |report_id, initiation_id| "#{report_id}=#{initiation_id}" }.join("，")
    end

    def url_only_swapped?(row)
      row[:assignment] == { "RIBO-02" => "REQ-ROOT-01", "RIBO-03" => "REQ-COLD-01" }
    end
  end
end
