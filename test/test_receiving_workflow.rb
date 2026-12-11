# frozen_string_literal: true

require "minitest/autorun"
require "fileutils"
require "tmpdir"

ROOT = File.expand_path("..", __dir__)
$LOAD_PATH.unshift(File.join(ROOT, "lib"))
require_relative "../lib/receiving_workflow"

# 收货分节工作流验收测试。
# 用例与任务描述的对应关系：
# * TestReceivingShortOrder：回滚日志模式、延期外键后节补品种、立即唯一冲突
#   只退一节、审阅持锁导致首次原生 COMMIT 返回 BUSY、等待期不重做分节、
#   审阅结束后同批通过且有效分节各一次、缺品种对照整批消失、漏回单重开按批号
#   还原货件与品种、普通事务用法不受影响。
# * TestReceivingBoxes：东箱退节/西箱复用实际号、混合新旧凭据的来件整节退回、
#   只含西箱凭据的记录可查、等待提交时撤东箱链三级同撤而西箱链保留、
#   撤西箱对照只留东箱链、重开后行号/关系/状态/提交码全面对应。
class ReceivingTestCase < Minitest::Test
  def setup
    @tmpdirs = []
    @services = []
  end

  def teardown
    @services.each { |service| service.close rescue nil }
    @tmpdirs.each { |dir| FileUtils.rm_rf(dir) rescue nil }
  end

  def fresh_service(name)
    dir = Dir.mktmpdir("receiving-#{name}-")
    @tmpdirs << dir
    service = Receiving::Service.new(File.join(dir, "receiving.db"))
    @services << service
    service
  end

  def reopen_service(service)
    reopened = Receiving::Service.reopen(service.path)
    @services << reopened
    reopened
  end

  def assert_row_counts_zero(db, batch_no, tables)
    tables.each do |table|
      count = db.execute("SELECT COUNT(*) FROM #{table} WHERE batch_no = ?", [batch_no]).first.first
      assert_equal 0, count, "#{table} 中残留批次 #{batch_no} 的数据 #{count} 行"
    end
  end
end

class TestReceivingShortOrder < ReceivingTestCase
  def test_database_uses_rollback_journal_mode
    service = fresh_service("journal")

    assert_equal "delete", service.journal_mode
    raw = service.store.db.execute("PRAGMA journal_mode").first.first
    assert_equal "delete", raw
    assert_equal 1, service.store.db.execute("PRAGMA foreign_keys").first.first

    service.close
    @services.delete(service)
    assert_path_exists service.path
    refute_path_exists "#{service.path}-wal"
    refute_path_exists "#{service.path}-journal"
  end

  def test_short_order_busy_first_commit_then_commits_each_valid_section_once
    service = fresh_service("short")
    path = service.path
    wait_views = []
    run_counts_during_busy = nil
    run_counts_after_wait = nil

    outcome = service.short_order!(batch_no: "B1001", observer: lambda do |view, batch, _attempt|
      wait_views << view
      run_counts_during_busy = batch.run_counts.dup
      sleep 0.12
      run_counts_after_wait = batch.run_counts.dup
    end)

    assert outcome.committed?, "短单应在审阅结束后正式落库"
    assert_equal [5, 0], outcome.commit_codes, "首次外层提交必须原生返回 BUSY(5)，重试返回 OK(0)"
    assert_predicate outcome.batch.trace.attempts.first, :busy?

    assert_equal 1, wait_views.size
    busy_view = wait_views.first
    assert_equal [5], busy_view.commit_codes
    assert_equal 1, busy_view.writer_counts["shipment_items"], "重复货件节已单独退回，只剩货件1"
    assert_equal 3, busy_view.writer_counts["section_log"]
    assert_equal 1, busy_view.writer_counts["receipts"], "回单行仅在未提交事务内暂存"
    assert_equal [0, 0, 0, 0], busy_view.reviewer_counts, "审阅独立读快照看不到未提交批次"

    assert_equal({ 1 => 1, 2 => 1, 3 => 1 }, run_counts_during_busy,
                 "BUSY 等待期间各分节办理次数必须保持各一次")
    assert_equal run_counts_during_busy, run_counts_after_wait,
                 "等待期间不得重做任何分节"

    assert_equal [
      [1, "provisional_signed"],
      [2, "returned_unique"],
      [3, "provisional_signed"]
    ], outcome.sections.map { |section| [section.number, section.status] }
    assert_equal 2067, outcome.sections[1].code, "重复登记货件1触发立即 UNIQUE 冲突（扩展码 2067）"

    refute outcome.gate.alive?, "审阅线程应已结束并释放共享锁"

    service.close
    @services.delete(service)
    assert refute_path_exists "#{path}-journal", "落库关闭后回滚日志应已清除"

    reopened = reopen_service(service)
    assert_equal "delete", reopened.journal_mode

    snapshot = reopened.find_batch_snapshot("B1001")
    assert_equal ["B1001", "short_order", "committed"], snapshot[:batch]
    assert_equal 1, snapshot[:shipments].size
    shipment = snapshot[:shipments].first
    assert_equal outcome.shipment_id, shipment[:shipment_id], "重开后货件行号与办理时一致"
    assert_equal 1, shipment[:shipment_no], "原找到的货件是货件 1"
    assert_equal 2, shipment[:product_id], "货件 1 指向品种 2"
    assert_equal outcome.product_id, shipment[:product_id]
    assert_equal "P-002", shipment[:product_code]
    assert_equal "品种二", shipment[:product_name], "品种 2 已有效入表"
    assert_equal "committed", shipment[:state]

    assert_equal [[1, "committed"], [2, "returned_unique"], [3, "committed"]],
                 reopened.section_states_for("B1001")
    assert_equal [[1, 5, "busy"], [2, 0, "ok"]], reopened.commit_codes_for("B1001")
    assert_equal ["B1001", "RCPT-B1001", "issued", 2], reopened.receipt_for("B1001")

    duplicate_count = reopened.store.db.execute(
      "SELECT COUNT(*) FROM shipment_items WHERE batch_no = ? AND shipment_no = 1",
      ["B1001"]
    ).first.first
    assert_equal 1, duplicate_count, "重复登记的货件1不得落库第二条"

    report = Receiving::Service.verify_correspondence!(outcome, reopened)
    actual_codes = report[:commit_results][:actual].map { |_seq, code, _outcome| code }
    assert_equal [5, 0], actual_codes
  end

  def test_busy_window_holds_transaction_journal_and_locks_out_new_reader
    service = fresh_service("busy-primitive")
    path = service.path
    gate = Receiving::ReviewGate.new(path)
    gate.wait_until_held

    batch = Receiving::Batch.new(service.store, "B-BUSY", scenario: "busy_primitive")
    batch.begin_outer!
    batch.section(1, "product") do |context|
      context.insert(
        "INSERT INTO product_varieties(id, code, name, supplied_by_batch)
         VALUES (1, 'P-001', '品种一', 'B-BUSY')", []
      )
    end
    batch.section(2, "shipment") do |context|
      context.insert(
        "INSERT INTO shipment_items(batch_no, shipment_no, product_id, section_no, state)
         VALUES ('B-BUSY', 1, 1, 2, 'provisional')", []
      )
    end
    batch.finalize!

    observed = nil
    begin
      batch.commit!(on_busy: lambda do |current, attempt|
        observed = attempt
        assert_equal 5, attempt.code
        assert_equal "busy", attempt.outcome
        assert current.transaction_active?, "COMMIT 返回 BUSY 后外层事务仍然活跃"
        assert File.exist?(service.store.journal_path), "回滚日志模式下等待期应存在 -journal 文件"

        locked_reader = Receiving::Store.reader(path)
        begin
          error = assert_raises(SQLite3::BusyException) do
            locked_reader.execute("SELECT COUNT(*) FROM receiving_batches")
          end
          assert_equal Receiving::CODE_BUSY, error.code & 0xff
        ensure
          locked_reader.close
        end

        reviewer_view = gate.query(
          Receiving::WaitView::REVIEW_VIEW_SQL, ["B-BUSY"] * 4
        ).first
        assert_equal [0, 0, 0, 0], reviewer_view

        sleep 0.05
        gate.release!
      end)

      assert_equal [5, 0], batch.trace.codes
      assert_equal :committed, batch.state
      assert gate.join(2), "审阅线程应在释放后结束"
    ensure
      gate.release! rescue nil
      gate.join
    end

    refute_nil observed
    service.close
    @services.delete(service)

    reopened = reopen_service(service)
    assert_equal 1, reopened.find_batch_snapshot("B-BUSY")[:shipments].size
    Receiving::Service.verify_correspondence!(
      Receiving::ScenarioOutcome.new(batch_no: "B-BUSY", batch: batch), reopened
    )
  end

  def test_missing_product_deferred_fk_rolls_back_whole_batch_and_connection_reuses
    service = fresh_service("control")

    outcome = service.missing_product_control!

    assert outcome.rolled_back, "缺品种且始终未补时，延期外键失败必须整批退回"
    assert_equal Receiving::CODE_CONSTRAINT_FOREIGNKEY, outcome.failure_code
    assert_includes outcome.failure_message, "FOREIGN KEY"

    assert outcome.next_outcome.committed?, "原连接必须仍能承接下一批并落库"
    assert_equal "B-AFTER-ROLLBACK", outcome.next_outcome.batch_no

    db = service.store.db
    assert_row_counts_zero(db, "B-CTRL-NO-PRODUCT",
                           %w[receiving_batches shipment_items section_log commit_events
                              receipts boxes inspections inspection_notes arrival_sections])
    assert_nil db.execute("SELECT id FROM product_varieties WHERE id = 2").first,
               "缺品种对照中品种2也从未入表"

    assert_equal 1, db.execute(
      "SELECT COUNT(*) FROM shipment_items WHERE batch_no = 'B-AFTER-ROLLBACK'"
    ).first.first, "退回后的下一批货件应在同一连接正常办理"
    assert_equal ["committed"], db.execute(
      "SELECT state FROM receiving_batches WHERE batch_no = 'B-AFTER-ROLLBACK'"
    ).first

    # 其他普通交易用法在特殊流程之后继续可用。
    service.store.db.transaction do |connection|
      connection.execute(
        "INSERT INTO receiving_batches(batch_no, scenario, state)
         VALUES ('B-ORDINARY', 'ordinary_transaction', 'committed')"
      )
    end
    assert_equal false, service.store.db.transaction_active?
    assert_equal ["committed"], service.store.db.execute(
      "SELECT state FROM receiving_batches WHERE batch_no = 'B-ORDINARY'"
    ).first

    service.close
    @services.delete(service)
  end

  def test_lost_receipt_after_commit_is_recoverable_by_batch_number_after_reopen
    service = fresh_service("reopen-receipt")
    outcome = service.short_order!(batch_no: "B-REOPEN-1")
    original_shipment_id = outcome.shipment_id
    path = service.path

    service.delete_receipt!("B-REOPEN-1")
    assert_nil service.receipt_for("B-REOPEN-1")
    service.close
    @services.delete(service)

    reopened = reopen_service(service)
    assert_nil reopened.receipt_for("B-REOPEN-1"), "重开后回单仍处于漏开状态"

    snapshot = reopened.find_batch_snapshot("B-REOPEN-1")
    shipment = snapshot[:shipments].first
    assert_equal original_shipment_id, shipment[:shipment_id]
    assert_equal 1, shipment[:shipment_no]
    assert_equal 2, shipment[:product_id]
    assert_equal "品种二", shipment[:product_name]
    assert_equal "P-002", shipment[:product_code]

    reissued = reopened.reissue_receipt!("B-REOPEN-1")
    assert_equal ["B-REOPEN-1", "RCPT-B-REOPEN-1", "issued", 2], reissued
    assert_equal reissued, reopened.reissue_receipt!("B-REOPEN-1"), "补开回单幂等"

    reopened.close
    @services.delete(reopened)
  end
end

class TestReceivingBoxes < ReceivingTestCase
  def test_stale_east_credential_section_returned_but_west_only_record_is_formally_found
    service = fresh_service("credentials")

    outcome = service.credential_order!(batch_no: "B-CRED-1")

    assert outcome.committed?
    assert_equal [0], outcome.commit_codes
    assert_equal [
      [1, "withdrawn"],
      [2, "provisional_signed"],
      [3, "returned_reference"],
      [4, "provisional_signed"]
    ], outcome.sections.map { |section| [section.number, section.status] }
    assert_equal 787, outcome.sections[2].code, "混合节引用迟到的东箱旧凭据，立即外键失败"

    service.close
    @services.delete(service)
    reopened = reopen_service(service)

    boxes = reopened.boxes_for("B-CRED-1")
    assert_equal 1, boxes.size, "东箱退节后不应留下箱记录"
    west = boxes.first
    assert_equal outcome.west_box_id, west[:id]
    assert_equal "西箱", west[:label]
    assert_equal 1, west[:actual_no], "西箱后来复用实际号 1"
    assert_equal "CRED-WEST-REAL", west[:credential], "西箱持有的是真凭据"
    assert_equal "committed", west[:state]

    assert_empty reopened.store.db.execute(
      "SELECT id FROM boxes WHERE credential = 'CRED-EAST-OLD'"
    ), "迟到的东箱旧凭据在整个库中已无对应箱"

    arrivals = reopened.arrival_records_for("B-CRED-1")
    assert_equal 1, arrivals.size, "混合节整节退回，只有西箱单凭据节落库"
    arrival = arrivals.first
    assert_equal outcome.west_arrival_id, arrival[:id]
    assert_equal 4, arrival[:section_no]
    assert_equal "CRED-WEST-REAL", arrival[:west_credential]
    assert_nil arrival[:east_credential]

    joined = reopened.store.db.execute(<<~SQL, ["B-CRED-1"])
      SELECT a.id, b.label, b.credential
      FROM arrival_sections a
      JOIN boxes b ON b.credential = a.west_credential
      WHERE a.batch_no = ?
    SQL
    assert_equal [[outcome.west_arrival_id, "西箱", "CRED-WEST-REAL"]], joined,
                 "只含西箱凭据的记录可凭真实关系正式查到"

    assert_equal [[1, "withdrawn"], [2, "committed"], [3, "returned_reference"], [4, "committed"]],
                 reopened.section_states_for("B-CRED-1")
    assert_equal [[1, 0, "ok"]], reopened.commit_codes_for("B-CRED-1")

    Receiving::Service.verify_correspondence!(outcome, reopened)
    reopened.close
    @services.delete(reopened)
  end

  def test_cascade_withdraw_east_during_busy_removes_chain_keeps_west
    service = fresh_service("cascade-east")
    views = []
    observer = lambda do |view, _batch, _attempt, phase|
      views << [phase, view]
    end

    outcome = service.cascade_batch!(batch_no: "B-CAS-EAST", withdraw: :east, observer: observer)

    assert outcome.committed?
    assert_equal [5, 0], outcome.commit_codes, "撤节签发生在首次 BUSY 等待期间"
    assert_equal %i[before_withdraw after_withdraw], views.map(&:first)

    before_view = views[0][1]
    after_view = views[1][1]
    assert_equal 2, before_view.writer_counts["boxes"]
    assert_equal 2, before_view.writer_counts["inspections"]
    assert_equal 1, before_view.writer_counts["inspection_notes"]
    assert_equal 1, before_view.writer_counts["receipts"]
    assert_equal [0, 0, 0, 0], before_view.reviewer_counts
    assert_equal 1, after_view.writer_counts["boxes"], "撤节后东箱消失，西箱保留"
    assert_equal 1, after_view.writer_counts["inspections"], "引用东箱的检测同撤"
    assert_equal 0, after_view.writer_counts["inspection_notes"], "引用东检的说明同撤"
    assert_equal [0, 0, 0, 0], after_view.reviewer_counts

    service.close
    @services.delete(service)
    reopened = reopen_service(service)

    boxes = reopened.boxes_for("B-CAS-EAST")
    assert_equal ["西箱"], boxes.map { |box| box[:label] }
    west = boxes.first
    assert_equal outcome.west_box_id, west[:id]
    assert_equal 2, west[:actual_no]
    assert_equal "CRED-WEST-CHAIN", west[:credential]
    assert_equal "committed", west[:state]

    inspections = reopened.inspections_for("B-CAS-EAST")
    assert_equal [[outcome.west_inspection_id, outcome.west_box_id, "INS-WEST-1"]],
                 inspections.map { |inspection| [inspection[:id], inspection[:box_id], inspection[:code]] }
    assert_equal [], reopened.notes_for("B-CAS-EAST"), "本批没有西箱说明，东箱说明已随链撤销"

    assert_empty reopened.store.db.execute(
      "SELECT id FROM boxes WHERE id IN (?)", [outcome.east_box_id]
    ) if outcome.east_box_id
    assert_nil reopened.store.db.execute(
      "SELECT id FROM boxes WHERE id = ?", [outcome.east_box_id]
    ).first
    assert_nil reopened.store.db.execute(
      "SELECT id FROM inspections WHERE id = ?", [outcome.east_inspection_id]
    ).first
    assert_nil reopened.store.db.execute(
      "SELECT id FROM inspection_notes WHERE id = ?", [outcome.east_note_id]
    ).first

    east_note = reopened.store.db.execute(
      "SELECT body FROM inspection_notes WHERE batch_no = 'B-CAS-EAST'"
    ).first
    assert_nil east_note

    assert_equal [[1, "withdrawn"], [2, "committed"]],
                 reopened.section_states_for("B-CAS-EAST")
    assert_equal [[1, 5, "busy"], [2, 0, "ok"]], reopened.commit_codes_for("B-CAS-EAST")

    report = Receiving::Service.verify_correspondence!(outcome, reopened)
    withdrawn_rows = report[:row_ids].select { |_table, _id, status, _exists| status == "withdrawn" }
    assert_equal 3, withdrawn_rows.size, "东箱链三行（说明/检测/箱）均登记为已撤销且重开后不存在"
    surviving_rows = report[:row_ids].select { |_table, _id, status, exists| status == "committed" && exists }
    assert_equal 2, surviving_rows.size, "西箱与西检两行存活且行号对应"

    reopened.close
    @services.delete(reopened)
  end

  def test_withdraw_west_control_leaves_only_east_box_inspection_and_note
    service = fresh_service("cascade-west-control")

    outcome = service.cascade_batch!(batch_no: "B-CAS-WEST", withdraw: :west)

    assert outcome.committed?
    assert_equal [5, 0], outcome.commit_codes

    service.close
    @services.delete(service)
    reopened = reopen_service(service)

    boxes = reopened.boxes_for("B-CAS-WEST")
    assert_equal ["东箱"], boxes.map { |box| box[:label] }, "撤西箱的对照最终只留东箱"
    east = boxes.first
    assert_equal outcome.east_box_id, east[:id]
    assert_equal 1, east[:actual_no]
    assert_equal "CRED-EAST-CHAIN", east[:credential]

    inspections = reopened.inspections_for("B-CAS-WEST")
    assert_equal [[outcome.east_inspection_id, outcome.east_box_id, "INS-EAST-1"]],
                 inspections.map { |inspection| [inspection[:id], inspection[:box_id], inspection[:code]] }

    notes = reopened.notes_for("B-CAS-WEST")
    assert_equal 1, notes.size
    assert_equal outcome.east_note_id, notes.first[:id]
    assert_equal outcome.east_inspection_id, notes.first[:inspection_id]
    assert_equal "INS-EAST-1", notes.first[:inspection_code]
    assert_includes notes.first[:body], "东箱检测说明"

    assert_nil reopened.store.db.execute(
      "SELECT id FROM boxes WHERE id = ?", [outcome.west_box_id]
    ).first
    assert_nil reopened.store.db.execute(
      "SELECT id FROM inspections WHERE id = ?", [outcome.west_inspection_id]
    ).first

    assert_equal [[1, "committed"], [2, "withdrawn"]],
                 reopened.section_states_for("B-CAS-WEST")
    assert_equal [[1, 5, "busy"], [2, 0, "ok"]], reopened.commit_codes_for("B-CAS-WEST")

    Receiving::Service.verify_correspondence!(outcome, reopened)
    reopened.close
    @services.delete(reopened)
  end

  def test_reopen_reconciles_multiple_batches_rowids_relations_states_and_commit_results
    service = fresh_service("combined-reopen")
    path = service.path

    short = service.short_order!(batch_no: "B-COM-SHORT")
    cascade = service.cascade_batch!(batch_no: "B-COM-CASCADE", withdraw: :east)

    service.close
    @services.delete(service)
    reopened = reopen_service(service)

    Receiving::Service.verify_correspondence!(short, reopened)
    Receiving::Service.verify_correspondence!(cascade, reopened)

    short_snapshot = reopened.find_batch_snapshot("B-COM-SHORT")
    assert_equal ["B-COM-SHORT", "short_order", "committed"], short_snapshot[:batch]
    assert_equal 2, short_snapshot[:shipments].first[:product_id]
    assert_equal "品种二", short_snapshot[:shipments].first[:product_name]

    cascade_boxes = reopened.boxes_for("B-COM-CASCADE")
    assert_equal ["西箱"], cascade_boxes.map { |box| box[:label] }
    cascade_notes = reopened.notes_for("B-COM-CASCADE")
    assert_empty cascade_notes

    all_batches = reopened.store.db.execute(
      "SELECT batch_no, state FROM receiving_batches ORDER BY batch_no"
    )
    assert_equal [["B-COM-CASCADE", "committed"], ["B-COM-SHORT", "committed"]], all_batches

    integrity = reopened.store.db.execute("PRAGMA foreign_key_check").to_a
    assert_empty integrity, "重开后真实外键关系必须完整"

    reopened.close
    @services.delete(reopened)
  end
end
