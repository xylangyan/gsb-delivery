# frozen_string_literal: true

require "sqlite3"
require "json"
require "fileutils"
require "time"

# 收货分节办理工作流，基于 sqlite3-ruby 与回滚日志（rollback journal）模式。
#
# 规格落点：
# * 固定 `PRAGMA journal_mode=DELETE` 与 `PRAGMA foreign_keys=ON`。
# * 每张收货单一个最外层事务，每个分节一个 SAVEPOINT：
#   - 分节内立即唯一冲突只 `ROLLBACK TO SAVEPOINT` 退回该节；
#   - 分节通过仅写入 provisional 暂签状态，最外层 COMMIT 落库后才有正式回单；
#   - 品种外键为 `DEFERRABLE INITIALLY DEFERRED`，允许后节补品种；
#   - 提交时仍缺品种则延期外键真正失败，整批 ROLLBACK，连接可承接下一批。
# * 审阅连接在独立线程内持有读事务与 SHARED 锁；写连接以 busy_timeout=0
#   发起首次外层 COMMIT，原生返回 SQLITE_BUSY(5)；等待期只重试 COMMIT，
#   绝不重做分节；审阅结束释放锁后重试即成功。
# * 撤节签按分节清单依依赖逆序补偿删除（说明 -> 检测 -> 箱），同节链条同撤，
#   同批其他分节原样保留。
# * section_log / commit_events / receipts 随批事务落库，重开后可按批号
#   核对行号、真实关系、分节状态与各次原生提交结果。
module Receiving
  ErrorCode = SQLite3::Constants::ErrorCode
  CODE_OK = ErrorCode::OK
  CODE_BUSY = ErrorCode::BUSY
  CODE_CONSTRAINT = ErrorCode::CONSTRAINT
  CODE_CONSTRAINT_FOREIGNKEY = 787
  CODE_CONSTRAINT_UNIQUE = 2067

  LIVE_TABLES = %w[shipment_items boxes inspections inspection_notes arrival_sections].freeze
  TABLE_WHITELIST = (LIVE_TABLES + %w[section_log commit_events receipts receiving_batches
                                      product_varieties]).freeze

  class WorkflowError < StandardError; end

  class CommitTimeout < WorkflowError; end

  # 最外层提交遇到真正的延期外键失败，整批必须退回。
  class BatchRolledBack < WorkflowError
    attr_reader :batch_no, :code

    def initialize(batch_no, code, message)
      super(message)
      @batch_no = batch_no
      @code = code
    end
  end

  class CorrelationError < WorkflowError; end

  # 一次原生 COMMIT 的结果记录（code 为 sqlite3-ruby 捕获到的原生结果码）。
  CommitAttempt = Struct.new(:sequence, :code, :outcome, :at, :message, keyword_init: true) do
    def busy?
      (code & 0xff) == CODE_BUSY
    end

    def ok?
      code == CODE_OK
    end
  end

  class CommitTrace
    attr_reader :batch_no, :attempts

    def initialize(batch_no)
      @batch_no = batch_no
      @attempts = []
    end

    def codes
      attempts.map(&:code)
    end

    def saw_busy?
      attempts.any?(&:busy?)
    end
  end

  # 单个分节的终态结果。status 取值：
  # provisional_signed / returned_unique / returned_reference / withdrawn。
  SectionResult = Struct.new(:number, :kind, :status, :row_ids, :code, :message, :runs,
                             keyword_init: true) do
    def provisional_signed?
      status == "provisional_signed"
    end

    def returned?
      status == "returned_unique" || status == "returned_reference"
    end

    def withdrawn?
      status == "withdrawn"
    end
  end

  # 一次批次运行的汇总结果，供测试与场景脚本核对。
  class ScenarioOutcome
    attr_accessor :batch_no, :batch, :gate, :wait_views, :rolled_back, :failure_code,
                  :failure_message, :control_shipment_id, :next_outcome,
                  :shipment_id, :product_id, :east_box_id, :east_inspection_id,
                  :east_note_id, :west_box_id, :west_inspection_id, :west_arrival_id

    def initialize(**attributes)
      @wait_views = []
      attributes.each { |key, value| public_send(:"#{key}=", value) }
    end

    def sections
      batch&.results || []
    end

    def committed?
      batch&.state == :committed
    end

    def commit_codes
      batch&.trace&.codes || []
    end
  end

  # 数据库连接与 schema 管理。每个 Store 持有一个写连接。
  class Store
    SCHEMA = <<~SQL.freeze
      CREATE TABLE IF NOT EXISTS product_varieties (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL,
        supplied_by_batch TEXT,
        created_at TEXT NOT NULL DEFAULT (datetime('now'))
      );

      CREATE TABLE IF NOT EXISTS receiving_batches (
        batch_no TEXT PRIMARY KEY,
        scenario TEXT NOT NULL,
        state TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT (datetime('now'))
      );

      CREATE TABLE IF NOT EXISTS shipment_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        batch_no TEXT NOT NULL,
        shipment_no INTEGER NOT NULL,
        product_id INTEGER,
        section_no INTEGER NOT NULL,
        state TEXT NOT NULL DEFAULT 'provisional',
        UNIQUE (batch_no, shipment_no),
        FOREIGN KEY (product_id) REFERENCES product_varieties(id)
          DEFERRABLE INITIALLY DEFERRED
      );
      CREATE INDEX IF NOT EXISTS idx_shipment_batch ON shipment_items(batch_no);

      CREATE TABLE IF NOT EXISTS boxes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        batch_no TEXT NOT NULL,
        label TEXT NOT NULL,
        actual_no INTEGER NOT NULL,
        credential TEXT NOT NULL UNIQUE,
        section_no INTEGER NOT NULL,
        state TEXT NOT NULL DEFAULT 'provisional',
        UNIQUE (batch_no, actual_no)
      );
      CREATE INDEX IF NOT EXISTS idx_boxes_batch ON boxes(batch_no);

      CREATE TABLE IF NOT EXISTS inspections (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        batch_no TEXT NOT NULL,
        box_id INTEGER NOT NULL,
        code TEXT NOT NULL UNIQUE,
        section_no INTEGER NOT NULL,
        state TEXT NOT NULL DEFAULT 'provisional',
        FOREIGN KEY (box_id) REFERENCES boxes(id)
          DEFERRABLE INITIALLY DEFERRED
      );
      CREATE INDEX IF NOT EXISTS idx_inspections_batch ON inspections(batch_no);

      CREATE TABLE IF NOT EXISTS inspection_notes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        batch_no TEXT NOT NULL,
        inspection_id INTEGER NOT NULL,
        section_no INTEGER NOT NULL,
        body TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'provisional',
        FOREIGN KEY (inspection_id) REFERENCES inspections(id)
          DEFERRABLE INITIALLY DEFERRED
      );
      CREATE INDEX IF NOT EXISTS idx_notes_batch ON inspection_notes(batch_no);

      CREATE TABLE IF NOT EXISTS arrival_sections (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        batch_no TEXT NOT NULL,
        section_no INTEGER NOT NULL,
        west_credential TEXT,
        east_credential TEXT,
        state TEXT NOT NULL DEFAULT 'provisional',
        FOREIGN KEY (west_credential) REFERENCES boxes(credential)
        FOREIGN KEY (east_credential) REFERENCES boxes(credential)
      );
      CREATE INDEX IF NOT EXISTS idx_arrival_batch ON arrival_sections(batch_no);

      CREATE TABLE IF NOT EXISTS section_log (
        id INTEGER PRIMARY KEY,
        batch_no TEXT NOT NULL,
        section_no INTEGER NOT NULL,
        section_kind TEXT NOT NULL,
        status TEXT NOT NULL,
        detail TEXT,
        row_ids TEXT,
        run_count INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        UNIQUE (batch_no, section_no)
      );

      CREATE TABLE IF NOT EXISTS commit_events (
        id INTEGER PRIMARY KEY,
        batch_no TEXT NOT NULL,
        seq INTEGER NOT NULL,
        phase TEXT NOT NULL,
        raw_code INTEGER NOT NULL,
        outcome TEXT NOT NULL,
        detail TEXT,
        recorded_at TEXT NOT NULL DEFAULT (datetime('now'))
      );
      CREATE INDEX IF NOT EXISTS idx_commit_events_batch ON commit_events(batch_no);

      CREATE TABLE IF NOT EXISTS receipts (
        batch_no TEXT PRIMARY KEY,
        receipt_no TEXT NOT NULL UNIQUE,
        state TEXT NOT NULL,
        outer_commit_seq INTEGER NOT NULL DEFAULT 0,
        issued_at TEXT NOT NULL DEFAULT (datetime('now'))
      );
    SQL

    attr_reader :path, :db

    def self.open(path)
      store = new(path)
      store.prepare_schema!
      store
    end

    def initialize(path)
      @path = File.expand_path(path)
      FileUtils.mkdir_p(File.dirname(@path))
      @db = SQLite3::Database.new(@path)
      @db.extended_result_codes = true
      @db.busy_timeout = 0
      @db.execute("PRAGMA foreign_keys = ON")
      @db.journal_mode = "DELETE"
    end

    def prepare_schema!
      @db.execute_batch(SCHEMA)
      self
    end

    def journal_mode
      @db.journal_mode
    end

    def journal_path
      "#{@path}-journal"
    end

    def close
      @db.close unless @db.closed?
    end

    def closed?
      @db.closed?
    end

    # 供重开后的只读核对使用的独立连接。
    def self.reader(path)
      connection = SQLite3::Database.new(File.expand_path(path))
      connection.extended_result_codes = true
      connection.busy_timeout = 0
      connection
    end
  end

  # 审阅连接：在独立线程内打开自己的连接，启动一个读事务并持有 SHARED 锁，
  # 期间可通过 #query 在同一读快照上执行核对查询，#release! 结束读事务。
  class ReviewGate
    INITIAL_SQL = "SELECT COUNT(*) FROM receiving_batches"

    attr_reader :path, :error

    def initialize(path, initial_sql: INITIAL_SQL)
      @path = File.expand_path(path)
      @initial_sql = initial_sql
      @ready = Queue.new
      @jobs = Queue.new
      @finished = Queue.new
      @held = false
      @released = false
      @error = nil
      @thread = Thread.new { run_reviewer }
    end

    def wait_until_held
      message = @ready.pop
      raise WorkflowError, "审阅连接未能持有读锁: #{@error&.message}" if message == :start_error
      message
    end

    # 在审阅连接的读事务/快照上执行查询，返回行数组。
    def query(sql, bind = [])
      result_queue = Queue.new
      @jobs.push([sql, bind, result_queue])
      result = result_queue.pop
      raise WorkflowError, "审阅查询失败: #{@error&.message}" if result.is_a?(StandardError)
      result
    end

    def release!
      return if @released

      @released = true
      @jobs.push(:stop)
      @finished.pop
      nil
    end

    def join(timeout = 5)
      @thread.join(timeout)
    end

    def alive?
      @thread.alive?
    end

    def held?
      @held
    end

    private

    def run_reviewer
      reviewer = nil
      begin
        reviewer = SQLite3::Database.new(@path)
        reviewer.busy_timeout = 0
        reviewer.execute("BEGIN")
        reviewer.execute(@initial_sql)
        @held = true
        @ready.push(:held)

        loop do
          job = @jobs.pop
          break if job == :stop

          sql, bind, result_queue = job
          begin
            result_queue.push(reviewer.execute(sql, bind).to_a)
          rescue StandardError => error
            result_queue.push(error)
          end
        end

        reviewer.execute("COMMIT")
      rescue StandardError => error
        @error = error
        @ready.push(:start_error) unless @held
      ensure
        if reviewer
          begin
            reviewer.close unless reviewer.closed?
          rescue SQLite3::Exception
            nil
          end
        end
        @finished.push(:finished)
      end
    end
  end

  # 一个批次的最外层事务与分节保存点编排。
  class Batch
    attr_reader :store, :db, :batch_no, :scenario, :trace, :receipt_no, :state

    def initialize(store, batch_no, scenario:)
      @store = store
      @db = store.db
      @batch_no = batch_no
      @scenario = scenario
      @trace = CommitTrace.new(batch_no)
      @receipt_no = "RCPT-#{batch_no}"
      @state = :new
      @results_by_number = {}
      @sections_by_number = {}
      @run_counts = Hash.new(0)
    end

    def results
      @results_by_number.values
    end

    def run_count(number)
      @run_counts[number]
    end

    def run_counts
      @run_counts.dup
    end

    def transaction_active?
      @db.transaction_active?
    end

    def begin_outer!
      raise WorkflowError, "批次 #{batch_no} 的外层事务已开启" unless @state == :new

      @db.execute("BEGIN")
      @db.execute(
        "INSERT INTO receiving_batches(batch_no, scenario, state) VALUES (?, ?, 'open')",
        [batch_no, scenario]
      )
      @state = :open
      self
    end

    # 在独立 SAVEPOINT 中办理一个分节。业务写入由块内的 SectionContext 完成；
    # 块正常返回表示分节通过（仅暂签）；立即约束冲突只回滚该分节。
    def section(number, kind)
      raise WorkflowError, "批次 #{batch_no} 尚未开启外层事务" unless @state == :open

      @run_counts[number] += 1
      savepoint = savepoint_name(number)
      @db.execute("SAVEPOINT #{savepoint}")
      context = SectionContext.new(self, number, kind, savepoint)

      begin
        yield context
        context.write_log!
        @sections_by_number[number] = context
        result = SectionResult.new(
          number: number,
          kind: kind,
          status: "provisional_signed",
          row_ids: context.row_ids_hash,
          runs: @run_counts[number]
        )
        @results_by_number[number] = result
        result
      rescue SQLite3::ConstraintException => error
        rollback_savepoint(savepoint)
        status = constraint_status(error.code)
        write_rejected_log(number, kind, status, error)
        @sections_by_number.delete(number)
        result = SectionResult.new(
          number: number,
          kind: kind,
          status: status,
          code: error.code,
          message: first_line(error.message),
          runs: @run_counts[number]
        )
        @results_by_number[number] = result
        result
      end
    end

    # 撤节签：撤回一个已暂签通过的分节。按分节登记的写入顺序逆序删除，
    # 使箱、引用箱的检测、引用检测的说明在同一分节内整体撤销。
    def withdraw_section!(number, reason:)
      context = @sections_by_number.fetch(number) do
        raise WorkflowError, "分节 #{number} 没有可撤回的暂签记录"
      end

      context.removals.reverse_each do |table, identifier|
        validate_table!(table)
        @db.execute("DELETE FROM #{table} WHERE id = ?", [identifier])
      end

      @db.execute(
        "UPDATE section_log SET status = 'withdrawn', detail = ?
         WHERE batch_no = ? AND section_no = ?",
        ["撤节签: #{reason}", batch_no, number]
      )

      @sections_by_number.delete(number)
      result = SectionResult.new(
        number: number,
        kind: context.kind,
        status: "withdrawn",
        row_ids: context.row_ids_hash,
        runs: @run_counts[number]
      )
      @results_by_number[number] = result
      result
    end

    # 所有分节办理完毕、提交之前的收尾：暂签状态转为待落库终态，
    # 并把正式回单行放入同一事务——只有最外层 COMMIT 成功，回单才对外可见。
    def finalize!
      @db.execute(
        "UPDATE section_log SET status = 'committed'
         WHERE batch_no = ? AND status = 'provisional_signed'",
        [batch_no]
      )
      LIVE_TABLES.each do |table|
        @db.execute(
          "UPDATE #{table} SET state = 'committed'
           WHERE batch_no = ? AND state = 'provisional'",
          [batch_no]
        )
      end
      @db.execute(
        "INSERT INTO receipts(batch_no, receipt_no, state, outer_commit_seq)
         VALUES (?, ?, 'issued', 0)",
        [batch_no, receipt_no]
      )
      @db.execute(
        "UPDATE receiving_batches SET state = 'committed' WHERE batch_no = ?",
        [batch_no]
      )
      self
    end

    # 最外层提交，带原生 BUSY 重试。每次重试只重发 COMMIT，不重办任何分节。
    def commit!(on_busy: nil, deadline_seconds: 5.0, retry_interval: 0.02)
      deadline = Process.clock_gettime(Process::CLOCK_MONOTONIC) + deadline_seconds
      sequence = 0

      loop do
        sequence += 1
        attempt = attempt_native_commit(sequence)
        @trace.attempts << attempt

        case attempt.outcome
        when "ok"
          @state = :committed
          mark_receipt_sequence(sequence)
          record_commit_event(
            CommitAttempt.new(sequence: sequence, code: CODE_OK, outcome: "ok", at: Time.now)
          )
          return attempt
        when "busy"
          record_commit_event(attempt)
          on_busy&.call(self, attempt)
          sleep(retry_interval)
        when "foreign_key"
          @state = :foreign_key_failed
          raise BatchRolledBack.new(
            batch_no,
            attempt.code,
            "批次 #{batch_no} 的延期外键在最外层提交时失败: #{attempt.message}"
          )
        else
          raise WorkflowError, "批次 #{batch_no} 的外层提交出现未处理结果 code=#{attempt.code}"
        end

        raise CommitTimeout, "批次 #{batch_no} 等待提交超时" if
          Process.clock_gettime(Process::CLOCK_MONOTONIC) > deadline
      end
    end

    # 整批退回（真正的延期外键失败后调用）。失败的 COMMIT 通常仍保留事务，
    # ROLLBACK 后连接回到自动提交，可立即承接下一批。
    def rollback_all!
      @db.execute("ROLLBACK")
      @state = :rolled_back
      true
    rescue SQLite3::Exception
      @state = :rolled_back
      false
    end

    def live_counts
      LIVE_TABLES.to_h { |table| [table, count_in_batch(table)] }
                .merge("section_log" => count_in_batch("section_log"),
                       "commit_events" => count_in_batch("commit_events"),
                       "receipts" => count_in_batch("receipts"),
                       "receiving_batches" => count_in_batch("receiving_batches"))
    end

    def count_in_batch(table)
      validate_table!(table)
      @db.execute("SELECT COUNT(*) FROM #{table} WHERE batch_no = ?", [batch_no]).first.first
    end

    def section_log_rows
      @db.execute(
        "SELECT section_no, section_kind, status, detail, row_ids, run_count
         FROM section_log WHERE batch_no = ? ORDER BY section_no",
        [batch_no]
      )
    end

    private

    def attempt_native_commit(sequence)
      @db.execute("COMMIT")
      CommitAttempt.new(sequence: sequence, code: CODE_OK, outcome: "ok", at: Time.now)
    rescue SQLite3::BusyException => error
      CommitAttempt.new(sequence: sequence, code: error.code || CODE_BUSY, outcome: "busy",
                        at: Time.now, message: first_line(error.message))
    rescue SQLite3::ConstraintException => error
      outcome = foreign_key_code?(error.code) ? "foreign_key" : "constraint"
      CommitAttempt.new(sequence: sequence, code: error.code, outcome: outcome,
                        at: Time.now, message: first_line(error.message))
    end

    def record_commit_event(attempt)
      @db.execute(
        "INSERT INTO commit_events(batch_no, seq, phase, raw_code, outcome, detail)
         VALUES (?, ?, 'outer', ?, ?, ?)",
        [batch_no, attempt.sequence, attempt.code, attempt.outcome, attempt.message]
      )
    end

    def mark_receipt_sequence(sequence)
      @db.execute(
        "UPDATE receipts SET outer_commit_seq = ? WHERE batch_no = ?",
        [sequence, batch_no]
      )
    end

    def write_rejected_log(number, kind, status, error)
      @db.execute(
        "INSERT INTO section_log(batch_no, section_no, section_kind, status, detail, run_count)
         VALUES (?, ?, ?, ?, ?, ?)",
        [batch_no, number, kind, status, "native code #{error.code}: #{first_line(error.message)}",
         @run_counts[number]]
      )
    end

    def rollback_savepoint(savepoint)
      @db.execute("ROLLBACK TO SAVEPOINT #{savepoint}")
      @db.execute("RELEASE SAVEPOINT #{savepoint}")
    end

    def savepoint_name(number)
      safe_batch = batch_no.gsub(/[^A-Za-z0-9_]/, "_")
      "sp_#{safe_batch}_sec_#{number}"
    end

    def constraint_status(code)
      return "returned_unique" if unique_code?(code)
      return "returned_reference" if foreign_key_code?(code)

      "returned_constraint"
    end

    def unique_code?(code)
      code == CODE_CONSTRAINT_UNIQUE || (code & 0xff) == CODE_CONSTRAINT && (code >> 8) == 8
    end

    def foreign_key_code?(code)
      code == CODE_CONSTRAINT_FOREIGNKEY ||
        ((code & 0xff) == CODE_CONSTRAINT && (code >> 8) == 3)
    end

    def first_line(message)
      message.to_s.lines.first.to_s.strip
    end

    def validate_table!(table)
      raise WorkflowError, "非法表名: #{table.inspect}" unless TABLE_WHITELIST.include?(table)
    end
  end

  # 分节上下文：块内通过 #insert 写入并登记原生行号与逆序删除清单。
  class SectionContext
    attr_reader :number, :kind, :savepoint, :row_ids, :removals

    def initialize(batch, number, kind, savepoint)
      @batch = batch
      @number = number
      @kind = kind
      @savepoint = savepoint
      @row_ids = {}
      @removals = []
    end

    def insert(sql, bind = [])
      @batch.db.execute(sql, bind)
      identifier = @batch.db.last_insert_row_id
      table = sql[/INSERT\s+INTO\s+["`]?([A-Za-z0-9_]+)/i, 1]
      raise WorkflowError, "无法从 SQL 识别分节表名: #{sql.lines.first.strip}" unless table

      (@row_ids[table] ||= []) << identifier
      @removals << [table, identifier]
      identifier
    end

    def execute(sql, bind = [])
      @batch.db.execute(sql, bind)
    end

    def row_ids_hash
      @row_ids.transform_values(&:dup)
    end

    def write_log!
      @batch.db.execute(
        "INSERT INTO section_log(batch_no, section_no, section_kind, status, row_ids, run_count)
         VALUES (?, ?, ?, 'provisional_signed', ?, ?)",
        [@batch.batch_no, @number, @kind, JSON.generate(@row_ids), @batch.run_count(@number)]
      )
    end
  end

  # BUSY 等待窗口中的两面视图：写连接事务内可见计数 + 审阅连接快照计数。
  class WaitView
    REVIEW_VIEW_SQL = <<~SQL.freeze
      SELECT
        (SELECT COUNT(*) FROM receiving_batches WHERE batch_no = ?),
        (SELECT COUNT(*) FROM shipment_items WHERE batch_no = ?),
        (SELECT COUNT(*) FROM boxes WHERE batch_no = ?),
        (SELECT COUNT(*) FROM receipts WHERE batch_no = ?)
    SQL

    attr_reader :writer_counts, :reviewer_counts, :commit_codes

    def initialize(writer_counts, reviewer_counts, commit_codes)
      @writer_counts = writer_counts
      @reviewer_counts = reviewer_counts
      @commit_codes = commit_codes
    end

    def self.capture(batch_no, gate, batch)
      writer_counts = batch.live_counts
      reviewer_counts =
        if gate
          gate.query(REVIEW_VIEW_SQL, [batch_no] * 4).first
        end
      new(writer_counts, reviewer_counts, batch.trace.codes)
    end
  end

  # 高层收货办理服务：把两段叙事编排成可直接调用的用例。
  class Service
    SHIPMENT_INSERT = <<~SQL.freeze
      INSERT INTO shipment_items(batch_no, shipment_no, product_id, section_no, state)
      VALUES (?, ?, ?, ?, 'provisional')
    SQL

    attr_reader :store

    def initialize(path)
      @store = Store.open(path)
    end

    def self.reopen(path)
      new(path)
    end

    def close
      @store.close
    end

    def closed?
      @store.closed?
    end

    def path
      @store.path
    end

    def journal_mode
      @store.journal_mode
    end

    # 第一段叙事：短单。
    # 货件1先指向尚不存在的品种2（延期外键容忍）；重复登记货件1触发立即唯一
    # 冲突，只退重复的第二节；最后品种2入表补齐。审阅持有读锁时首次提交
    # 原生 BUSY，等待期不重做分节；审阅结束后同批提交，各有效分节一次。
    def short_order!(batch_no: "B-SHORT-001", review: true, supply_product: true, observer: nil)
      gate = ReviewGate.new(path) if review
      gate&.wait_until_held

      batch = Batch.new(store, batch_no, scenario: "short_order")
      batch.begin_outer!

      shipment_id = nil
      product_id = nil

      batch.section(1, "shipment_one_points_to_product_two") do |context|
        shipment_id = context.insert(SHIPMENT_INSERT, [batch_no, 1, 2, 1])
      end

      batch.section(2, "duplicate_registration_of_shipment_one") do |context|
        context.insert(SHIPMENT_INSERT, [batch_no, 1, 2, 2])
      end

      if supply_product
        batch.section(3, "product_variety_two_enters_table") do |context|
          product_id = context.insert(
            "INSERT INTO product_varieties(id, code, name, supplied_by_batch)
             VALUES (2, 'P-002', '品种二', ?)",
            [batch_no]
          )
        end
      end

      batch.finalize!

      wait_views = []
      begin
        batch.commit!(on_busy: lambda do |current, attempt|
          view = WaitView.capture(batch_no, gate, current)
          wait_views << view
          observer&.call(view, current, attempt)
          gate&.release!
        end)
      rescue BatchRolledBack
        gate&.release! rescue nil
        gate&.join
        raise
      ensure
        gate&.join
      end

      ScenarioOutcome.new(
        batch_no: batch_no,
        batch: batch,
        gate: gate,
        wait_views: wait_views,
        shipment_id: shipment_id,
        product_id: product_id
      )
    end

    # 缺品种对照：始终不补品种2，最外层提交触发真正的延期外键失败，整批退回；
    # 原连接随后在同一 Store 上承接下一批并正常落库。
    def missing_product_control!(control_batch_no: "B-CTRL-NO-PRODUCT",
                                 next_batch_no: "B-AFTER-ROLLBACK")
      batch = Batch.new(store, control_batch_no, scenario: "missing_product_control")
      batch.begin_outer!

      control_shipment_id = nil
      batch.section(1, "shipment_points_to_missing_product") do |context|
        control_shipment_id = context.insert(SHIPMENT_INSERT, [control_batch_no, 1, 2, 1])
      end
      batch.section(2, "duplicate_registration_of_shipment_one") do |context|
        context.insert(SHIPMENT_INSERT, [control_batch_no, 1, 2, 2])
      end

      batch.finalize!

      failure = nil
      begin
        batch.commit!
      rescue BatchRolledBack => error
        failure = error
        batch.rollback_all!
      end

      next_outcome = simple_committed_batch!(next_batch_no)

      ScenarioOutcome.new(
        batch_no: control_batch_no,
        batch: batch,
        rolled_back: !failure.nil?,
        failure_code: failure&.code,
        failure_message: failure&.message,
        control_shipment_id: control_shipment_id,
        next_outcome: next_outcome
      )
    end

    # 整批退回后同一连接承接的普通批次。
    def simple_committed_batch!(batch_no)
      batch = Batch.new(store, batch_no, scenario: "connection_reuse_after_rollback")
      batch.begin_outer!

      product_id = nil
      shipment_id = nil
      batch.section(1, "product_three") do |context|
        product_id = context.insert(
          "INSERT INTO product_varieties(id, code, name, supplied_by_batch)
           VALUES (3, 'P-003', '品种三', ?)",
          [batch_no]
        )
      end
      batch.section(2, "shipment_one_to_product_three") do |context|
        shipment_id = context.insert(SHIPMENT_INSERT, [batch_no, 1, 3, 2])
      end
      batch.finalize!
      batch.commit!

      ScenarioOutcome.new(batch_no: batch_no, batch: batch, product_id: product_id,
                          shipment_id: shipment_id)
    end

    # 第二段叙事之一：东箱暂签实际号1后退节，西箱随后复用实际号1并取得真凭据；
    # 来件混合引用西箱真凭据与迟到的东箱旧凭据，该节立即外键失败整节退回；
    # 只含西箱凭据的来件节正常落库并可正式查到。
    def credential_order!(batch_no: "B-BOX-CREDENTIAL")
      batch = Batch.new(store, batch_no, scenario: "box_credential_reference")
      batch.begin_outer!

      east_box_id = nil
      west_box_id = nil
      west_arrival_id = nil

      batch.section(1, "east_box_provisionally_signed_actual_one") do |context|
        east_box_id = context.insert(
          "INSERT INTO boxes(batch_no, label, actual_no, credential, section_no, state)
           VALUES (?, '东箱', 1, 'CRED-EAST-OLD', 1, 'provisional')",
          [batch_no]
        )
      end

      batch.withdraw_section!(1, reason: "东箱已暂签实际号1，随后退节")

      batch.section(2, "west_box_reuses_actual_one_with_real_credential") do |context|
        west_box_id = context.insert(
          "INSERT INTO boxes(batch_no, label, actual_no, credential, section_no, state)
           VALUES (?, '西箱', 1, 'CRED-WEST-REAL', 2, 'provisional')",
          [batch_no]
        )
      end

      batch.section(3, "arrival_section_mixes_west_real_and_east_stale_credentials") do |context|
        context.insert(
          "INSERT INTO arrival_sections(batch_no, section_no, west_credential, east_credential, state)
           VALUES (?, 3, 'CRED-WEST-REAL', 'CRED-EAST-OLD', 'provisional')",
          [batch_no]
        )
      end

      batch.section(4, "arrival_section_with_west_credential_only") do |context|
        west_arrival_id = context.insert(
          "INSERT INTO arrival_sections(batch_no, section_no, west_credential, east_credential, state)
           VALUES (?, 4, 'CRED-WEST-REAL', NULL, 'provisional')",
          [batch_no]
        )
      end

      batch.finalize!
      batch.commit!

      ScenarioOutcome.new(
        batch_no: batch_no,
        batch: batch,
        east_box_id: east_box_id,
        west_box_id: west_box_id,
        west_arrival_id: west_arrival_id
      )
    end

    # 第二段叙事之二：等待外层提交（首次 COMMIT BUSY）期间收到撤节签。
    # withdraw=:east 时东箱链（东箱 + 引用它的检测 + 引用检测的说明）整体撤销，
    # 西箱与西检原样留在同批；withdraw=:west 为镜像对照，最终只留东箱链。
    def cascade_batch!(batch_no:, withdraw: :east, review: true, observer: nil)
      raise WorkflowError, "withdraw 必须是 :east 或 :west" unless %i[east west].include?(withdraw)

      gate = ReviewGate.new(path) if review
      gate&.wait_until_held

      batch = Batch.new(store, batch_no, scenario: "cascade_withdraw_#{withdraw}")
      batch.begin_outer!

      east_box_id = nil
      east_inspection_id = nil
      east_note_id = nil
      west_box_id = nil
      west_inspection_id = nil

      batch.section(1, "east_box_chain_box_inspection_note") do |context|
        east_box_id = context.insert(
          "INSERT INTO boxes(batch_no, label, actual_no, credential, section_no, state)
           VALUES (?, '东箱', 1, 'CRED-EAST-CHAIN', 1, 'provisional')",
          [batch_no]
        )
        east_inspection_id = context.insert(
          "INSERT INTO inspections(batch_no, box_id, code, section_no, state)
           VALUES (?, ?, 'INS-EAST-1', 1, 'provisional')",
          [batch_no, east_box_id]
        )
        east_note_id = context.insert(
          "INSERT INTO inspection_notes(batch_no, inspection_id, section_no, body, state)
           VALUES (?, ?, 1, '东箱检测说明（随东检同撤）', 'provisional')",
          [batch_no, east_inspection_id]
        )
      end

      batch.section(2, "west_box_chain_box_inspection") do |context|
        west_box_id = context.insert(
          "INSERT INTO boxes(batch_no, label, actual_no, credential, section_no, state)
           VALUES (?, '西箱', 2, 'CRED-WEST-CHAIN', 2, 'provisional')",
          [batch_no]
        )
        west_inspection_id = context.insert(
          "INSERT INTO inspections(batch_no, box_id, code, section_no, state)
           VALUES (?, ?, 'INS-WEST-1', 2, 'provisional')",
          [batch_no, west_box_id]
        )
      end

      batch.finalize!

      wait_views = []
      begin
        batch.commit!(on_busy: lambda do |current, attempt|
          before_view = WaitView.capture(batch_no, gate, current)
          wait_views << before_view
          observer&.call(before_view, current, attempt, :before_withdraw)

          target_number = withdraw == :west ? 2 : 1
          target_label = withdraw == :west ? "西箱" : "东箱"
          current.withdraw_section!(
            target_number,
            reason: "等待提交期间收到撤节签，撤销#{target_label}及其检测、说明"
          )

          after_view = WaitView.capture(batch_no, gate, current)
          wait_views << after_view
          observer&.call(after_view, current, attempt, :after_withdraw)

          gate&.release!
        end)
      rescue BatchRolledBack
        gate&.release! rescue nil
        gate&.join
        raise
      ensure
        gate&.join
      end

      ScenarioOutcome.new(
        batch_no: batch_no,
        batch: batch,
        gate: gate,
        wait_views: wait_views,
        east_box_id: east_box_id,
        east_inspection_id: east_inspection_id,
        east_note_id: east_note_id,
        west_box_id: west_box_id,
        west_inspection_id: west_inspection_id
      )
    end

    # 落库后漏回单、重开连接时，按批号还原原找到的货件与品种关系。
    def find_batch_snapshot(batch_no)
      batch_row = store.db.execute(
        "SELECT batch_no, scenario, state FROM receiving_batches WHERE batch_no = ?",
        [batch_no]
      ).first

      shipment_rows = store.db.execute(<<~SQL, [batch_no])
        SELECT s.id, s.shipment_no, s.product_id, s.section_no, s.state,
               p.code, p.name
        FROM shipment_items s
        LEFT JOIN product_varieties p ON p.id = s.product_id
        WHERE s.batch_no = ?
        ORDER BY s.shipment_no, s.id
      SQL

      shipments = shipment_rows.map do |row|
        {
          shipment_id: row[0],
          shipment_no: row[1],
          product_id: row[2],
          section_no: row[3],
          state: row[4],
          product_code: row[5],
          product_name: row[6]
        }
      end

      { batch: batch_row, shipments: shipments }
    end

    def receipt_for(batch_no)
      store.db.execute(
        "SELECT batch_no, receipt_no, state, outer_commit_seq FROM receipts WHERE batch_no = ?",
        [batch_no]
      ).first
    end

    def delete_receipt!(batch_no)
      store.db.execute("DELETE FROM receipts WHERE batch_no = ?", [batch_no])
      nil
    end

    # 漏回单补开：业务数据已落库，仅补正式回单行，提交序号取自原生提交台账。
    def reissue_receipt!(batch_no)
      existing = receipt_for(batch_no)
      return existing if existing

      sequence = store.db.execute(
        "SELECT COALESCE(MAX(seq), 0) FROM commit_events WHERE batch_no = ? AND outcome = 'ok'",
        [batch_no]
      ).first.first

      receipt_no = "RCPT-#{batch_no}"
      store.db.execute(
        "INSERT INTO receipts(batch_no, receipt_no, state, outer_commit_seq)
         VALUES (?, ?, 'issued', ?)",
        [batch_no, receipt_no, sequence]
      )
      receipt_for(batch_no)
    end

    def boxes_for(batch_no)
      store.db.execute(
        "SELECT id, label, actual_no, credential, section_no, state
         FROM boxes WHERE batch_no = ? ORDER BY id",
        [batch_no]
      ).map do |id, label, actual_no, credential, section_no, state|
        { id: id, label: label, actual_no: actual_no, credential: credential,
          section_no: section_no, state: state }
      end
    end

    def inspections_for(batch_no)
      store.db.execute(
        "SELECT i.id, i.box_id, i.code, i.section_no, i.state, b.label
         FROM inspections i JOIN boxes b ON b.id = i.box_id
         WHERE i.batch_no = ? ORDER BY i.id",
        [batch_no]
      ).map do |id, box_id, code, section_no, state, box_label|
        { id: id, box_id: box_id, code: code, section_no: section_no,
          state: state, box_label: box_label }
      end
    end

    def notes_for(batch_no)
      store.db.execute(
        "SELECT n.id, n.inspection_id, n.body, n.state, i.code AS inspection_code
         FROM inspection_notes n
         JOIN inspections i ON i.id = n.inspection_id
         WHERE n.batch_no = ? ORDER BY n.id",
        [batch_no]
      ).map do |id, inspection_id, body, state, inspection_code|
        { id: id, inspection_id: inspection_id, body: body, state: state,
          inspection_code: inspection_code }
      end
    end

    def arrival_records_for(batch_no)
      store.db.execute(
        "SELECT id, section_no, west_credential, east_credential, state
         FROM arrival_sections WHERE batch_no = ? ORDER BY id",
        [batch_no]
      ).map do |id, section_no, west_credential, east_credential, state|
        { id: id, section_no: section_no, west_credential: west_credential,
          east_credential: east_credential, state: state }
      end
    end

    def section_states_for(batch_no)
      store.db.execute(
        "SELECT section_no, status FROM section_log WHERE batch_no = ? ORDER BY section_no",
        [batch_no]
      ).map { |number, status| [number, status] }
    end

    def commit_codes_for(batch_no)
      store.db.execute(
        "SELECT seq, raw_code, outcome FROM commit_events WHERE batch_no = ? ORDER BY id",
        [batch_no]
      ).map { |seq, code, outcome| [seq, code, outcome] }
    end

    # 重开后核对：分节终态、原生提交码序列、各分节登记行号的存废必须与运行
    # 时记录彼此对应；回单必须存在。任何不一致都抛 CorrelationError。
    def self.verify_correspondence!(outcome, reopened)
      batch_no = outcome.batch_no
      db = reopened.store.db
      report = {}

      expected_states = outcome.sections.map do |result|
        final_status = result.status == "provisional_signed" ? "committed" : result.status
        [result.number, final_status]
      end
      actual_states = reopened.section_states_for(batch_no)
      report[:section_states] = { expected: expected_states, actual: actual_states }
      raise CorrelationError, "分节状态不对应 #{batch_no}: #{actual_states.inspect}" unless
        expected_states == actual_states

      expected_commits = outcome.batch.trace.attempts.map do |attempt|
        [attempt.sequence, attempt.code, attempt.outcome]
      end
      actual_commits = reopened.commit_codes_for(batch_no)
      report[:commit_results] = { expected: expected_commits, actual: actual_commits }
      raise CorrelationError, "原生提交结果不对应 #{batch_no}: #{actual_commits.inspect}" unless
        expected_commits == actual_commits

      row_report = []
      batch_columns = { "product_varieties" => "supplied_by_batch" }
      outcome.sections.each do |result|
        final_status = expected_states.to_h[result.number]
        (result.row_ids || {}).each do |table, identifiers|
          batch_column = batch_columns.fetch(table, "batch_no")
          identifiers.each do |identifier|
            exists = db.execute(
              "SELECT 1 FROM #{table} WHERE id = ? AND #{batch_column} = ?",
              [identifier, batch_no]
            ).first
            should_exist = final_status == "committed"
            if should_exist && !exists
              raise CorrelationError, "重开后缺少应存在的行 #{table}##{identifier}（#{batch_no}）"
            end
            if !should_exist && exists
              raise CorrelationError, "重开后仍存在应撤销的行 #{table}##{identifier}（#{batch_no}）"
            end
            row_report << [table, identifier, final_status, !exists.nil?]
          end
        end
      end
      report[:row_ids] = row_report

      receipt = reopened.receipt_for(batch_no)
      raise CorrelationError, "重开后缺少正式回单 #{batch_no}" unless receipt && receipt[2] == "issued"
      report[:receipt] = receipt

      report
    end
  end
end
