# frozen_string_literal: true

# GSB1109-PERSONAL-43903
# 补货批次外键冲突诊断验证包（Sequel + SQLite 样本）。
#
# 本文件是自包含的诊断内核：
#   1. 建立与真实导入同构的 SQLite 对账样本（缓存规则、基准账本、仓行、
#      库存表触发器、汇总表、汇总改写记录、延迟外键）；
#   2. 用与实际导入相同的源单顺序和外层提交规则复现整批交库失败；
#   3. 自动反查最小冲突源单、归并实际写入的表、批末首个拒绝约束；
#   4. 区分“SQL 未发出 / 触发器候选值 / 真正提交”三种状态；
#   5. 提供保存点内预检与真实提交边界延迟场景的可指仓行用例；
#   6. 给出甲乙联合受理计划与“真正交库”参考实现的行级等价校验。

require 'json'
require 'fileutils'
require 'digest'
require 'time'

module GsbBatchDiagnostic
  VERSION = '1.0.0'

  WORKSPACE_ROOT = File.expand_path('..', __dir__)
  DIAG_DIR = File.join(WORKSPACE_ROOT, 'diagnostics')
  FIXTURE_PATH = File.join(DIAG_DIR, 'fixtures', 'source_orders.json')
  DEFAULT_TMP_DIR = File.join(DIAG_DIR, 'tmp')

  CANONICAL_ORDER = %w[SRC-JIA SRC-YI SRC-BING SRC-DING].freeze
  MINIMAL_CONFLICT_PAIR = %w[SRC-JIA SRC-BING].freeze
  JOINT_ACCEPT_PAIR = %w[SRC-JIA SRC-YI].freeze

  # 批末整批复现时唯一（因而最先）拒绝的约束：
  # summary_rewrite 的复合外键要求“被改写前的关联”必须存在于
  # summary_origin_binding（原有外键关联登记）中。
  TARGET_CONSTRAINT = 'fk_summary_rewrite_origin_assoc'
  SHELF_DELAY_CONSTRAINT = 'fk_inventory_movement_shelf'

  BUSINESS_TABLES = %w[
    source_doc shelf cached_import_rules baseline_ledger
    summary_origin_binding stock_summary inventory_movement
    summary_rewrite trigger_candidate_event
  ].freeze

  # 已声明约束的逻辑名 -> 物理外键坐标。SQLite 的 PRAGMA foreign_key_list
  # 不保留约束名，诊断器按子表/列/父表映射回这里的名字。
  CONSTRAINT_REGISTRY = {
    'fk_movement_doc' => {
      child_table: 'inventory_movement', child_columns: %w[doc_no],
      parent_table: 'source_doc', parent_columns: %w[doc_no],
      story: '库存行引用源单登记'
    },
    'fk_inventory_movement_shelf' => {
      child_table: 'inventory_movement', child_columns: %w[shelf_code],
      parent_table: 'shelf', parent_columns: %w[shelf_code],
      story: '库存表触发器归并后，延迟校验对应的货架（仓行）'
    },
    'fk_summary_shelf' => {
      child_table: 'stock_summary', child_columns: %w[shelf_code],
      parent_table: 'shelf', parent_columns: %w[shelf_code],
      story: '汇总当前归并仓行的外键'
    },
    'fk_origin_binding_shelf' => {
      child_table: 'summary_origin_binding', child_columns: %w[origin_shelf_code],
      parent_table: 'shelf', parent_columns: %w[shelf_code],
      story: '原有汇总-仓行关联的外键'
    },
    'fk_rewrite_summary' => {
      child_table: 'summary_rewrite', child_columns: %w[summary_no],
      parent_table: 'stock_summary', parent_columns: %w[summary_no],
      story: '改写记录指向被改写的汇总编号'
    },
    'fk_rewrite_to_shelf' => {
      child_table: 'summary_rewrite', child_columns: %w[to_shelf_code],
      parent_table: 'shelf', parent_columns: %w[shelf_code],
      story: '改写后的候选仓行外键'
    },
    'fk_summary_rewrite_origin_assoc' => {
      child_table: 'summary_rewrite', child_columns: %w[summary_no from_shelf_code],
      parent_table: 'summary_origin_binding', parent_columns: %w[summary_no origin_shelf_code],
      story: '同一汇总编号的改写，其改写前关联必须仍在原有外键关联内；甲乙丙链式改写在批末被此约束先拒绝'
    }
  }.freeze

  # 引导 Sequel（仓库内快照）与 SQLite 适配器。
  # 注意：在 `bundle exec` 下，Bundler 评估 path gemspec 时可能已提前
  # require 了 sequel/version.rb，留下只含版本常量的半成品 Sequel 模块；
  # 因此不能用 defined?(Sequel) 判断，必须始终 require 完整入口。
  def self.boot!
    sequel_lib = File.join(WORKSPACE_ROOT, 'lib')
    $LOAD_PATH.unshift(sequel_lib) unless $LOAD_PATH.include?(sequel_lib)
    require 'sequel'

    unless defined?(SQLite3::Database)
      vendored = Dir.glob(File.join(WORKSPACE_ROOT, '.gems', 'ruby', '*', 'gems', 'sqlite3-*', 'lib'))
      vendored.each { |path| $LOAD_PATH.unshift(path) }
      require 'sqlite3'
    end
    true
  end

  def self.fixtures
    @fixtures ||= JSON.parse(File.read(FIXTURE_PATH))
  end

  def self.doc(doc_no, fx = fixtures)
    fx['docs'].find { |d| d['doc_no'] == doc_no } ||
      fx['probe_docs'].find { |d| d['doc_no'] == doc_no } ||
      raise(ArgumentError, "未知源单 #{doc_no}")
  end

  def self.canonical_docs(subset = CANONICAL_ORDER, fx = fixtures)
    order = fx['canonical_order']
    selected = order & Array(subset)
    selected.map { |no| doc(no, fx) }
  end

  def self.probe_doc(doc_no, fx = fixtures)
    fx['probe_docs'].find { |d| d['doc_no'] == doc_no } or raise(ArgumentError, "未知探针 #{doc_no}")
  end

  # 样本库 DDL。所有业务外键均声明为 DEFERRABLE INITIALLY DEFERRED，
  # 与真实导入“外层事务 + 提交边界统一校验”的规则一致。
  SCHEMA_SQL = <<~SQL
    CREATE TABLE cached_import_rules (
      rule_code TEXT PRIMARY KEY,
      rule_name TEXT NOT NULL,
      rule_version INTEGER NOT NULL,
      severity TEXT NOT NULL CHECK (severity IN ('block','warn','info')),
      payload TEXT NOT NULL,
      cached_at TEXT NOT NULL
    );

    CREATE TABLE baseline_ledger (
      entry_id INTEGER PRIMARY KEY,
      summary_no TEXT NOT NULL,
      shelf_code TEXT NOT NULL,
      sku TEXT NOT NULL,
      opening_qty INTEGER NOT NULL,
      booked_at TEXT NOT NULL
    );

    CREATE TABLE shelf (
      shelf_code TEXT PRIMARY KEY,
      warehouse_code TEXT NOT NULL,
      zone TEXT,
      status TEXT NOT NULL DEFAULT 'ACTIVE',
      provided_by_doc TEXT,
      created_at TEXT NOT NULL
    );

    CREATE TABLE summary_origin_binding (
      summary_no TEXT NOT NULL,
      origin_shelf_code TEXT NOT NULL,
      created_at TEXT NOT NULL,
      PRIMARY KEY (summary_no, origin_shelf_code),
      CONSTRAINT fk_origin_binding_shelf
        FOREIGN KEY (origin_shelf_code) REFERENCES shelf(shelf_code)
        DEFERRABLE INITIALLY DEFERRED
    );

    CREATE TABLE source_doc (
      doc_no TEXT PRIMARY KEY,
      group_label TEXT NOT NULL,
      sequence INTEGER NOT NULL,
      title TEXT,
      status TEXT NOT NULL DEFAULT 'APPLIED',
      applied_at TEXT NOT NULL
    );

    CREATE TABLE stock_summary (
      summary_no TEXT PRIMARY KEY,
      shelf_code TEXT NOT NULL,
      total_qty INTEGER NOT NULL DEFAULT 0,
      movement_count INTEGER NOT NULL DEFAULT 0,
      last_doc_no TEXT,
      updated_at TEXT NOT NULL,
      CONSTRAINT fk_summary_shelf
        FOREIGN KEY (shelf_code) REFERENCES shelf(shelf_code)
        DEFERRABLE INITIALLY DEFERRED
    );

    CREATE TABLE inventory_movement (
      movement_id INTEGER PRIMARY KEY AUTOINCREMENT,
      doc_no TEXT NOT NULL,
      line_no INTEGER NOT NULL,
      sku TEXT NOT NULL,
      qty INTEGER NOT NULL,
      shelf_code TEXT NOT NULL,
      summary_no TEXT NOT NULL,
      posted_at TEXT NOT NULL,
      CONSTRAINT fk_movement_doc
        FOREIGN KEY (doc_no) REFERENCES source_doc(doc_no)
        DEFERRABLE INITIALLY DEFERRED,
      CONSTRAINT fk_inventory_movement_shelf
        FOREIGN KEY (shelf_code) REFERENCES shelf(shelf_code)
        DEFERRABLE INITIALLY DEFERRED
    );

    CREATE TABLE summary_rewrite (
      rewrite_id INTEGER PRIMARY KEY AUTOINCREMENT,
      summary_no TEXT NOT NULL,
      from_shelf_code TEXT NOT NULL,
      to_shelf_code TEXT NOT NULL,
      doc_no TEXT NOT NULL,
      line_no INTEGER NOT NULL,
      rewritten_at TEXT NOT NULL,
      CONSTRAINT fk_rewrite_summary
        FOREIGN KEY (summary_no) REFERENCES stock_summary(summary_no)
        DEFERRABLE INITIALLY DEFERRED,
      CONSTRAINT fk_rewrite_to_shelf
        FOREIGN KEY (to_shelf_code) REFERENCES shelf(shelf_code)
        DEFERRABLE INITIALLY DEFERRED,
      CONSTRAINT fk_summary_rewrite_origin_assoc
        FOREIGN KEY (summary_no, from_shelf_code)
        REFERENCES summary_origin_binding(summary_no, origin_shelf_code)
        DEFERRABLE INITIALLY DEFERRED
    );

    CREATE TABLE trigger_candidate_event (
      event_id INTEGER PRIMARY KEY AUTOINCREMENT,
      doc_no TEXT NOT NULL,
      line_no INTEGER NOT NULL,
      summary_no TEXT NOT NULL,
      shelf_code TEXT NOT NULL,
      qty INTEGER NOT NULL,
      trigger_name TEXT NOT NULL,
      candidate_json TEXT NOT NULL,
      emitted_at TEXT NOT NULL
    );

    -- 库存表触发器：每笔库存写入都给汇总归并一笔（UPSERT 改写同一汇总编号），
    -- 并把触发器产生的候选值记入 trigger_candidate_event。
    CREATE TRIGGER trg_inventory_ai_summary
    AFTER INSERT ON inventory_movement
    FOR EACH ROW
    BEGIN
      INSERT INTO stock_summary
        (summary_no, shelf_code, total_qty, movement_count, last_doc_no, updated_at)
      VALUES
        (NEW.summary_no, NEW.shelf_code, NEW.qty, 1, NEW.doc_no, NEW.posted_at)
      ON CONFLICT(summary_no) DO UPDATE SET
        shelf_code = excluded.shelf_code,
        total_qty = stock_summary.total_qty + excluded.total_qty,
        movement_count = stock_summary.movement_count + 1,
        last_doc_no = excluded.last_doc_no,
        updated_at = excluded.updated_at;

      INSERT INTO trigger_candidate_event
        (doc_no, line_no, summary_no, shelf_code, qty, trigger_name, candidate_json, emitted_at)
      VALUES
        (NEW.doc_no, NEW.line_no, NEW.summary_no, NEW.shelf_code, NEW.qty,
         'trg_inventory_ai_summary',
         json_object('summary_no', NEW.summary_no, 'shelf_code', NEW.shelf_code,
                     'qty', NEW.qty, 'doc_no', NEW.doc_no, 'line_no', NEW.line_no),
         NEW.posted_at);
    END;

    -- 新汇总编号的首次关联登记为“原有外键关联”（只登记不改写）。
    CREATE TRIGGER trg_summary_ai_origin
    AFTER INSERT ON stock_summary
    FOR EACH ROW
    BEGIN
      INSERT OR IGNORE INTO summary_origin_binding
        (summary_no, origin_shelf_code, created_at)
      VALUES (NEW.summary_no, NEW.shelf_code, NEW.updated_at);
    END;

    -- 汇总行被归并改写时，记录“从哪个仓行关联改写为哪个仓行关联”。
    -- 批末延迟外键 fk_summary_rewrite_origin_assoc 校验改写前关联是否属于
    -- 原有外键关联登记。
    CREATE TRIGGER trg_summary_au_rewrite
    AFTER UPDATE ON stock_summary
    FOR EACH ROW
    WHEN OLD.shelf_code IS NOT NEW.shelf_code
      OR OLD.total_qty IS NOT NEW.total_qty
    BEGIN
      INSERT INTO summary_rewrite
        (summary_no, from_shelf_code, to_shelf_code, doc_no, line_no, rewritten_at)
      VALUES
        (NEW.summary_no, OLD.shelf_code, NEW.shelf_code, NEW.last_doc_no,
         (SELECT line_no FROM inventory_movement
           WHERE doc_no = NEW.last_doc_no AND summary_no = NEW.summary_no
           ORDER BY movement_id DESC LIMIT 1),
         NEW.updated_at);
    END;
  SQL

  # 捕获全部发往 SQLite 的 SQL（含 Sequel 事务/保存点语句与绑定参数）。
  class SqlTrace
    attr_reader :messages

    def initialize
      @messages = []
      @mutex = Mutex.new
    end

    def info(message)
      @mutex.synchronize { @messages << message.to_s }
    end

    def warn(message)
      info("[warn] #{message}")
    end

    def error(message)
      info("[error] #{message}")
    end

    def joined
      @messages.join("\n")
    end

    def writes_for?(table)
      @messages.any? { |m| m =~ /INSERT\s+INTO\s+[`"\[]?#{Regexp.escape(table)}[`"\]]?\b/i ||
                            m =~ /UPDATE\s+[`"\[]?#{Regexp.escape(table)}[`"\]]?\b/i }
    end

    def insert_count(table)
      pattern = /INSERT\s+INTO\s+[`"\[]?#{Regexp.escape(table)}[`"\]]?\b/i
      @messages.count { |m| m =~ pattern }
    end

    def savepoint_statements
      @messages.select { |m| m =~ /SAVEPOINT|RELEASE\s+SAVEPOINT|ROLLBACK\s+TO\s+SAVEPOINT/i }
    end
  end

  # 一条预检/边界发现，coordinate 始终尽量指到具体仓行。
  Finding = Struct.new(:rule_code, :severity, :table, :column, :coordinate,
                        :shelf_code, :constraint, :detail, keyword_init: true) do
    def message
      parts = []
      parts << "[#{severity}] #{rule_code || constraint || 'diagnostic'}"
      parts << "#{table}.#{column}" if table && column
      parts << coordinate if coordinate
      parts << detail if detail
      parts.join(' @ ')
    end
  end

  # 连接样本库。Sequel 的 sqlite 适配器默认开启 PRAGMA foreign_keys=ON。
  def self.connect(path, tracer: nil)
    boot!
    db = Sequel.connect(adapter: :sqlite, database: path)
    db.loggers << tracer if tracer
    db
  end

  def self.sqlite_version(db)
    db.fetch('SELECT sqlite_version() AS v').get
  end

  # 建立（或重建）原始对账样本库：缓存规则 + 基准账本 + 基线仓行/汇总/关联。
  def self.create_sample_db(path, fx: fixtures)
    FileUtils.rm_f(path)
    FileUtils.mkdir_p(File.dirname(path))
    db = connect(path)
    begin
      db.synchronize { |conn| conn.execute_batch(SCHEMA_SQL) }
      seed!(db, fx)
    ensure
      db.disconnect
    end
    path
  end

  def self.seed!(db, fx)
    fx['baseline']['cached_rules'].each do |r|
      db[:cached_import_rules].insert(
        rule_code: r['rule_code'], rule_name: r['rule_name'],
        rule_version: r['rule_version'], severity: r['severity'],
        payload: JSON.generate(r['payload']), cached_at: r['cached_at']
      )
    end

    fx['baseline']['shelves'].each do |s|
      db[:shelf].insert(
        shelf_code: s['shelf_code'], warehouse_code: s['warehouse_code'],
        zone: s['zone'], status: s['status'],
        provided_by_doc: s['provided_by_doc'], created_at: s['created_at']
      )
    end

    # 原有外键关联先于汇总主行登记；汇总种子插入时 trg_summary_ai_origin
    # 的 INSERT OR IGNORE 会跳过同一主键，保留基准登记时间。
    fx['baseline']['origin_bindings'].each do |b|
      db[:summary_origin_binding].insert(
        summary_no: b['summary_no'], origin_shelf_code: b['origin_shelf_code'],
        created_at: b['created_at']
      )
    end

    fx['baseline']['stock_summary'].each do |s|
      db[:stock_summary].insert(
        summary_no: s['summary_no'], shelf_code: s['shelf_code'],
        total_qty: s['total_qty'], movement_count: s['movement_count'],
        last_doc_no: s['last_doc_no'], updated_at: s['updated_at']
      )
    end

    fx['baseline']['baseline_ledger'].each do |l|
      db[:baseline_ledger].insert(
        entry_id: l['entry_id'], summary_no: l['summary_no'],
        shelf_code: l['shelf_code'], sku: l['sku'],
        opening_qty: l['opening_qty'], booked_at: l['booked_at']
      )
    end
  end

  def self.copy_sample(seed_path, dest_path)
    FileUtils.rm_f(dest_path)
    FileUtils.mkdir_p(File.dirname(dest_path))
    FileUtils.cp(seed_path, dest_path)
    dest_path
  end

  # 逻辑账面校验和（与文件字节无关，专门用于证明原对账库账面未被破坏）。
  def self.logical_checksum(db)
    parts = BUSINESS_TABLES.map do |table|
      rows = db[table.to_sym].all.map { |row| row.sort_by { |k, _v| k.to_s }.inspect }
      "#{table}=#{rows.size}:#{Digest::SHA256.hexdigest(rows.join('|'))}"
    end
    Digest::SHA256.hexdigest(parts.join("\n"))
  end

  def self.table_rows(db, table)
    db[table.to_sym].all.map { |row| row.to_h.transform_keys(&:to_s) }
  end

  # 批末边界探针：PRAGMA foreign_key_check 给出全部延迟外键违例，
  # 再用 foreign_key_list 与约束注册表映射到逻辑约束名和仓行坐标。
  def self.boundary_findings(db)
    checks = db.fetch('PRAGMA foreign_key_check').all
    checks.map do |check|
      child_table = check[:table]
      rowid = check[:rowid]
      parent_table = check[:parent]
      fkid = check[:fkid]

      fk_rows = db.fetch("PRAGMA foreign_key_list(#{child_table})").all
      grouped = fk_rows.group_by { |r| r[:id] }
      cols = (grouped[fkid] || grouped.values.first || []).sort_by { |r| r[:seq] }
      child_cols = cols.map { |r| r[:from] }.compact
      parent_cols = cols.map { |r| r[:to] }.compact

      registry_key = CONSTRAINT_REGISTRY.find do |_name, spec|
        spec[:child_table] == child_table &&
          spec[:parent_table] == parent_table &&
          spec[:child_columns] == child_cols
      end
      constraint = registry_key&.first || "fk_#{child_table}_#{child_cols.join('_')}"

      row = begin
        db.fetch("SELECT * FROM #{child_table} WHERE rowid = ?", rowid).first
      rescue StandardError
        nil
      end
      row_hash = row ? row.to_h.transform_keys(&:to_s) : {}

      coordinates = child_cols.map { |c| "#{child_table}.#{c}=#{row_hash[c.to_s].inspect}" }
      shelf_code = row_hash['shelf_code'] || row_hash['from_shelf_code'] ||
                   (child_cols.include?('shelf_code') ? row_hash['shelf_code'] : nil)

      Finding.new(
        rule_code: nil, severity: 'block', table: child_table,
        column: child_cols.join(','),
        coordinate: coordinates.join('; '),
        shelf_code: shelf_code,
        constraint: constraint,
        detail: "父表 #{parent_table}(#{parent_cols.join(',')}); rowid=#{rowid}; " \
                "#{CONSTRAINT_REGISTRY[constraint]&.dig(:story) || '外键约束'}; 违例行=#{row_hash.inspect}"
      )
    end
  end

  # 单行/单源单的静态缓存规则预检：只读缓存规则与行内字段，不发任何写 SQL。
  class Prechecker
    def initialize(db)
      @db = db
    end

    def cached_rules
      @cached_rules ||= @db[:cached_import_rules].all.each_with_object({}) do |r, h|
        h[r[:rule_code]] = r
      end
    end

    # 返回 block 级发现数组；为空表示逐行预检通过。
    def static_check(doc)
      findings = []
      rules = cached_rules

      if rules.key?('RULE-QTY-POSITIVE')
        doc['lines'].each do |line|
          next if line['qty'].is_a?(Integer) && line['qty'].positive?

          findings << Finding.new(
            rule_code: 'RULE-QTY-POSITIVE', severity: 'block',
            table: 'inventory_movement', column: 'qty',
            coordinate: "doc_no=#{doc['doc_no']} line_no=#{line['line_no']} " \
                        "shelf_code=#{line['shelf_code']} qty=#{line['qty'].inspect}",
            shelf_code: line['shelf_code'],
            detail: '缓存规则要求补货数量为正整数；该写操作在发 SQL 前被拦截'
          )
        end
      end

      if rules.key?('RULE-SHELF-COORD')
        doc['lines'].each do |line|
          code = line['shelf_code'].to_s
          unless code =~ /\A[A-Za-z0-9][A-Za-z0-9-]{1,39}\z/
            findings << Finding.new(
              rule_code: 'RULE-SHELF-COORD', severity: 'block',
              table: 'inventory_movement', column: 'shelf_code',
              coordinate: "doc_no=#{doc['doc_no']} line_no=#{line['line_no']} " \
                          "shelf_code=#{code.inspect}",
              shelf_code: code,
              detail: '仓行坐标格式不符合缓存规则 RULE-SHELF-COORD'
            )
          end
        end
      end

      findings
    end

    # 保存点内的仓行坐标解析：在候选写入之后、保存点回滚之前，
    # 用当前事务视图核对每个仓行是否真实存在，返回缺失仓行坐标。
    def missing_shelf_coordinates(doc)
      existing = @db[:shelf].select(:shelf_code).map { |r| r[:shelf_code] }
      doc['lines'].map { |l| l['shelf_code'] }.uniq.reject { |code| existing.include?(code) }
    end
  end

  # 导入管线：与真实导入一致的写入顺序（源单登记 -> 仓行授予 -> 库存行），
  # 触发器在库内完成汇总归并与候选事件记录。
  class Pipeline
    def initialize(db)
      @db = db
      @prechecker = Prechecker.new(db)
    end

    attr_reader :db, :prechecker

    def static_precheck(doc)
      @prechecker.static_check(doc)
    end

    # 只发写入 SQL，不开事务（由调用方决定外层事务/保存点边界）。
    def write_doc!(doc)
      now = Time.now.utc.iso8601
      @db[:source_doc].insert(
        doc_no: doc['doc_no'], group_label: doc['label'],
        sequence: doc['sequence'], title: doc['title'],
        status: 'APPLIED', applied_at: now
      )

      doc['shelf_grants'].each do |g|
        @db[:shelf].insert(
          shelf_code: g['shelf_code'], warehouse_code: g['warehouse_code'],
          zone: g['zone'], status: g['status'],
          provided_by_doc: doc['doc_no'], created_at: g['created_at']
        )
      end

      doc['lines'].each do |line|
        @db[:inventory_movement].insert(
          doc_no: doc['doc_no'], line_no: line['line_no'], sku: line['sku'],
          qty: line['qty'], shelf_code: line['shelf_code'],
          summary_no: line['summary_no'], posted_at: line['posted_at']
        )
      end
      true
    end

    # 正常的保存点内预检用例：
    #   开 SAVEPOINT -> 试写源单（触发器产生候选）-> 解析仓行坐标 ->
    #   发现缺失仓行则 Sequel::Rollback 回滚到保存点。
    # 返回 SavepointPrecheckReport，发现项始终带 shelf_code 坐标。
    def shelf_precheck_in_savepoint(doc)
      report = SavepointPrecheckReport.new(doc)
      @db.transaction(savepoint: true) do
        write_doc!(doc)
        report.candidate_movements = GsbBatchDiagnostic.table_rows(
          @db, 'inventory_movement'
        ).select { |r| r['doc_no'] == doc['doc_no'] }
        report.candidate_events = GsbBatchDiagnostic.table_rows(
          @db, 'trigger_candidate_event'
        ).select { |r| r['doc_no'] == doc['doc_no'] }

        missing = @prechecker.missing_shelf_coordinates(doc)
        if missing.any?
          report.findings = missing.map do |code|
            Finding.new(
              rule_code: 'RULE-SHELF-COORD', severity: 'block',
              table: 'shelf', column: 'shelf_code',
              coordinate: "shelf.shelf_code=#{code.inspect}（被 " \
                          "inventory_movement.shelf_code 引用，doc_no=#{doc['doc_no']}）",
              shelf_code: code,
              detail: '保存点内预检：候选库存行已由触发器产生汇总候选值，' \
                      '但对应仓行在当前事务视图中不存在；回滚到保存点，外层批次不受影响'
            )
          end
          raise Sequel::Rollback
        end
        report.released = true
      end
      report.rolled_back = report.findings.any?
      report
    end
  end

  class SavepointPrecheckReport
    attr_reader :doc
    attr_accessor :findings, :candidate_movements, :candidate_events, :released, :rolled_back

    def initialize(doc)
      @doc = doc
      @findings = []
      @candidate_movements = []
      @candidate_events = []
      @released = false
      @rolled_back = false
    end

    def ok?
      findings.empty?
    end
  end

  class PrecheckAbort < StandardError
    attr_reader :findings

    def initialize(findings)
      @findings = findings
      super("静态预检拦截 #{findings.size} 条")
    end
  end

  # 一次批次重放的完整结果（含三态证据）。
  class BatchResult
    attr_accessor :subset, :docs, :committed, :phase, :error_class,
                  :error_message, :wrapped_class, :trace_messages, :runner_trace,
                  :candidate_snapshot, :boundary_findings, :reader_snapshot,
                  :after_snapshot, :precheck_findings, :applied_doc_nos, :path,
                  :inside_tx_watcher

    def initialize(subset, docs)
      @subset = subset
      @docs = docs
      @committed = false
      @phase = nil
      @trace_messages = []
      @candidate_snapshot = {}
      @boundary_findings = []
      @reader_snapshot = {}
      @after_snapshot = {}
      @precheck_findings = []
      @applied_doc_nos = []
    end

    def boundary_constraints
      boundary_findings.map(&:constraint)
    end

    def target_hit?
      boundary_constraints.include?(TARGET_CONSTRAINT)
    end

    def fk_failure?
      error_class == 'Sequel::ForeignKeyConstraintViolation' ||
        boundary_findings.any? { |f| f.constraint.to_s.include?('fk_') }
    end

    def summary
      {
        'subset' => subset,
        'doc_nos' => docs.map { |d| d['doc_no'] },
        'committed' => committed,
        'phase' => phase.to_s,
        'error_class' => error_class,
        'error_message' => error_message,
        'wrapped_class' => wrapped_class,
        'boundary_constraints' => boundary_constraints,
        'boundary_coordinates' => boundary_findings.map(&:coordinate),
        'applied_doc_nos' => applied_doc_nos,
        'precheck_findings' => precheck_findings.map(&:message)
      }
    end
  end

  # 批次执行器：严格复刻真实导入的外层提交规则——
  # 单个外层 Sequel 事务；事务内 PRAGMA defer_foreign_keys=ON，
  # 所有外键延迟到 COMMIT 边界校验；每个源单在自己的保存点内写入，
  # 保存点成功即 RELEASE，失败回滚到保存点。
  class BatchRunner
    attr_reader :path, :trace, :db

    def initialize(path)
      GsbBatchDiagnostic.boot!
      @path = path
      @trace = SqlTrace.new
      @db = GsbBatchDiagnostic.connect(path, tracer: @trace)
    end

    def close
      @db.disconnect rescue nil
    end

    # inside_tx 回调在所有源单写完、候选快照与边界探针完成后、
    # 外层 COMMIT 之前调用，用于挂“相关读者”连接观察未提交候选不可见。
    def run(docs, inside_tx: nil)
      result = BatchResult.new(docs.map { |d| d['doc_no'] }, docs)
      result.path = @path
      result.runner_trace = @trace
      pipeline = Pipeline.new(@db)

      begin
        @db.transaction do
          @db.run('PRAGMA defer_foreign_keys = ON')

          docs.each do |doc|
            findings = pipeline.static_precheck(doc)
            block_findings = findings.select { |f| f.severity == 'block' }
            if block_findings.any?
              result.precheck_findings = block_findings
              raise PrecheckAbort.new(block_findings)
            end

            @db.transaction(savepoint: true) do
              pipeline.write_doc!(doc)
            end
            result.applied_doc_nos << doc['doc_no']
          end

          result.candidate_snapshot = snapshot(@db)
          result.boundary_findings = GsbBatchDiagnostic.boundary_findings(@db)
          inside_tx&.call(@db, result)
        end
        result.committed = true
        result.phase = :committed
      rescue PrecheckAbort => e
        result.committed = false
        result.phase = :precheck_rejected
        result.precheck_findings = e.findings
      rescue Sequel::ForeignKeyConstraintViolation => e
        result.committed = false
        result.phase = :commit_boundary
        result.error_class = e.class.name
        result.error_message = e.message
        result.wrapped_class = e.cause&.class&.name
      rescue Sequel::ConstraintViolation => e
        result.committed = false
        result.phase = :commit_boundary_constraint
        result.error_class = e.class.name
        result.error_message = e.message
        result.wrapped_class = e.cause&.class&.name
      rescue => e
        result.committed = false
        result.phase = :error
        result.error_class = e.class.name
        result.error_message = "#{e.message}\n#{e.backtrace.first(5).join("\n")}"
      ensure
        result.trace_messages = @trace.messages.dup
        if @db && !@db.in_transaction?
          result.after_snapshot = snapshot(@db)
        end
        result.reader_snapshot = read_via_fresh_connection
      end
      result
    end

    def snapshot(db)
      GsbBatchDiagnostic::BUSINESS_TABLES.each_with_object({}) do |table, hash|
        hash[table] = GsbBatchDiagnostic.table_rows(db, table)
      end
    end

    def read_via_fresh_connection
      reader = GsbBatchDiagnostic.connect(@path)
      begin
        snapshot(reader)
      ensure
        reader.disconnect
      end
    end
  end

  ReferenceResult = Struct.new(:path, :committed, :error, :snapshot, :trace, keyword_init: true)

  # 诊断会话：维护原始对账样本库，所有重放都在副本上进行，
  # 从而保证原对账库与相关读者账面不被失败批次污染。
  class DiagnosisSession
    attr_reader :work_dir, :seed_path, :seed_checksum

    def initialize(work_dir: DEFAULT_TMP_DIR)
      @work_dir = work_dir
      FileUtils.rm_rf(@work_dir)
      FileUtils.mkdir_p(File.join(@work_dir, 'replays'))
      @seed_path = File.join(@work_dir, 'reconcile_ledger.sqlite3')
      GsbBatchDiagnostic.create_sample_db(@seed_path)
      seed_db = GsbBatchDiagnostic.connect(@seed_path)
      @seed_checksum = GsbBatchDiagnostic.logical_checksum(seed_db)
      @seed_sqlite_version = GsbBatchDiagnostic.sqlite_version(seed_db)
      seed_db.disconnect
      @replay_count = 0
    end

    attr_reader :seed_sqlite_version

    def seed_checksum_now
      db = GsbBatchDiagnostic.connect(@seed_path)
      begin
        GsbBatchDiagnostic.logical_checksum(db)
      ensure
        db.disconnect
      end
    end

    # 在种子副本上重放指定源单子集（顺序按 canonical_order 过滤）。
    def replay(doc_nos, name: nil, inside_tx: nil)
      name ||= "replay_#{@replay_count += 1}"
      path = File.join(@work_dir, 'replays', "#{name}.db")
      GsbBatchDiagnostic.copy_sample(@seed_path, path)
      docs = GsbBatchDiagnostic.canonical_docs(doc_nos)
      runner = BatchRunner.new(path)
      begin
        result = runner.run(docs, inside_tx: inside_tx)
        result.runner_trace = runner.trace
        result
      ensure
        runner.close
      end
    end

    # 全子集扫描：16 个非空/含空集合都按同一外层规则重放。
    def sweep
      subsets = (0..CANONICAL_ORDER.size).flat_map do |size|
        CANONICAL_ORDER.combination(size).to_a
      end
      subsets.each_with_object({}) do |subset, map|
        key = subset.join('+') || '(empty)'
        map[key] = replay(subset, name: "sweep_#{key.gsub('+', '_').gsub('(', '').gsub(')', 'empty')}")
      end
    end

    def canonical_result
      @canonical_result ||= replay(CANONICAL_ORDER, name: 'canonical_full')
    end

    # 反查最小冲突源单：
    # 以整批首个（也是唯一）批末拒绝约束为指纹，找包含该指纹的最小子集。
    def minimal_conflict_analysis(sweep_results = nil)
      sweep_results ||= sweep
      canonical = canonical_result
      target = canonical.boundary_constraints.first || TARGET_CONSTRAINT

      hits = sweep_results.values.select do |r|
        !r.committed && r.boundary_constraints.include?(target)
      end
      min_size = hits.map { |r| r.subset.size }.min
      minimal = hits.select { |r| r.subset.size == min_size }
                    .map { |r| r.subset.dup }
                    .sort_by { |s| [CANONICAL_ORDER.index(s.first), s.size] }

      exact_fingerprint = sweep_results.values.select do |r|
        !r.committed && r.boundary_constraints == canonical.boundary_constraints
      end.map { |r| r.subset.dup }
        .min_by { |s| [s.size, CANONICAL_ORDER.map { |n| s.include?(n) ? 0 : 1 }.sum] }

      {
        target_constraint: target,
        canonical_constraints: canonical.boundary_constraints,
        minimal_sets: minimal,
        exact_fingerprint_sets: exact_fingerprint ? [exact_fingerprint] : [],
        sweep: sweep_results
      }
    end

    # 甲乙联合受理计划：把互相提供货架的甲、乙作为一个联合受理单元，
    # 单元内仍是同一外层提交 + 逐单保存点规则。
    def run_joint_jiayi_plan
      replay(JOINT_ACCEPT_PAIR, name: 'plan_joint_jiayi')
    end

    # 独立的“真正交库”参考实现：不经预检/保存点/诊断探针，
    # 直接按相同顺序写入（触发器与延迟外键仍在库内生效），单外层事务提交。
    def run_warehouse_reference_jiayi
      path = File.join(@work_dir, 'replays', 'reference_jiayi.db')
      GsbBatchDiagnostic.copy_sample(@seed_path, path)
      GsbBatchDiagnostic.boot!
      db = GsbBatchDiagnostic.connect(path)
      trace = SqlTrace.new
      db.loggers << trace
      docs = JOINT_ACCEPT_PAIR.map { |no| GsbBatchDiagnostic.doc(no) }
      error = nil
      begin
        db.transaction do
          db.run('PRAGMA defer_foreign_keys = ON')
          pipeline = Pipeline.new(db)
          docs.each { |doc| pipeline.write_doc!(doc) }
        end
        committed = true
      rescue => e
        committed = false
        error = e
      ensure
        reader = GsbBatchDiagnostic.connect(path)
        snapshot = BUSINESS_TABLES.each_with_object({}) do |t, h|
          h[t] = GsbBatchDiagnostic.table_rows(reader, t)
        end
        reader.disconnect
        db.disconnect
      end
      ReferenceResult.new(path: path, committed: committed, error: error,
                          snapshot: snapshot, trace: trace)
    end

    def close
      # 保留 tmp 证据文件供同事/评审查看；连接由各 runner 自行关闭。
    end
  end

  # 甲乙联合受理后，汇总与库存行的手工黄金账（由源单+触发器归并语义推导）。
  module GoldenExpectations
    module_function

    def inventory_movement
      [
        { 'movement_id' => 1, 'doc_no' => 'SRC-JIA', 'line_no' => 1, 'sku' => 'SKU-J1',
          'qty' => 30, 'shelf_code' => 'SH-JIA', 'summary_no' => 'SUM-JIA',
          'posted_at' => '2026-12-03T08:01:00Z' },
        { 'movement_id' => 2, 'doc_no' => 'SRC-JIA', 'line_no' => 2, 'sku' => 'SKU-J2',
          'qty' => 12, 'shelf_code' => 'SH-YI', 'summary_no' => 'SUM-JIA',
          'posted_at' => '2026-12-03T08:02:00Z' },
        { 'movement_id' => 3, 'doc_no' => 'SRC-JIA', 'line_no' => 3, 'sku' => 'SKU-X1',
          'qty' => 8, 'shelf_code' => 'SH-JIA', 'summary_no' => 'SUM-X',
          'posted_at' => '2026-12-03T08:03:00Z' },
        { 'movement_id' => 4, 'doc_no' => 'SRC-YI', 'line_no' => 1, 'sku' => 'SKU-Y1',
          'qty' => 20, 'shelf_code' => 'SH-YI', 'summary_no' => 'SUM-YI',
          'posted_at' => '2026-12-03T08:11:00Z' },
        { 'movement_id' => 5, 'doc_no' => 'SRC-YI', 'line_no' => 2, 'sku' => 'SKU-Y2',
          'qty' => 15, 'shelf_code' => 'SH-JIA', 'summary_no' => 'SUM-YI',
          'posted_at' => '2026-12-03T08:12:00Z' }
      ]
    end

    def stock_summary
      [
        { 'summary_no' => 'SUM-JIA', 'shelf_code' => 'SH-YI', 'total_qty' => 42,
          'movement_count' => 2, 'last_doc_no' => 'SRC-JIA',
          'updated_at' => '2026-12-03T08:02:00Z' },
        { 'summary_no' => 'SUM-X', 'shelf_code' => 'SH-JIA', 'total_qty' => 148,
          'movement_count' => 1, 'last_doc_no' => 'SRC-JIA',
          'updated_at' => '2026-12-03T08:03:00Z' },
        { 'summary_no' => 'SUM-YI', 'shelf_code' => 'SH-JIA', 'total_qty' => 35,
          'movement_count' => 2, 'last_doc_no' => 'SRC-YI',
          'updated_at' => '2026-12-03T08:12:00Z' }
      ]
    end

    def summary_rewrite
      [
        { 'rewrite_id' => 1, 'summary_no' => 'SUM-JIA', 'from_shelf_code' => 'SH-JIA',
          'to_shelf_code' => 'SH-YI', 'doc_no' => 'SRC-JIA', 'line_no' => 2,
          'rewritten_at' => '2026-12-03T08:02:00Z' },
        { 'rewrite_id' => 2, 'summary_no' => 'SUM-X', 'from_shelf_code' => 'SH-ORIG',
          'to_shelf_code' => 'SH-JIA', 'doc_no' => 'SRC-JIA', 'line_no' => 3,
          'rewritten_at' => '2026-12-03T08:03:00Z' },
        { 'rewrite_id' => 3, 'summary_no' => 'SUM-YI', 'from_shelf_code' => 'SH-YI',
          'to_shelf_code' => 'SH-JIA', 'doc_no' => 'SRC-YI', 'line_no' => 2,
          'rewritten_at' => '2026-12-03T08:12:00Z' }
      ]
    end

    def origin_bindings_after_jia_yi
      [
        { 'summary_no' => 'SUM-JIA', 'origin_shelf_code' => 'SH-JIA',
          'created_at' => '2026-12-03T08:01:00Z' },
        { 'summary_no' => 'SUM-X', 'origin_shelf_code' => 'SH-ORIG',
          'created_at' => '2026-11-20T08:05:00Z' },
        { 'summary_no' => 'SUM-YI', 'origin_shelf_code' => 'SH-YI',
          'created_at' => '2026-12-03T08:11:00Z' }
      ]
    end
  end

  # 行级归一化比较（忽略 autoincrement 之外无意义的顺序差异）。
  def self.normalize_rows(rows, key = nil)
    rows.map { |r| r.transform_keys(&:to_s) }
        .sort_by { |r| key ? Array(key).map { |k| r[k.to_s].to_s }.join('|') : r.values.inspect }
  end

  def self.rows_equal?(actual, expected, key)
    normalize_rows(actual, key) == normalize_rows(expected, key)
  end
end
