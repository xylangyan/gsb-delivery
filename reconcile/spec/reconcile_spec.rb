# frozen_string_literal: true

require "json"
require "fileutils"
require "tmpdir"
require "open3"
require "rbconfig"

require_relative "../lib/reconcile"

RECONCILE_ROOT = File.expand_path("..", __dir__)
CASES_DIR = File.join(RECONCILE_ROOT, "input", "cases")
BIN_PATH = File.join(RECONCILE_ROOT, "bin", "reconcile")
RUBY_BIN = RbConfig.ruby

def run_engine(case_relative_path)
  bundle = Reconcile::CaseBundle.new(File.join(CASES_DIR, case_relative_path))
  Reconcile::Engine.run(bundle)
end

def work_order(result, work_order_id)
  result["attribution"]["work_orders"].find { |wo| wo["work_order_id"] == work_order_id }
end

describe "RabbitMQ 路由切换收件对照" do
  describe "最小样·证据不全版（case.rev1，仅 HO-001）" do
    let(:result) { run_engine(File.join("minimal-ambiguous", "case.rev1.json")) }

    it "枚举拓扑相容世界并筛出恰好两份满足全部观测的投递过程" do
      expect(result["topology_resolution"]["worlds_total"]).to eq(12)
      expect(result["processes"].map { |process| process["signature"] }).to eq(["A-B-N", "A-N-B"])
    end

    it "每份过程都让三次尝试共享同一全局拓扑时间线" do
      result["processes"].each do |process|
        expect(process["deliveries"].map { |delivery| delivery["attempt_id"] }).to eq(
          %w[ATT-JIA-1 ATT-JIA-2 ATT-YI-1]
        )
        process["observation_checks"].each do |check|
          expect(check["ok"]).to be(true), "检查 #{check["check_id"]} 未通过: #{check.inspect}"
        end
      end
    end

    it "两条主路同时有效时甲第一次只计 A 队列一份（不按两条绑定计两件）" do
      p1 = result["processes"].find { |process| process["process_id"] == "P1" }
      jia_first = p1["deliveries"].find { |delivery| delivery["attempt_id"] == "ATT-JIA-1" }
      expect(jia_first["outcome_code"]).to eq("A")
      expect(jia_first["warehouse"]).to eq("A")
      expect(jia_first["queue_id"]).to eq("Q-A")
      expect(jia_first["via_routes"]).to eq(%w[MAIN-1 MAIN-2])
    end

    it "过程 P1 是甲两次分落主路与备用、乙成为无主返回" do
      p1 = result["processes"].find { |process| process["process_id"] == "P1" }
      outcomes = p1["deliveries"].to_h { |delivery| [delivery["attempt_id"], delivery["outcome_code"]] }
      expect(outcomes).to eq("ATT-JIA-1" => "A", "ATT-JIA-2" => "B", "ATT-YI-1" => "N")
      return_link = p1["return_assignments"].find { |assignment| assignment["return_id"] == "RET-0001" }
      expect(return_link["attempt_id"]).to eq("ATT-YI-1")
      expect(return_link["correlation"]).to eq("constraint_assigned_by_elimination")
    end

    it "过程 P2 是甲只进 A、甲第二次为返回、乙进 B" do
      p2 = result["processes"].find { |process| process["process_id"] == "P2" }
      outcomes = p2["deliveries"].to_h { |delivery| [delivery["attempt_id"], delivery["outcome_code"]] }
      expect(outcomes).to eq("ATT-JIA-1" => "A", "ATT-JIA-2" => "N", "ATT-YI-1" => "B")
      return_link = p2["return_assignments"].find { |assignment| assignment["return_id"] == "RET-0001" }
      expect(return_link["attempt_id"]).to eq("ATT-JIA-2")
    end

    it "只能肯定甲在 A 仓收到一件，B 仓归属保持歧义" do
      jia = work_order(result, "WO-JIA")
      expect(jia["confirmed_warehouses"]).to eq(["A"])
      expect(jia["possible_warehouses"]).to eq(%w[A B])
      second = jia["per_attempt"].find { |attempt| attempt["attempt_id"] == "ATT-JIA-2" }
      expect(second["fixed"]).to be(false)
      expect(second["outcome_codes"].sort).to eq(%w[B N])
    end

    it "乙没有任何可肯定的仓归属" do
      yi = work_order(result, "WO-YI")
      expect(yi["confirmed_warehouses"]).to eq([])
      expect(yi["possible_warehouses"]).to eq(["B"])
      expect(yi["confirmed_no_delivery"]).to be(false)
    end

    it "A=1/B=1 已验账量在两份过程中都恰好对上" do
      result["warehouse_reconciliation"].each do |row|
        expect(row["account_count"]).to eq(1)
        row["per_process_counts"].each { |item| expect(item["delivery_count"]).to eq(1) }
      end
      a_row = result["warehouse_reconciliation"].find { |row| row["warehouse"] == "A" }
      b_row = result["warehouse_reconciliation"].find { |row| row["warehouse"] == "B" }
      expect(a_row["confirmed_owner_labels"]).to eq(["甲"])
      expect(b_row["ambiguous_owner_labels"]).to eq(%w[甲 乙])
    end

    it "缺口清单列出 W1 与核不过的两次重试及无关联返回" do
      topo_gap = result["gaps"].find { |gap| gap["gap_id"] == "GAP-TOPO-RECEIPT-01" }
      expect(topo_gap["window_ids"]).to eq(["W1"])
      expect(topo_gap["affected_attempt_ids"]).to eq(%w[ATT-JIA-2 ATT-YI-1])
      expect(topo_gap["affected_retry_labels"]).to eq(%w[甲-重试2 乙-重试1])
      expect(topo_gap["missing_step_ids"]).to eq(%w[STEP-BIND-BACKUP STEP-UNBIND-BACKUP])

      return_gap = result["gaps"].find { |gap| gap["gap_id"] == "GAP-RETURN-CORR-RET-0001" }
      expect(return_gap["window_ids"]).to eq(["W1"])
      expect(return_gap["candidate_attempt_ids"]).to eq(%w[ATT-JIA-2 ATT-YI-1])
    end

    it "未独立验证的 W-UNVERIFIED 账被排除且不作为约束" do
      expect(result["accounts"]["adopted_constraints"].map { |account| account["account_id"] })
        .to eq(%w[QA-W1-A QA-W1-B])
      excluded = result["accounts"]["excluded_unverified"].map { |account| account["account_id"] }
      expect(excluded).to include("QA-WUV-A", "QA-WUV-B")
      unverified_gap = result["gaps"].find { |gap| gap["gap_id"] == "GAP-ACCOUNT-UNVERIFIED-W-UNVERIFIED" }
      expect(unverified_gap).not_to be_nil
      expect(unverified_gap["affected_attempt_ids"]).to eq([])
    end

    it "报告同时附上两份过程与缺口清单" do
      review_meta = { "review_id" => "TEST-REV-001", "based_on" => nil }
      markdown = Reconcile::Report.render(review_meta, result)
      expect(markdown).to include("收件对照复核报告")
      expect(markdown).to include("P1：甲（甲-重试1→A、甲-重试2→B）")
      expect(markdown).to include("P2：甲（甲-重试1→A、甲-重试2→无队列）")
      expect(markdown).to include("GAP-TOPO-RECEIPT-01")
      expect(markdown).to include("本地重复核查")
    end
  end

  describe "完整回执对照用例（minimal-strong）" do
    let(:result) { run_engine(File.join("minimal-strong", "case.json")) }

    it "回执锚定唯一过程并确认甲 A/B 两仓各一次" do
      expect(result["topology_resolution"]["worlds_total"]).to eq(1)
      expect(result["processes"].size).to eq(1)
      expect(result["processes"].first["signature"]).to eq("A-B-N")

      jia = work_order(result, "WO-JIA")
      expect(jia["confirmed_warehouses"]).to eq(%w[A B])
      expect(jia["verdict"]).to include("A、B 两仓各收到一件")

      yi = work_order(result, "WO-YI")
      expect(yi["confirmed_no_delivery"]).to be(true)
      yi_first = yi["per_attempt"].first
      expect(yi_first["fixed"]).to be(true)
      expect(yi_first["outcome_codes"]).to eq(["N"])

      assignment = result["processes"].first["return_assignments"].first
      expect(assignment["return_id"]).to eq("RET-0001")
      expect(assignment["attempt_id"]).to eq("ATT-YI-1")
    end
  end

  describe "审阅台账与晚补区间增量重核" do
    it "保留旧审阅号结果，只重核新增 W2 并通过哈希链校验" do
      Dir.mktmpdir do |workdir|
        store = Reconcile::ReviewStore.new(workdir)
        rev1_case = File.join(CASES_DIR, "minimal-ambiguous", "case.rev1.json")
        rev2_case = File.join(CASES_DIR, "minimal-ambiguous", "case.rev2.json")

        first = store.create_review(case_path: rev1_case, review_id: "REV-T-001")
        old_result_bytes = File.binread(first[:result_path])
        old_report_bytes = File.binread(first[:report_path])

        second = store.create_review(
          case_path: rev2_case,
          review_id: "REV-T-002",
          based_on: "REV-T-001"
        )

        expect(File.binread(first[:result_path])).to eq(old_result_bytes)
        expect(File.binread(first[:report_path])).to eq(old_report_bytes)

        incremental = second[:result]["incremental"]
        scope = incremental["recheck_scope"]
        expect(scope["base_review_id"]).to eq("REV-T-001")
        expect(scope["added_handoff_ids"]).to eq(["HO-002"])
        expect(scope["windows_added"]).to eq(["W2"])
        expect(scope["windows_rechecked"]).to eq(["W2"])
        expect(scope["warehouses_affected"]).to eq(%w[A B])
        expect(scope["publisher_changed"]).to be(false)
        expect(scope["topology_changed"]).to be(false)

        jia_carry = incremental["carried_forward"].find { |item| item["subject"].include?("甲") }
        expect(jia_carry["carried_forward"]).to be(true)
        process_carry = incremental["carried_forward"].find { |item| item["subject"].include?("过程集合") }
        expect(process_carry["carried_forward"]).to be(true)

        w2 = incremental["new_window_results"].first
        expect(w2["window_id"]).to eq("W2")
        expect(w2["warehouses"].map { |warehouse| [warehouse["warehouse"], warehouse["count"]] })
          .to contain_exactly(["A", 3], ["B", 1])

        verification = store.verify
        expect(verification[:ok]).to be(true), verification[:problems].join("; ")
        expect(store.load_review("REV-T-001")["based_on"]).to be_nil
        expect(store.load_review("REV-T-002")["based_on"]).to eq("REV-T-001")

        expect do
          store.create_review(case_path: rev1_case, review_id: "REV-T-001")
        end.to raise_error(Reconcile::InputError, /不可改写/)
      end
    end
  end

  describe "CLI" do
    it "run、recheck、verify 端到端可重复执行" do
      Dir.mktmpdir do |workdir|
        rev1 = File.join(CASES_DIR, "minimal-ambiguous", "case.rev1.json")
        rev2 = File.join(CASES_DIR, "minimal-ambiguous", "case.rev2.json")

        out1, status1 = Open3.capture2e(RUBY_BIN, BIN_PATH, "run", "--case", rev1,
                                        "--review-id", "CLI-001", "--workdir", workdir)
        expect(status1.success?).to be(true), out1
        report_path = File.join(workdir, "reviews", "CLI-001", "reconciliation.md")
        expect(File.file?(report_path)).to be(true)
        expect(File.read(report_path)).to include("满足全部观测的实际投递过程")

        out2, status2 = Open3.capture2e(RUBY_BIN, BIN_PATH, "recheck", "--case", rev2,
                                        "--base-review", "CLI-001", "--review-id", "CLI-002",
                                        "--workdir", workdir)
        expect(status2.success?).to be(true), out2
        expect(File.read(File.join(workdir, "reviews", "CLI-002", "reconciliation.md")))
          .to include("晚补区间账后的增量重核")

        out3, status3 = Open3.capture2e(RUBY_BIN, BIN_PATH, "verify", "--workdir", workdir)
        expect(status3.success?).to be(true), out3
        expect(out3).to include("台账校验通过")
      end
    end

    it "recheck 缺少旧审阅号时拒绝执行" do
      out, status = Open3.capture2e(RUBY_BIN, BIN_PATH, "recheck",
                                    "--case", File.join(CASES_DIR, "minimal-ambiguous", "case.rev2.json"),
                                    "--review-id", "CLI-BAD")
      expect(status.exitstatus).to eq(2)
      expect(out).to include("需要 --base-review")
    end
  end

  describe "已交付的 canonical 审阅产物" do
    it "REV-GSB1109-43866-001 报告与结果包含题面要求的全部要素" do
      report = File.join(RECONCILE_ROOT, "reviews", "REV-GSB1109-43866-001", "reconciliation.md")
      result_path = File.join(RECONCILE_ROOT, "reviews", "REV-GSB1109-43866-001", "result.json")
      skip "canonical 产物尚未生成" unless File.file?(report) && File.file?(result_path)

      markdown = File.read(report)
      expect(markdown).to include("REV-GSB1109-43866-001")
      expect(markdown).to include("P1：甲（甲-重试1→A、甲-重试2→B）")
      expect(markdown).to include("P2：甲（甲-重试1→A、甲-重试2→无队列）")
      expect(markdown).to include("GAP-TOPO-RECEIPT-01")
      expect(markdown).to include("甲-重试2")
      expect(markdown).to include("乙-重试1")

      result = JSON.parse(File.read(result_path))
      expect(result["processes"].map { |p| p["signature"] }).to eq(["A-B-N", "A-N-B"])
    end
  end
end
