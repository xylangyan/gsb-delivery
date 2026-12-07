#!/usr/bin/env ruby
# frozen_string_literal: true

# End-to-end dispatch-desk run for GSB1109-PERSONAL-60178.
#
#   BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby dispatch/run_demo.rb
#
# Produces dispatch/output/: report.md, plan.json and the real ZipKit ZIP
# artifacts used by the report. All naming decisions go through the real
# frozen ZipKit classes; the planner only searches on scratch state.

require "fileutils"
require "json"

DISPATCH_ROOT = File.expand_path(__dir__)
WORKSPACE_ROOT = File.expand_path("..", DISPATCH_ROOT)
$LOAD_PATH.unshift(File.join(DISPATCH_ROOT, "lib"))
$LOAD_PATH.unshift(File.join(WORKSPACE_ROOT, "lib"))

require "dispatch"

WO_DIR = File.join(DISPATCH_ROOT, "work_orders")
OUT_DIR = File.join(DISPATCH_ROOT, "output")
FileUtils.mkdir_p(OUT_DIR)

def relative_to_workspace(path)
  path.sub("#{WORKSPACE_ROOT}/", "")
end

def check(condition, message)
  raise "VERIFY FAILED: #{message}" unless condition
end

def load_wo(name)
  Dispatch::WorkOrder.load_json(File.join(WO_DIR, name))
end

artifacts = []

# ---------------------------------------------------------------------------
# 1. Approvable core batch A/B/C: optimal min-cost plan + real customer ZIP
# ---------------------------------------------------------------------------
core_wo = load_wo("gsb1109-60178-core.json")
core_result = Dispatch::Planner.new(core_wo).exhaustive
check(core_result.feasible?, "core A/B/C must have a feasible plan")
core_plan = core_result.plan
check(core_plan.sequence == %w[A C B], "core sequence must be A,C,B, got #{core_plan.sequence.inspect}")
check(core_plan.cost == 6, "core min cost must be 6, got #{core_plan.cost}")
chosen_window_id = core_plan.assignments.values.first
check(chosen_window_id == "W2", "equal-price tie must pick approval-order W2, got #{chosen_window_id}")

core_zip_path = File.join(OUT_DIR, "delivery-core.zip")
core_seal = Dispatch::Verifier.seal(core_wo, core_plan.sequence, core_zip_path)
artifacts << { path: "dispatch/output/delivery-core.zip",
               description: "最优核心批 A→C→B 的真实普通 ZIP（ZipKit 写口，auto_rename=true）" }

core_plan.events.each do |event|
  port_row = core_seal.rows.find { |row| row.item_id == event.item_id }
  check(port_row && port_row.ok, "core seal row #{event.item_id} must succeed: #{port_row&.error_message}")
  check(port_row.port_hit == event.hit,
        "port hit mismatch for #{event.item_id}: replay=#{event.hit.inspect} port=#{port_row.port_hit.inspect}")
end
core_seal.receipt_checks.each do |check_result|
  check(check_result[:readable_at_signed_path],
        "core receipt #{check_result[:item_id]} at #{check_result[:signed_path]} not readable: #{check_result}")
end

hit_rows = core_plan.events.map do |event|
  {
    order: event.registration_order,
    item_id: event.item_id,
    requested: event.requested,
    hit: event.hit,
    role: event.role,
    renamed: event.renamed,
    blockers: event.blockers
  }
end

cost_tie_windows = core_wo.windows.select { |window| window.cost == core_plan.cost }.map(&:id)

# ---------------------------------------------------------------------------
# 2. Full ticket A/B/C/D: exhaustive infeasibility + causal diagnosis
# ---------------------------------------------------------------------------
full_wo = load_wo("gsb1109-60178.json")
full_result = Dispatch::Planner.new(full_wo).exhaustive
check(!full_result.feasible?, "full ticket with mandatory D must be infeasible")

diagnosis = Dispatch::Diagnosis.new(full_wo).run_standard_trials
collision_paths = diagnosis.collisions.map(&:signed_path)
check(collision_paths.include?("plan (2).tar.gz"), "must diagnose B/D collision at plan (2).tar.gz")
headline = diagnosis.headline_cause
check(headline && headline[:signed_path] == "plan (2).tar.gz", "headline cause must name plan (2).tar.gz")
check(headline[:first_write_item_id] == "B",
      "canonical ACBD cause must name B as first writer of plan (2).tar.gz, got #{headline&.dig(:first_write_item_id)}")

conflict_acbd_path = File.join(OUT_DIR, "conflict-ACBD.zip")
conflict_acdb_path = File.join(OUT_DIR, "conflict-ACDB.zip")
bad_abc_path = File.join(OUT_DIR, "order-ABC-bad.zip")
Dispatch::Verifier.seal(full_wo, %w[A C B D], conflict_acbd_path)
Dispatch::Verifier.seal(full_wo, %w[A C D B], conflict_acdb_path)
Dispatch::Verifier.seal(full_wo, %w[A B C], bad_abc_path)
artifacts.concat([
  { path: "dispatch/output/conflict-ACBD.zip",
    description: "叙事推荐序 A→C→B→D 实封：B 先占 plan (2).tar.gz 文件，D 的写口动作被拒绝（包内仅 A/B/C）" },
  { path: "dispatch/output/conflict-ACDB.zip",
    description: "对照序 A→C→D→B 实封：D 先建 plan (2).tar.gz 目录，B 被改号到 plan (3).tar.gz，B 签收不可读" },
  { path: "dispatch/output/order-ABC-bad.zip",
    description: "坏序 A→B→C 实封：B 取走 plan (1).tar.gz 文件，C 无法获得同名隐式目录，C 写口被拒绝" }
])

# ---------------------------------------------------------------------------
# 3. Literal (1) same-suffix probe with identical bodies
# ---------------------------------------------------------------------------
probe_wo = load_wo("literal_one_probe.json")
probe_result = Dispatch::Planner.new(probe_wo).exhaustive
check(probe_result.feasible?, "literal probe must be feasible")
probe_plan = probe_result.plan
check(probe_plan.sequence == %w[E1 E2], "probe sequence E1,E2")
probe_zip_path = File.join(OUT_DIR, "probe-literal-one.zip")
probe_seal = Dispatch::Verifier.seal(probe_wo, probe_plan.sequence, probe_zip_path)
artifacts << { path: "dispatch/output/probe-literal-one.zip",
               description: "字面自带 (1) 的 plan (1).tar.gz 两件同正文附件探针；命中 (1) 与原位递增的 (2)" }
probe_seal.receipt_checks.each do |check_result|
  check(check_result[:readable_at_signed_path], "probe receipt #{check_result[:item_id]} failed: #{check_result}")
end
probe_entries = probe_seal.reopened
probe_crcs = probe_entries.select { |e| e[:name].start_with?("plan") }.map { |e| e[:crc] }
check(probe_crcs.size == 2 && probe_crcs.first == probe_crcs.last,
      "identical bodies must produce identical CRCs for both probe entries")

# ---------------------------------------------------------------------------
# 4. Long family: goal-directed compressed search + one real seal
# ---------------------------------------------------------------------------
long_wo = load_wo("long_family.json")
long_search = Dispatch::FamilySearch.new(long_wo)
long_plan = long_search.solve
check(!long_plan.nil?, "long family search must find a receipt-satisfying sequence")
long_zip_path = File.join(OUT_DIR, "long-family.zip")
long_seal = Dispatch::Verifier.seal(long_wo, long_plan.sequence, long_zip_path)
artifacts << { path: "dispatch/output/long-family.zip",
               description: "21 件长命名族胜出顺序的唯一真实整包（含 UTF-8 文件名与空目录）" }
long_seal.receipt_checks.each do |check_result|
  check(check_result[:readable_at_signed_path],
        "long receipt #{check_result[:item_id]} at #{check_result[:signed_path]} failed: #{check_result}")
end
long_ledger = long_plan.replay.family_ledger
family_lines = long_ledger.rendered_report
long_check_rows = long_seal.receipt_checks.map do |check_result|
  item = long_wo.item(check_result[:item_id])
  port_row = long_seal.rows.find { |row| row.item_id == item.id }
  [item.id, check_result[:signed_path], port_row&.port_hit || "—",
   check_result[:readable_at_signed_path] ? "可读 ✓" : "不可读 ✗"]
end

# 4b. Pure 40-duplicate family: compressed run (1..39) + real reopen count
dup_hash = {
  "ticket" => "DUP40", "title" => "40 件同名压段", "cost_mode" => "flat",
  "windows" => [{ "id" => "W", "label" => "w", "cost" => 1, "approval_index" => 0 }],
  "items" => 40.times.map do |index|
    { "id" => format("D%02d", index), "approval_index" => index,
      "requested" => "dup.tar.gz", "kind" => "file",
      "body" => format("dup original %02d\n", index),
      "receipt" => index.zero? ? "dup.tar.gz" : format("dup (%d).tar.gz", index) }
  end
}
dup_wo = Dispatch::WorkOrder.new(dup_hash)
dup_replay = Dispatch::Replay.new
dup_wo.items.each { |item| dup_replay.place(item) }
dup_ledger = dup_replay.family_ledger
dup_summary = dup_ledger.summaries.find { |summary| summary.base_path == "dup.tar.gz" }
check(dup_summary, "dup family summary missing")
run_segment = dup_summary.segments.find { |segment| segment.from == 1 && segment.to == 39 }
check(run_segment, "40 duplicates must compress counters 1..39 into one run, got #{dup_summary.segments.map(&:rendered).inspect}")
dup_zip_path = File.join(OUT_DIR, "dup-40.zip")
dup_seal = Dispatch::Verifier.seal(dup_wo, dup_wo.item_ids, dup_zip_path)
artifacts << { path: "dispatch/output/dup-40.zip",
               description: "40 件同名 dup.tar.gz 连续编号段 (1..39) 压段演示的真实整包" }
check(dup_seal.reopened.count { |entry| entry[:name].end_with?(".tar.gz") } == 40,
      "dup-40.zip must reopen with 40 entries")

# ---------------------------------------------------------------------------
# 5. Write machine-readable plan.json
# ---------------------------------------------------------------------------
plan_json = {
  ticket: "GSB1109-PERSONAL-60178",
  core: {
    work_order: "dispatch/work_orders/gsb1109-60178-core.json",
    result: core_plan.to_h.merge(
      sequences_evaluated: core_result.sequences_evaluated,
      feasible_sequence_count: core_result.feasible_sequence_count
    ),
    seal: { path: relative_to_workspace(core_zip_path), bytes: core_seal.bytes,
            receipt_checks: core_seal.receipt_checks }
  },
  full_ticket: {
    work_order: "dispatch/work_orders/gsb1109-60178.json",
    planner: { sequences_evaluated: full_result.sequences_evaluated,
               feasible_sequence_count: full_result.feasible_sequence_count,
               feasible: full_result.feasible? },
    diagnosis: diagnosis.to_h,
    seals: {
      conflict_acbd: relative_to_workspace(conflict_acbd_path),
      conflict_acdb: relative_to_workspace(conflict_acdb_path),
      order_abc_bad: relative_to_workspace(bad_abc_path)
    }
  },
  literal_probe: {
    work_order: "dispatch/work_orders/literal_one_probe.json",
    plan: probe_plan.to_h,
    seal: { path: relative_to_workspace(probe_zip_path), rows: probe_seal.rows.map(&:to_h),
            reopened: probe_seal.reopened, receipt_checks: probe_seal.receipt_checks }
  },
  long_family: {
    work_order: "dispatch/work_orders/long_family.json",
    sequence: long_plan.sequence,
    total_cost: long_plan.cost,
    search_nodes: long_search.nodes,
    family_lines: family_lines,
    seal: { path: relative_to_workspace(long_zip_path), bytes: long_seal.bytes,
            receipt_checks: long_seal.receipt_checks }
  },
  duplicate_run_demo: {
    family_lines: dup_ledger.rendered_report,
    compressed_run: "(1..39)",
    seal: relative_to_workspace(dup_zip_path),
    reopened_entries: dup_seal.reopened.size
  },
  artifacts: artifacts
}
File.write(File.join(OUT_DIR, "plan.json"), JSON.pretty_generate(plan_json))

# ---------------------------------------------------------------------------
# 6. Render report.md
# ---------------------------------------------------------------------------
report_data = {
  ticket: "GSB1109-PERSONAL-60178",
  core_order: core_wo.windows,
  windows_by_id: core_wo.windows.each_with_object({}) { |window, map| map[window.id] = window },
  items_by_id: core_wo.items.each_with_object({}) { |item, map| map[item.id] = item },
  groups: core_wo.groups,
  constraints: core_wo.constraints.map { |c| c.note || "#{c.kind}: #{c.before_id} → #{c.after_id || c.id}" },
  core_plan: core_plan,
  core_evaluated: core_result.sequences_evaluated,
  core_feasible_count: core_result.feasible_sequence_count,
  cost_tie_windows: cost_tie_windows,
  hit_rows: hit_rows,
  reopen_checks: core_seal.receipt_checks,
  core_zip_path: relative_to_workspace(core_zip_path),
  full_planner_result: full_result,
  diagnosis: diagnosis.to_h,
  literal_probe: { rows: probe_seal.rows, reopened: probe_seal.reopened },
  long_family: {
    item_count: long_wo.items.size,
    nodes: long_search.nodes,
    zip_path: relative_to_workspace(long_zip_path),
    family_lines: family_lines,
    check_rows: long_check_rows,
    duplicate_run_demo: true
  },
  artifacts: artifacts
}
report_markdown = Dispatch::Report.render_markdown(report_data)
File.write(File.join(OUT_DIR, "report.md"), report_markdown)

puts "Demo run complete."
puts "Core plan: #{core_plan.sequence.join(' → ')} | window #{chosen_window_id} | cost #{core_plan.cost}"
puts "Full ticket feasible: #{full_result.feasible?} | collisions: #{collision_paths.inspect}"
puts "Headline cause: #{headline[:cause]}"
puts "Literal probe hits: #{probe_seal.rows.map { |row| "#{row.item_id}=#{row.port_hit}" }.join(', ')}"
puts "Long family sequence (#{long_plan.sequence.size} items, #{long_search.nodes} nodes): #{long_plan.sequence.join(' → ')}"
puts "Long family compressed:"
family_lines.each { |line| puts "  #{line}" }
puts "Dup-40 compressed run: #{dup_summary.segments.map(&:rendered).inspect}"
puts "Outputs: #{OUT_DIR}"
