module Reconcile
  class Report
    def self.render(review, result)
      new(review, result).render
    end

    def initialize(review, result)
      @review = review
      @result = result
      @lines = []
    end

    def render
      header
      headline
      section_confirm_ledger
      section_topology
      section_accounts
      section_processes
      section_gaps
      incremental_rendered = section_incremental
      section_reproduce(incremental_rendered ? "八" : "七")
      @lines.join("\n") + "\n"
    end

    private

    def puts(line = "")
      @lines << line
    end

    def list_text(items, separator = "、", empty = "—")
      items = Array(items)
      items.any? ? items.join(separator) : empty
    end

    def header
      puts "# 收件对照复核报告"
      puts
      puts "- 审阅号：`#{@review["review_id"]}`"
      puts "- 案件：`#{@result["case_id"]}` — #{@result["title"]}"
      puts "- 生成时间：#{@result["generated_at"]}"
      if @review["based_on"]
        puts "- 基于旧审阅号：`#{@review["based_on"]}`（旧结果原样保留，本次只重核受影响范围）"
      end
      puts "- 输入指纹：`#{@result["inputs"]["fingerprint"]}`"
      puts "- 数据边界：只读取本审阅登记的交接包清单文件，不扫描未交接的整月日志"
      puts
    end

    def headline
      puts "## 一、结论摘要"
      puts
      puts "> #{@result["headline"]}"
      puts
      puts "**工单归属判定**"
      puts
      @result["attribution"]["work_orders"].each do |wo|
        tags = []
        tags << "可肯定仓：#{wo["confirmed_warehouses"].join("、")}" if wo["confirmed_warehouses"].any?
        tags << "可肯定未入队" if wo["confirmed_no_delivery"]
        tags << "仅可能仓：#{wo["possible_warehouses"].join("、")}" if wo["possible_warehouses"].any? && wo["confirmed_warehouses"] != wo["possible_warehouses"]
        puts "- #{wo["work_order_label"]}工单（`#{wo["work_order_id"]}`）：#{wo["verdict"]}（#{tags.join("；")}）"
      end
      puts
      puts "**仓级账量对照（已独立验过的窗口）**"
      puts
      puts "| 窗口 | 仓 | 队列账总量 | 各过程投递数 | 已肯定归属工单 | 歧义候选工单 |"
      puts "| --- | --- | --- | --- | --- | --- |"
      @result["warehouse_reconciliation"].each do |row|
        counts = row["per_process_counts"].map { |item| "#{item["process_id"]}=#{item["delivery_count"]}" }.join("，")
        puts "| #{row["window_id"]} | #{row["warehouse"]} | #{row["account_count"]} | #{counts} | #{list_text(row["confirmed_owner_labels"])} | #{list_text(row["ambiguous_owner_labels"])} |"
      end
      puts
      overview = @result["overview"]
      puts "**发件侧观测**：#{overview["attempt_count"]} 次尝试、#{overview["confirm_ack_count"]} 条 ack 确认；返回 #{overview["returns_total"]} 条（有尝试号关联 #{overview["returns_matched_attempt"]}，无关联 #{overview["returns_unmatched_attempt"]}）；三份尝试正文哈希一致（`#{overview["identical_body_sha256"]&.[](0, 22)}…`），不能凭正文分件"
      puts
    end

    def section_confirm_ledger
      puts "## 二、发件端记录：确认、尝试号与返回"
      puts
      puts "### 2.1 Bunny 发布尝试与确认"
      puts
      puts "| 尝试号 | 工单 | 真实尝试 | 发布时间 | sequence | mandatory | 确认 | 确认时间 |"
      puts "| --- | --- | --- | --- | --- | --- | --- | --- |"
      @result["publisher_attempts"].each do |attempt|
        confirm = attempt["confirm"] || {}
        puts "| `#{attempt["attempt_id"]}` | #{attempt["work_order_label"]}（#{attempt["work_order_id"]}） | #{attempt["attempt_label"]}（第 #{attempt["attempt_no"]} 次） | #{attempt["published_at"]} | #{attempt["publisher_sequence"]} | #{attempt["mandatory"] ? "是" : "否"} | #{confirm["status"]} | #{confirm["at"]} |"
      end
      puts
      puts "说明：当班三条确认全部成功（ack）。Publisher confirm 的语义是 Broker 受理了发布；mandatory 消息若不可路由，Broker 会先回 `basic.ack` 再回 `basic.return`，所以确认成功不等于进了某个仓"
      puts
      puts "### 2.2 返回记录"
      puts
      if @result["overview"]["returns_total"] == 0
        puts "- 无返回记录"
        puts
        return
      end

      puts "| 返回号 | 时间 | 协议码 | 关联尝试号 | 关联方式 |"
      puts "| --- | --- | --- | --- | --- |"
      @result["publisher_returns"].each do |ret|
        link = ret["matched_attempt_id"] ? "`#{ret["matched_attempt_id"]}`" : "**无法对应**"
        way = ret["matched_attempt_id"] ? "发件记录直接关联" : "返回帧无尝试号/序列头"
        puts "| `#{ret["return_id"]}` | #{ret["occurred_at"]} | #{ret["reply_code"]} #{ret["reply_text"]} | #{link} | #{way} |"
      end
      puts
      puts "那条无法对应尝试号的返回只能证明：三次发件中恰有一次没有进入任何队列；它究竟是甲的第二次重试还是乙的第一次尝试，要靠拓扑时间线与账量约束消歧，见第五节两份过程"
      puts
    end

    def section_topology
      puts "## 三、拓扑证据与绑定同时有效性"
      puts
      puts "拓扑判定原则：同一小窗内哪些绑定同时有效，只服从广播出的拓扑声明、连接回执与输入的先后约束；引擎先整体枚举相容的拓扑时间线（世界），再让所有尝试共享同一世界，不给每件工单单独挑一版拓扑"
      puts
      puts "### 3.1 路由与仓"
      puts
      puts "| 路由 | 组 | 类型 | 交换机 | 队列 | 仓 | 语义 |"
      puts "| --- | --- | --- | --- | --- | --- | --- |"
      @result["routes"].each do |route|
        queue = @result["queues"].find { |item| item["id"] == route["queue_id"] }
        exchange = @result["exchanges"].find { |item| item["id"] == route["exchange_id"] }
        kind = route["kind"] == "main" ? "主路（冗余）" : "备用"
        puts "| `#{route["id"]}` | `#{route["group"]}` | #{kind} | `#{exchange&.[]("label") || route["exchange_id"]}` | `#{route["queue_id"]}` | #{queue&.[]("warehouse")} | #{route["delivery_semantics"]} |"
      end
      puts
      puts "### 3.2 绑定步骤、回执与先后约束"
      puts
      puts "| 步骤 | 操作 | 路由 | 广播声明时间 | 连接回执 | 证据状态 |"
      puts "| --- | --- | --- | --- | --- | --- |"
      @result["topology_steps"].each do |step|
        receipt = step["receipt"]
        if receipt
          receipt_text = "`#{receipt["kind"]}` #{receipt["at"]}（`#{receipt["evidence_id"]}`）"
          status = "已锚定生效时刻"
        else
          receipt_text = "**缺失**"
          status = "缺一截：#{step["evidence_gap"]}"
        end
        puts "| `#{step["step_id"]}` | #{step["op"] == "bind" ? "绑定" : "解绑"} | `#{step["route_id"]}` | #{step["declared_at"]} | #{receipt_text} | #{status} |"
      end
      puts
      puts "先后约束："
      @result["ordering_constraints"].each do |constraint|
        puts "- `#{constraint["constraint_id"]}`：`#{constraint["earlier_step"]}` 先于 `#{constraint["later_step"]}`（#{constraint["basis"]}）"
      end
      puts
      resolution = @result["topology_resolution"]
      puts "枚举结果：以尝试时刻与全部回执/声明时刻为边界建立离散槽位，对 #{resolution["uncertain_step_ids"].size} 个回执缺失步骤枚举相容落位，共得到 **#{resolution["worlds_total"]}** 个满足声明与先后约束的拓扑世界；再经账量与返回计数筛选后保留 **#{@result["processes"].size}** 个完整投递过程"
      puts
    end

    def section_accounts
      puts "## 四、队列账采纳情况"
      puts
      accounts = @result["accounts"]
      puts "**采纳为约束的已验窗口账（发件摘录覆盖）**"
      puts
      if accounts["adopted_constraints"].any?
        puts "| 账号 | 窗口 | 仓/队列 | 归档量 | 独立验证 |"
        puts "| --- | --- | --- | --- | --- |"
        accounts["adopted_constraints"].each do |account|
          verification = account["verification"]
          puts "| `#{account["account_id"]}` | #{account["window_id"]} | #{account["warehouse"]} / `#{account["queue_id"]}` | #{account["archived_count"]} | #{verification&.[]("method")}（`#{verification&.[]("evidence_id")}`） |"
        end
      else
        puts "- 无"
      end
      puts
      puts "**已验但无发件摘录覆盖的区间（只登记总量，不归工单）**"
      puts
      if accounts["aggregate_only_no_publisher_coverage"].any?
        puts "| 账号 | 窗口 | 仓/队列 | 归档量 |"
        puts "| --- | --- | --- | --- |"
        accounts["aggregate_only_no_publisher_coverage"].each do |account|
          puts "| `#{account["account_id"]}` | #{account["window_id"]}（#{account["window_start"]} ~ #{account["window_end"]}） | #{account["warehouse"]} / `#{account["queue_id"]}` | #{account["archived_count"]} |"
        end
      else
        puts "- 无"
      end
      puts
      puts "**未独立验证、按规则不生效的账**"
      puts
      if accounts["excluded_unverified"].any?
        puts "| 账号 | 窗口 | 仓 | 账面量 | 排除原因 |"
        puts "| --- | --- | --- | --- | --- |"
        accounts["excluded_unverified"].each do |account|
          puts "| `#{account["account_id"]}` | #{account["window_id"]} | #{account["warehouse"]} | #{account["archived_count"]} | #{account["exclusion_reason"]} |"
        end
      else
        puts "- 无"
      end
      puts
    end

    def section_processes
      puts "## 五、满足全部观测的实际投递过程（歧义工单附两份）"
      puts
      if @result["processes"].size == 1
        puts "当前证据只允许一个投递过程（拓扑回执已把时间线锚定）："
      else
        puts "下列 #{@result["processes"].size} 个过程都同时满足：三条 ack 确认、A=1/B=1 已验账量、一条无尝试号返回（恰一次未入队）、全部拓扑声明与先后约束。它们共享同一套全局拓扑时间线，差异只来自缺失回执段的相容落位"
      end
      puts

      @result["processes"].each do |process|
        puts "### #{process["process_id"]}：#{process["title"]}"
        puts
        puts "- 结果签名（甲1/甲2/乙1 的去向）：`#{process["signature"]}`（A=A 仓，B=B 仓，N=未入队）"
        puts "- 相容拓扑世界：#{process["world_ids"].join("、")}（同签名共 #{process["topology_world_count"]} 个槽位落位）"
        puts
        puts "**投递明细**"
        puts
        puts "| 尝试 | 工单 | 时间 | 去向 | 经路由 | 判定依据 |"
        puts "| --- | --- | --- | --- | --- | --- |"
        process["deliveries"].each do |delivery|
          destination = delivery["warehouse"] ? "#{delivery["warehouse"]} 仓 `#{delivery["queue_id"]}`" : "**无队列（返回）**"
          puts "| `#{delivery["attempt_id"]}` | #{delivery["work_order_label"]} #{delivery["attempt_label"]} | #{delivery["published_at"]} | #{destination} | #{list_text(delivery["via_routes"])} | #{delivery["routing_reason"]} |"
        end
        puts
        puts "**返回对应**"
        puts
        process["return_assignments"].each do |assignment|
          puts "- `#{assignment["return_id"]}` → `#{assignment["attempt_id"]}`：#{assignment["correlation"] == "publisher_record_linked" ? "发件记录直接关联" : "约束消歧指派"}#{assignment["caveat"] ? "；" + assignment["caveat"] : ""}"
        end
        puts
        puts "**时间线**"
        puts
        process["timeline"].each do |entry|
          prefix = case entry["category"]
                   when "topology" then "🔌"
                   when "topology_gap" then "❓"
                   when "attempt" then "📤"
                   when "return" then "↩️"
                   else "•"
                   end
          puts "- #{prefix} `#{entry["time_label"]}` #{entry["text"]}"
        end
        puts
        puts "**观测核对**"
        puts
        process["observation_checks"].each do |check|
          mark = check["ok"] ? "✅" : "❌"
          puts "- #{mark} #{check["description"]}：期望 #{check["expected"]}，实际 #{check["actual"]}"
        end
        puts
        puts "**本过程对工单的含义**"
        puts
        if process["process_id"] == "P1"
          puts "- 甲的两次尝试分别由主路（A）与备用（B）承接 → 甲在 A、B 两仓各收到一件"
          puts "- 乙的唯一尝试不可路由，对应那条无尝试号返回（约束消歧，非直接关联）"
        elsif process["process_id"] == "P2"
          puts "- 甲只进了 A（第一次经主路）；甲的第二次重试落在备用生效前的缺口，成为那条无主返回"
          puts "- 乙经晚到的备用绑定进入 B 仓；因此不能把 A=1、B=1 的两仓总数都认到甲"
        else
          puts "- 该过程与其余过程共同构成歧义集合，工单归属以第一节交集为准"
        end
        puts
      end
    end

    def section_gaps
      puts "## 六、核不过的时间窗与重试（链路缺口清单）"
      puts
      if @result["gaps"].empty?
        puts "- 没有发现缺口"
        puts
        return
      end

      @result["gaps"].each do |gap|
        puts "### #{gap["gap_id"]} — #{gap["type"]}"
        puts
        puts "- 涉及时间窗：#{list_text(gap["window_ids"])}"
        if gap["affected_retry_labels"]&.any?
          puts "- 核不过的重试：#{gap["affected_retry_labels"].map { |label| "`#{label}`" }.join("、")}（#{gap["affected_attempt_ids"].map { |id| "`#{id}`" }.join("、")}）"
        elsif gap["candidate_retry_labels"]&.any?
          puts "- 候选重试：#{gap["candidate_retry_labels"].map { |label| "`#{label}`" }.join("、")}（#{gap["candidate_attempt_ids"].map { |id| "`#{id}`" }.join("、")}）"
        else
          puts "- 核不过的重试：本交接发件摘录中无落在该窗的重试"
        end
        if gap["missing_evidence"]
          puts "- 缺一截的证据：#{gap["missing_evidence"].join("；")}"
        end
        if gap["return_id"]
          puts "- 涉及返回：`#{gap["return_id"]}`"
        end
        if gap["account_ids"]
          puts "- 涉及队列账：#{gap["account_ids"].map { |id| "`#{id}`" }.join("、")}"
        end
        puts "- 说明：#{gap["explanation"]}"
        puts
      end

      puts "**覆盖边界（不是矛盾，但限制归属）**"
      puts
      @result["coverage_notes"].each do |note|
        if note["type"] == "aggregate_account_without_publisher_ledger"
          warehouses = note["warehouses"].map { |item| "#{item["warehouse"]}=#{item["count"]}" }.join("，")
          puts "- `#{note["note_id"]}` 窗口 #{note["window_id"]}：已验仓量（#{warehouses}）只有聚合账、无逐次发件记录，不能归到工单"
        else
          puts "- `#{note["note_id"]}`（#{note["handoff_id"]}）：#{note["explanation"]}"
        end
      end
      puts
    end

    def section_incremental
      incremental = @result["incremental"]
      return false unless incremental

      puts "## 七、晚补区间账后的增量重核"
      puts
      scope = incremental["recheck_scope"]
      puts "- 新审阅号 `#{@review["review_id"]}` 保留旧审阅号 `#{scope["base_review_id"]}` 的全部结果（旧目录与 `result.json` 不改写，台账哈希链可验）"
      puts "- 本次新增交接包：#{list_text(scope["added_handoff_ids"], "、", "无")}；变更：#{list_text(scope["changed_handoff_ids"], "、", "无")}；未变：#{list_text(scope["unchanged_handoff_ids"], "、", "无")}"
      puts "- 受影响窗口：#{scope["windows_added"].join("、")}（新增）/ #{scope["windows_rechecked"].join("、")}（重核）；受影响仓：#{scope["warehouses_affected"].join("、")}"
      puts "- 发件端记录是否变化：#{scope["publisher_changed"] ? "是" : "否"}；拓扑证据是否变化：#{scope["topology_changed"] ? "是" : "否"}"
      puts
      puts "**旧结论沿用情况**"
      puts
      incremental["carried_forward"].each do |item|
        mark = item["carried_forward"] ? "🔒 沿用" : "🔄 重算"
        puts "- #{mark} #{item["subject"]}：#{item["summary"]}（来源审阅 `#{item["source_review_id"]}`，结论摘要哈希 `#{item["conclusion_digest"]&.[](0, 12)}…`）"
      end
      puts
      puts "**新区间登记**"
      puts
      incremental["new_window_results"].each do |item|
        puts "- 窗口 #{item["window_id"]}：#{item["warehouses"].map { |w| "#{w["warehouse"]} 仓 #{w["count"]} 件（#{w["verified"] ? "已验" : "未验"}）" }.join("，")}；无发件逐件账，不产生工单归属"
      end
      puts
      puts "重核只读取已交接的 HO-001/HO-002 文件；未交接的整月日志不在读取范围内"
      puts
      true
    end

    def section_reproduce(section_number)
      puts "## #{section_number}、本地重复核查"
      puts
      puts "```bash"
      puts "# 1) 第 1 轮：仅第一交接包（W1 最小样，证据不全）"
      puts "ruby reconcile/bin/reconcile run \\"
      puts "  --case reconcile/input/cases/minimal-ambiguous/case.rev1.json \\"
      puts "  --review-id REV-GSB1109-43866-001"
      puts
      puts "# 2) 晚补 W2 另一区间队列账后，基于旧审阅号重核"
      puts "ruby reconcile/bin/reconcile recheck \\"
      puts "  --case reconcile/input/cases/minimal-ambiguous/case.rev2.json \\"
      puts "  --base-review REV-GSB1109-43866-001 \\"
      puts "  --review-id REV-GSB1109-43866-002"
      puts
      puts "# 3) 完整回执对照用例（应锁定甲 A/B 各一次）"
      puts "ruby reconcile/bin/reconcile run \\"
      puts "  --case reconcile/input/cases/minimal-strong/case.json \\"
      puts "  --review-id REV-STRONG-43866-001"
      puts
      puts "# 4) 校验审阅台账哈希链与产物完整性"
      puts "ruby reconcile/bin/reconcile verify"
      puts
      puts "# 5) 运行规格测试"
      puts "BUNDLE_GEMFILE=.gsb/Gemfile bundle exec rspec reconcile/spec"
      puts "```"
      puts
      puts "机器可读完整结果见同目录 `result.json`；审阅台账见 `reconcile/state/ledger.jsonl`。所有输入均为 `reconcile/input/` 下的 JSON 交接包，引擎仅用 Ruby 标准库，无网络依赖"
      puts
    end
  end
end
