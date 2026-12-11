#!/usr/bin/env ruby
# frozen_string_literal: true

# 收货分节办理 —— 端到端场景脚本（sqlite3-ruby / 回滚日志模式）。
#
# 运行方式：
#   bundle exec ruby receiving_scenario.rb
#   ruby receiving_scenario.rb
#
# 脚本按任务描述依次办理两张单的全部情节，并在重开数据库后核对
# 行号、真实关系、分节状态与各次原生提交结果；任何核对失败都会以
# 非零状态退出。数据库默认放在 .gsb/tmp/receiving-scenario/，
# 可用 RECEIVING_SCENARIO_DIR 覆盖。

require "fileutils"

WORKSPACE_ROOT = File.expand_path(__dir__)
$LOAD_PATH.unshift(File.join(WORKSPACE_ROOT, "lib"))
require_relative "lib/receiving_workflow"

class ScenarioReporter
  attr_reader :failures, :checks

  def initialize
    @checks = 0
    @failures = []
  end

  def check(label)
    @checks += 1
    yield
    puts "  ✓ #{label}"
  rescue MinitestLikeFailure => error
    @failures << [label, error.message]
    puts "  ✗ #{label}\n      #{error.message}"
  rescue StandardError => error
    @failures << [label, "#{error.class}: #{error.message}"]
    puts "  ✗ #{label}\n      #{error.class}: #{error.message}"
  end

  def assert_equal(expected, actual, label = nil)
    return if expected == actual

    detail = [label, "期望 #{expected.inspect}，实际 #{actual.inspect}"].compact.join("：")
    raise MinitestLikeFailure, detail
  end

  def assert_true(value, label = nil)
    return if value

    raise MinitestLikeFailure, [label, "期望真，实际 #{value.inspect}"].compact.join("：")
  end

  def assert_nil(value, label = nil)
    return if value.nil?

    raise MinitestLikeFailure, [label, "期望 nil，实际 #{value.inspect}"].compact.join("：")
  end

  def assert_includes(collection, item, label = nil)
    return if collection.include?(item)

    raise MinitestLikeFailure,
          [label, "期望 #{collection.inspect} 包含 #{item.inspect}"].compact.join("：")
  end

  def section(title)
    puts "\n#{title}"
    puts "-" * title.length
  end

  def summary
    puts "\n========================================"
    puts "核对 #{@checks} 项，失败 #{@failures.size} 项"
    if @failures.empty?
      puts "全部场景通过：分节暂签、BUSY 等待、整批退回、凭据引用、链式撤节与重开对应均符合规格。"
      true
    else
      @failures.each { |label, message| puts "失败: #{label} -> #{message}" }
      false
    end
  end

  class MinitestLikeFailure < StandardError; end
end

reporter = ScenarioReporter.new
run_dir = ENV["RECEIVING_SCENARIO_DIR"] || File.join(WORKSPACE_ROOT, ".gsb", "tmp", "receiving-scenario")
FileUtils.rm_rf(run_dir)
FileUtils.mkdir_p(run_dir)

puts "sqlite3-ruby #{SQLite3::VERSION}，内置 SQLite #{SQLite3::SQLITE_VERSION}"
puts "场景数据库目录: #{run_dir}"

def open_service(run_dir, name)
  Receiving::Service.new(File.join(run_dir, name))
end

# ---------------------------------------------------------------------------
# 场景一（短单）：货件1指向品种2 -> 重复登记货件1被退 -> 品种2后节入表；
# 审阅持独立读交易与共享锁，首次外层 COMMIT 原生 BUSY；等待期不重做分节；
# 审阅结束后同批通过，有效分节各一次；漏回单重开按批号还原货件与品种。
# ---------------------------------------------------------------------------
reporter.section("场景一 · 短单（延期外键补品种 + 立即唯一退节 + 审阅 BUSY）")

short_service = open_service(run_dir, "01-short.db")
reporter.check("数据库固定使用回滚日志模式 DELETE") do
  reporter.assert_equal "delete", short_service.journal_mode, "journal_mode"
end

wait_views = []
run_counts_samples = []
short_outcome = short_service.short_order!(batch_no: "B1001", observer: lambda do |view, batch, _attempt|
  wait_views << view
  run_counts_samples << batch.run_counts.dup
  sleep 0.1
  run_counts_samples << batch.run_counts.dup
  puts "  · 首次外层提交原生返回 code=#{view.commit_codes.first}（SQLITE_BUSY）"
  puts "  · BUSY 窗口写连接可见计数 #{view.writer_counts.slice("shipment_items", "section_log", "receipts").inspect}"
  puts "  · 审阅连接独立快照计数 #{view.reviewer_counts.inspect}"
  puts "  · 等待期分节办理次数 #{batch.run_counts.inspect}（保持各一次，不重做）"
end)

reporter.check("首次提交 BUSY(5)，审阅释放后重试 OK(0)") do
  reporter.assert_equal [5, 0], short_outcome.commit_codes, "原生提交码序列"
end
reporter.check("BUSY 等待期间三个分节各只办理一次且计数不变") do
  reporter.assert_equal({ 1 => 1, 2 => 1, 3 => 1 }, run_counts_samples.first, "首次采样")
  reporter.assert_equal run_counts_samples.first, run_counts_samples.last, "等待后采样"
end
reporter.check("重复登记货件1仅退回第二节（原生唯一码 2067），其余两节暂签通过") do
  reporter.assert_equal(
    [[1, "provisional_signed"], [2, "returned_unique"], [3, "provisional_signed"]],
    short_outcome.sections.map { |section| [section.number, section.status] }, "分节状态"
  )
  reporter.assert_equal 2067, short_outcome.sections[1].code, "UNIQUE 扩展码"
end
reporter.check("审阅仍打开时其独立读快照看不到该批（无成功回单对外可见）") do
  reporter.assert_equal [0, 0, 0, 0], wait_views.first.reviewer_counts, "审阅快照"
end
reporter.check("审阅结束后同批正式落库并生成正式回单 RCPT-B1001（提交序号 2）") do
  reporter.assert_true short_outcome.committed?, "committed"
  reporter.assert_equal ["B1001", "RCPT-B1001", "issued", 2],
                       short_service.receipt_for("B1001"), "回单"
end

# 漏回单：删除回单行后重开连接，按批号还原原货件与品种，再补开回单。
short_service.delete_receipt!("B1001")
short_service.close
short_reopened = Receiving::Service.reopen(File.join(run_dir, "01-short.db"))

reporter.check("落库后漏回单，重开仍可按批号查回原货件1与品种2及其真实关系") do
  snapshot = short_reopened.find_batch_snapshot("B1001")
  shipment = snapshot[:shipments].first
  reporter.assert_equal ["B1001", "short_order", "committed"], snapshot[:batch], "批次行"
  reporter.assert_equal short_outcome.shipment_id, shipment[:shipment_id], "货件行号"
  reporter.assert_equal 1, shipment[:shipment_no], "货件号"
  reporter.assert_equal 2, shipment[:product_id], "指向品种2"
  reporter.assert_equal "品种二", shipment[:product_name], "品种名"
  reporter.assert_equal [[1, "committed"], [2, "returned_unique"], [3, "committed"]],
                       short_reopened.section_states_for("B1001"), "分节终态"
  reporter.assert_equal [[1, 5, "busy"], [2, 0, "ok"]],
                       short_reopened.commit_codes_for("B1001"), "原生提交台账"
end
reporter.check("漏回单可按提交台账幂等补开") do
  reporter.assert_nil short_reopened.receipt_for("B1001"), "补开前"
  reissued = short_reopened.reissue_receipt!("B1001")
  reporter.assert_equal ["B1001", "RCPT-B1001", "issued", 2], reissued, "补开回单"
end
reporter.check("重开后行号/状态/提交码与运行记录彼此对应（correspondence）") do
  Receiving::Service.verify_correspondence!(short_outcome, short_reopened)
  reporter.assert_true true, "verify_correspondence! 未抛错"
end
short_reopened.close

# ---------------------------------------------------------------------------
# 场景一对照：缺品种且始终不补 -> 真正的延期外键失败 -> 整批退回，
# 整个库没有该批；原连接承接下一批；普通事务用法继续可用。
# ---------------------------------------------------------------------------
reporter.section("场景一对照 · 缺品种整批退回 + 原连接承接下一批")

control_service = open_service(run_dir, "02-control.db")
control_outcome = control_service.missing_product_control!

reporter.check("真正的延期外键失败（原生码 787）导致整批退回") do
  reporter.assert_true control_outcome.rolled_back, "rolled_back"
  reporter.assert_equal 787, control_outcome.failure_code, "FK 扩展码"
end
reporter.check("整个库都没有缺品种对照批 B-CTRL-NO-PRODUCT 的任何行") do
  %w[receiving_batches shipment_items section_log commit_events receipts boxes
     inspections inspection_notes arrival_sections].each do |table|
    count = control_service.store.db.execute(
      "SELECT COUNT(*) FROM #{table} WHERE batch_no = ?", ["B-CTRL-NO-PRODUCT"]
    ).first.first
    reporter.assert_equal 0, count, "#{table} 残留"
  end
  reporter.assert_nil control_service.store.db.execute(
    "SELECT id FROM product_varieties WHERE id = 2"
  ).first, "品种2从未入表"
end
reporter.check("原连接仍可承接下一批 B-AFTER-ROLLBACK 并正常落库") do
  reporter.assert_true control_outcome.next_outcome.committed?, "下一批 committed"
  reporter.assert_equal 1, control_service.store.db.execute(
    "SELECT COUNT(*) FROM shipment_items WHERE batch_no = 'B-AFTER-ROLLBACK'"
  ).first.first, "下一批货件"
end
reporter.check("其他普通交易用法（Database#transaction 块）继续可用") do
  control_service.store.db.transaction do |db|
    db.execute(
      "INSERT INTO receiving_batches(batch_no, scenario, state)
       VALUES ('B-ORDINARY', 'ordinary_transaction', 'committed')"
    )
  end
  reporter.assert_equal false, control_service.store.db.transaction_active?, "事务已结束"
  reporter.assert_equal ["committed"], control_service.store.db.execute(
    "SELECT state FROM receiving_batches WHERE batch_no = 'B-ORDINARY'"
  ).first, "普通事务提交结果"
end
control_service.close

# ---------------------------------------------------------------------------
# 场景二（凭据与链式撤节）：
# 东箱暂签实际号1后退节，西箱后来复用1并持真凭据；来件混合引用西箱真凭据
# 与迟到东箱旧凭据 -> 整节退回；只含西箱凭据的记录可正式查到。
# 等待提交 BUSY 期间撤东箱签：东箱+检测+说明三级同撤，西箱+西检留同批。
# 撤西箱对照：最终只留东箱及其检测、说明。
# ---------------------------------------------------------------------------
reporter.section("场景二 · 箱凭据引用与链式撤节")

cred_service = open_service(run_dir, "03-credentials.db")
cred_outcome = cred_service.credential_order!(batch_no: "B-BOX-CRED")
cred_service.close
cred_reopened = Receiving::Service.reopen(File.join(run_dir, "03-credentials.db"))

reporter.check("混合引用西箱真凭据+迟到东箱旧凭据的来件节整节退回（787），西箱单凭据节落库") do
  reporter.assert_equal [
    [1, "withdrawn"], [2, "provisional_signed"],
    [3, "returned_reference"], [4, "provisional_signed"]
  ], cred_outcome.sections.map { |section| [section.number, section.status] }, "分节状态"
  reporter.assert_equal 787, cred_outcome.sections[2].code, "混合节外键码"
  boxes = cred_reopened.boxes_for("B-BOX-CRED")
  reporter.assert_equal 1, boxes.size, "箱数量"
  reporter.assert_equal("西箱", boxes.first[:label], "留存箱")
  reporter.assert_equal 1, boxes.first[:actual_no], "西箱复用实际号1"
  reporter.assert_equal "CRED-WEST-REAL", boxes.first[:credential], "西箱真凭据"
  arrivals = cred_reopened.arrival_records_for("B-BOX-CRED")
  reporter.assert_equal 1, arrivals.size, "来件记录数"
  reporter.assert_equal "CRED-WEST-REAL", arrivals.first[:west_credential], "西箱凭据"
  reporter.assert_nil arrivals.first[:east_credential], "东箱旧凭据未写入"
  joined = cred_reopened.store.db.execute(<<~SQL, ["B-BOX-CRED"])
    SELECT a.id, b.label FROM arrival_sections a
    JOIN boxes b ON b.credential = a.west_credential WHERE a.batch_no = ?
  SQL
  reporter.assert_equal [[cred_outcome.west_arrival_id, "西箱"]], joined, "真实关系可查"
  Receiving::Service.verify_correspondence!(cred_outcome, cred_reopened)
end
cred_reopened.close

cascade_east_service = open_service(run_dir, "04-cascade-east.db")
east_views = []
east_outcome = cascade_east_service.cascade_batch!(
  batch_no: "B-CAS-EAST", withdraw: :east,
  observer: lambda do |view, _batch, _attempt, phase|
    east_views << [phase, view]
    slice = view.writer_counts.slice("boxes", "inspections", "inspection_notes")
    puts "  · BUSY 等待窗口 #{phase}: 箱/检测/说明 = #{slice.values.inspect}"
  end
)
cascade_east_service.close
east_reopened = Receiving::Service.reopen(File.join(run_dir, "04-cascade-east.db"))

reporter.check("等待提交期间撤东箱签：首次提交 BUSY(5) 后重试 OK(0)") do
  reporter.assert_equal [5, 0], east_outcome.commit_codes, "提交码"
  reporter.assert_equal %i[before_withdraw after_withdraw], east_views.map(&:first), "观察相位"
  before = east_views.first[1]
  after = east_views.last[1]
  reporter.assert_equal [2, 2, 1],
                       [before.writer_counts["boxes"], before.writer_counts["inspections"],
                        before.writer_counts["inspection_notes"]], "撤前东/西两链齐全"
  reporter.assert_equal [1, 1, 0],
                       [after.writer_counts["boxes"], after.writer_counts["inspections"],
                        after.writer_counts["inspection_notes"]], "撤后东箱链三级全撤"
end
reporter.check("东箱、引用它的检测、引用检测的说明全部撤销；西箱与西检原样留在同一批") do
  reporter.assert_equal ["西箱"], east_reopened.boxes_for("B-CAS-EAST").map { |box| box[:label] }
  inspections = east_reopened.inspections_for("B-CAS-EAST")
  reporter.assert_equal [east_outcome.west_inspection_id, east_outcome.west_box_id, "INS-WEST-1"],
                       inspections.first.values_at(:id, :box_id, :code), "西检关系"
  reporter.assert_equal [], east_reopened.notes_for("B-CAS-EAST"), "东说明已撤且无西说明"
  reporter.assert_nil east_reopened.store.db.execute(
    "SELECT id FROM boxes WHERE id = ?", [east_outcome.east_box_id]
  ).first, "东箱行号"
  reporter.assert_nil east_reopened.store.db.execute(
    "SELECT id FROM inspections WHERE id = ?", [east_outcome.east_inspection_id]
  ).first, "东检行号"
  reporter.assert_nil east_reopened.store.db.execute(
    "SELECT id FROM inspection_notes WHERE id = ?", [east_outcome.east_note_id]
  ).first, "东说明行号"
  reporter.assert_equal [[1, "withdrawn"], [2, "committed"]],
                       east_reopened.section_states_for("B-CAS-EAST"), "分节状态"
  reporter.assert_equal [[1, 5, "busy"], [2, 0, "ok"]],
                       east_reopened.commit_codes_for("B-CAS-EAST"), "提交台账"
  Receiving::Service.verify_correspondence!(east_outcome, east_reopened)
end
east_reopened.close

cascade_west_service = open_service(run_dir, "05-cascade-west.db")
west_control_outcome = cascade_west_service.cascade_batch!(batch_no: "B-CAS-WEST", withdraw: :west)
cascade_west_service.close
west_reopened = Receiving::Service.reopen(File.join(run_dir, "05-cascade-west.db"))

reporter.check("撤西箱的对照最终只留东箱及其检测、说明（镜像核对）") do
  reporter.assert_equal ["东箱"], west_reopened.boxes_for("B-CAS-WEST").map { |box| box[:label] }
  inspections = west_reopened.inspections_for("B-CAS-WEST")
  reporter.assert_equal [west_control_outcome.east_inspection_id,
                         west_control_outcome.east_box_id, "INS-EAST-1"],
                       inspections.first.values_at(:id, :box_id, :code), "东检关系"
  notes = west_reopened.notes_for("B-CAS-WEST")
  reporter.assert_equal [west_control_outcome.east_note_id,
                         west_control_outcome.east_inspection_id, "INS-EAST-1"],
                       notes.first.values_at(:id, :inspection_id, :inspection_code), "东说明关系"
  reporter.assert_includes(notes.first[:body], "东箱检测说明", "东说明正文")
  reporter.assert_nil west_reopened.store.db.execute(
    "SELECT id FROM boxes WHERE id = ?", [west_control_outcome.west_box_id]
  ).first, "西箱已撤"
  reporter.assert_nil west_reopened.store.db.execute(
    "SELECT id FROM inspections WHERE id = ?", [west_control_outcome.west_inspection_id]
  ).first, "西检已撤"
  reporter.assert_equal [[1, "committed"], [2, "withdrawn"]],
                       west_reopened.section_states_for("B-CAS-WEST"), "分节状态"
  reporter.assert_equal [[1, 5, "busy"], [2, 0, "ok"]],
                       west_reopened.commit_codes_for("B-CAS-WEST"), "提交台账"
  Receiving::Service.verify_correspondence!(west_control_outcome, west_reopened)
end
west_reopened.close

# ---------------------------------------------------------------------------
# 多批次同库重开：行号、真实关系（foreign_key_check）、分节状态、原生提交
# 结果在同一重开连接上彼此对应。
# ---------------------------------------------------------------------------
reporter.section("重开总核对 · 同库多批次对应关系")

combined_service = open_service(run_dir, "06-combined.db")
combined_short = combined_service.short_order!(batch_no: "B-COM-SHORT")
combined_cascade = combined_service.cascade_batch!(batch_no: "B-COM-CASCADE", withdraw: :east)
combined_service.close
combined_reopened = Receiving::Service.reopen(File.join(run_dir, "06-combined.db"))

reporter.check("两个批次的分节状态/提交码/行号存废均与运行记录对应") do
  Receiving::Service.verify_correspondence!(combined_short, combined_reopened)
  Receiving::Service.verify_correspondence!(combined_cascade, combined_reopened)
  reporter.assert_true true, "两次 correspondence 核对通过"
end
reporter.check("重开后 PRAGMA foreign_key_check 无任何违规") do
  violations = combined_reopened.store.db.execute("PRAGMA foreign_key_check").to_a
  reporter.assert_equal [], violations, "foreign_key_check"
end
combined_reopened.close

success = reporter.summary
exit(success ? 0 : 1)
