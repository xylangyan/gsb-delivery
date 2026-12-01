# frozen_string_literal: true

require_relative "../../reconcile/lib/reconcile"

describe "GSB1109-PERSONAL-43866 收件对照（reconcile 包入口冒烟）" do
  let(:reconcile_root) { File.expand_path("../../reconcile", __dir__) }

  def engine_result(case_rel)
    bundle = Reconcile::CaseBundle.new(File.join(reconcile_root, "input", "cases", case_rel))
    Reconcile::Engine.run(bundle)
  end

  it "证据不全最小样：两份过程 A-B-N / A-N-B，甲仅可肯定 A" do
    result = engine_result(File.join("minimal-ambiguous", "case.rev1.json"))
    expect(result["processes"].map { |process| process["signature"] }).to eq(["A-B-N", "A-N-B"])
    jia = result["attribution"]["work_orders"].find { |wo| wo["work_order_id"] == "WO-JIA" }
    expect(jia["confirmed_warehouses"]).to eq(["A"])
    expect(jia["possible_warehouses"]).to eq(%w[A B])
    gap = result["gaps"].find { |item| item["gap_id"] == "GAP-TOPO-RECEIPT-01" }
    expect(gap["window_ids"]).to eq(["W1"])
    expect(gap["affected_attempt_ids"]).to eq(%w[ATT-JIA-2 ATT-YI-1])
  end

  it "回执完整对照：甲 A/B 均可肯定，乙可肯定未入队" do
    result = engine_result(File.join("minimal-strong", "case.json"))
    expect(result["processes"].first["signature"]).to eq("A-B-N")
    jia = result["attribution"]["work_orders"].find { |wo| wo["work_order_id"] == "WO-JIA" }
    yi = result["attribution"]["work_orders"].find { |wo| wo["work_order_id"] == "WO-YI" }
    expect(jia["confirmed_warehouses"]).to eq(%w[A B])
    expect(yi["confirmed_no_delivery"]).to be(true)
  end

  it "canonical 对照报告已生成且包含两份过程" do
    report = File.join(reconcile_root, "reviews", "REV-GSB1109-43866-001", "reconciliation.md")
    skip "请先运行 reconcile/scripts/demo.sh 生成报告" unless File.file?(report)

    markdown = File.read(report)
    expect(markdown).to include("P1：甲（甲-重试1→A、甲-重试2→B）")
    expect(markdown).to include("P2：甲（甲-重试1→A、甲-重试2→无队列）")
  end
end
