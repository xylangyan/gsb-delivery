#!/usr/bin/env ruby
# frozen_string_literal: true

# GSB1109-PERSONAL-60121 — 收件流水 / Ruby Rollup 档号维度版本化归类与发布更正
#
# 本脚本是题面场景的可逐步重放验收：
#   1. 用支持 JSON 维度的本地适配器（SQLite + JSON1）建立真实 rollups 仓；
#   2. 核两个已签原读口：精准维度组查找 与 Rollup.where_dimensions 的文字/IS NULL 分组；
#   3. 按时间线发布 v1..v4：初始归类（待核=12、1档=5）→ 撤回字符串 "1"
#      （1档=2，新版精准查找不见该桶）→ 整数 1 的值更正为 nil 且桶保留
#      （1档列为 nil）→ 再撤整数 1（1档整体消失）；
#   4. 同一份受理清单重复提交只算一次；
#   5. 旧报表两个入口与 v1 快照始终重读原始两组（5/7 与 2/3）；
#   6. 清空派生投影后按台账逐步重放/恢复，结果与逐步发布完全一致；
#   7. 无关小时的签收桶全程原样保留，原始 rollups 表不被更正改写。
#
# 运行（使用任务预置 gem 路径）：
#   GEM_HOME="$PWD/.gems/ruby/4.0.0" GEM_PATH="$PWD/.gems/ruby/4.0.0" \
#     ADAPTER=sqlite TZ=UTC ruby scripts/acceptance_archive_versions.rb
# 也可直接 ruby scripts/acceptance_archive_versions.rb（脚本会尝试挂载预置 gem home）。

ROOT = File.expand_path("..", __dir__)

def bootstrap_gem_home!
  gem_home = File.join(ROOT, ".gems", "ruby", "4.0.0")
  return unless File.directory?(gem_home) && !defined?(ActiveRecord)

  ENV["GEM_HOME"] ||= gem_home
  existing_path = ENV["GEM_PATH"].to_s
  ENV["GEM_PATH"] = [gem_home, existing_path].reject(&:empty?).uniq.join(File::PATH_SEPARATOR)
  Gem.clear_paths if defined?(Gem)
end

bootstrap_gem_home!
$LOAD_PATH.unshift(File.join(ROOT, "lib"))

# 注意顺序：先加载 Rollup 入口（注册 ActiveRecord 加载钩子），再加载 ActiveRecord，
# 与 test/test_helper.rb 的引导方式一致。
require "rollups"
require "active_record"
require "sqlite3"
require "fileutils"
require "json"

class AcceptanceFailure < StandardError; end

@checks = 0
@step = 0

def step(title)
  @step += 1
  puts "\n[步骤 #{@step}] #{title}"
  puts "-" * 72
end

def short_inspect(value, limit = 240)
  text = value.inspect
  text.length > limit ? "#{text[0, limit]}...[#{text.length} chars]" : text
end

def check(description, actual, expected)
  @checks += 1
  if actual == expected
    puts "  ✓ #{description} => #{short_inspect(actual)}"
  else
    puts "  ✗ #{description}"
    puts "      expected: #{short_inspect(expected)} (#{expected.class})"
    puts "      actual:   #{short_inspect(actual)} (#{actual.class})"
    raise AcceptanceFailure, "断言失败: #{description}"
  end
end

def check_truthy(description, actual)
  @checks += 1
  if actual
    puts "  ✓ #{description} => #{short_inspect(actual)}"
  else
    puts "  ✗ #{description}: 期望真值，得到 #{actual.inspect}"
    raise AcceptanceFailure, "断言失败: #{description}"
  end
end

def check_falsy(description, actual)
  @checks += 1
  if !actual
    puts "  ✓ #{description} => #{short_inspect(actual)}"
  else
    puts "  ✗ #{description}: 期望假值/nil，得到 #{short_inspect(actual)}"
    raise AcceptanceFailure, "断言失败: #{description}"
  end
end

def values(rows)
  rows.map { |row| row.value.to_i }.sort
end

def fingerprint_of(dimensions)
  Rollup::Report::Canonical.fingerprint(dimensions)
end

def same_hour?(record_or_time, hour)
  time = record_or_time.is_a?(ActiveRecord::Base) ? record_or_time.time : record_or_time
  Rollup::Report.same_time?(time, hour)
end

# ---------------------------------------------------------------------------
# 建仓：SQLite 本地 JSON 维度适配器
# ---------------------------------------------------------------------------
db_path = ENV["ACCEPTANCE_DB"] || ":memory:"
if db_path != ":memory:"
  FileUtils.mkdir_p(File.dirname(File.expand_path(db_path)))
  File.delete(db_path) if File.file?(db_path)
  ["-wal", "-shm"].each { |suffix| File.delete(db_path + suffix) if File.file?(db_path + suffix) }
end

ActiveRecord::Base.establish_connection(adapter: "sqlite3", database: db_path)
ActiveRecord.default_timezone = :utc
Time.zone = "UTC"
ActiveRecord::Base.logger = Logger.new(nil)
ActiveRecord::Migration.verbose = false

ActiveRecord::Schema.define do
  create_table :rollups, force: true do |table|
    table.string :name, null: false
    table.string :interval, null: false
    table.datetime :time, null: false
    table.json :dimensions, null: false, default: "{}"
    table.float :value
  end
  add_index :rollups, [:name, :interval, :time, :dimensions], unique: true,
            name: "index_rollups_on_name_interval_time_dimensions"
end

Rollup::Report.install!

FLOW = "收件流水"
INTERVAL = "hour"
HOUR = Time.utc(2026, 12, 6, 10, 0, 0)
OTHER_HOUR = HOUR - 2 * 3600 # 无关小时：实际签收，无需重交

puts "GSB1109-PERSONAL-60121 验收重放"
puts "Ruby #{RUBY_VERSION} | ActiveRecord #{ActiveRecord::VERSION::STRING} | SQLite #{Rollup.connection.select_value('select sqlite_version()')}"
puts "数据库: #{db_path}"
puts "维度适配器: Utils.dimensions_supported?=#{Rollup::Utils.dimensions_supported?} " \
     "(sqlite_json?=#{Rollup::Utils.sqlite_json?})"

# ---------------------------------------------------------------------------
# 初始仓内真实桶：四个旧形状 + 一个无关小时
# ---------------------------------------------------------------------------
step("写入某小时四个旧桶与无关小时签收（Ruby Rollup 真实行）")

seed = [
  { dimensions: {},                                  value: 5, note: "档号缺失（未提交维度）" },
  { dimensions: { "档号" => nil },                   value: 7, note: "档号为 JSON null（明确留空）" },
  { dimensions: { "档号" => 1 },                    value: 2, note: "档号为整数 1" },
  { dimensions: { "档号" => "1" },                  value: 3, note: "档号为字符串 \"1\"" },
  { dimensions: { "档号" => "9" },                  value: 41, note: "无关小时的实际签收" },
]

seed.first(4).each do |bucket|
  Rollup.create!(
    name: FLOW, interval: INTERVAL, time: HOUR,
    dimensions: bucket[:dimensions], value: bucket[:value]
  )
  puts "  入库 #{bucket[:note]}: dimensions=#{bucket[:dimensions].inspect} value=#{bucket[:value]}"
end
Rollup.create!(
  name: FLOW, interval: INTERVAL, time: OTHER_HOUR,
  dimensions: seed.last[:dimensions], value: seed.last[:value]
)
puts "  入库 无关小时签收: time=#{OTHER_HOUR.utc.iso8601} dimensions=#{seed.last[:dimensions].inspect} value=41"

check("仓内 rollups 行数", Rollup.where(name: FLOW, interval: INTERVAL).count, 5)

# ---------------------------------------------------------------------------
# 入口一（已签）：精准取某组维度 —— 形状必须各自可辨
# ---------------------------------------------------------------------------
step("原读口一：Rollup 精准维度组查找（where(dimensions: 精确文档)）")

precise = lambda do |dimensions, time: HOUR|
  Rollup.where(name: FLOW, interval: INTERVAL, time: time)
       .where(dimensions: dimensions)
       .first
end

missing_bucket = precise.call({})
null_bucket    = precise.call({ "档号" => nil })
integer_bucket = precise.call({ "档号" => 1 })
string_bucket  = precise.call({ "档号" => "1" })

check("精准-档号缺失桶 dimensions", missing_bucket.dimensions, {})
check("精准-档号缺失桶报数", missing_bucket.value, 5)
check("精准-JSON null 桶 dimensions", null_bucket.dimensions, { "档号" => nil })
check("精准-JSON null 桶报数", null_bucket.value, 7)
check("精准-整数1桶 dimensions", integer_bucket.dimensions, { "档号" => 1 })
check("精准-整数1桶报数", integer_bucket.value, 2)
check("精准-字符串1桶 dimensions", string_bucket.dimensions, { "档号" => "1" })
check("精准-字符串1桶报数", string_bucket.value, 3)
check("四种形状是四条不同仓行", [missing_bucket.id, null_bucket.id, integer_bucket.id, string_bucket.id].uniq.size, 4)

# ---------------------------------------------------------------------------
# 入口二（已签）：where_dimensions 文字比较 + IS NULL 分组
# ---------------------------------------------------------------------------
step("原读口二：Rollup.where_dimensions（->> 文字比较 / IS NULL 分组）")

sql_log = []
subscription = ActiveSupport::Notifications.subscribe("sql.active_record") do |*args|
  sql_log << args.last[:sql]
end

nil_relation = Rollup.where_dimensions(档号: nil).where(name: FLOW, interval: INTERVAL, time: HOUR)
nil_rows = nil_relation.order(:id).to_a
eq_relation = Rollup.where_dimensions(档号: 1).where(name: FLOW, interval: INTERVAL, time: HOUR)
eq_rows = eq_relation.order(:id).to_a

ActiveSupport::Notifications.unsubscribe(subscription)

puts "  SQL(档号: nil) = #{nil_relation.to_sql}"
puts "  SQL(档号: 1)   = #{eq_relation.to_sql}"
check_truthy("sqlite 文字比较使用 CAST(... ->> ? AS TEXT) 归一",
             eq_relation.to_sql.include?("CAST(dimensions ->>"))
check_truthy("IS NULL 分组谓词存在", nil_relation.to_sql.match?(/IS NULL/))

check("where_dimensions(档号: nil) 展开条数（缺失+JSON null）", nil_rows.size, 2)
check("where_dimensions(档号: nil) 报数集合", values(nil_rows), [5, 7])
nil_fingerprints = nil_rows.map { |row| fingerprint_of(row.dimensions) }.sort
check("where_dimensions(档号: nil) 命中两种空值旧键",
      nil_fingerprints, [fingerprint_of({ "档号" => nil }), fingerprint_of({})].sort)

check("where_dimensions(档号: 1) 展开条数（整数1+字符串1）", eq_rows.size, 2)
check("where_dimensions(档号: 1) 报数集合", values(eq_rows), [2, 3])
shape_values = eq_rows.map { |row| row.dimensions["档号"] }
check_truthy("where_dimensions(档号: 1) 同时含整数 1", shape_values.include?(1))
check_truthy("where_dimensions(档号: 1) 同时含字符串 \"1\"", shape_values.include?("1"))
check("where_dimensions(档号: 1) 合计", eq_rows.sum(&:value).to_i, 5)
check("where_dimensions(档号: nil) 合计", nil_rows.sum(&:value).to_i, 12)

# ---------------------------------------------------------------------------
# 批准的新归类（版本化）：待核 = 两种空值合读；1档 = 两种同形档号合读
# ---------------------------------------------------------------------------
step("批准新归类并发布 v1：待核=12、1档=5")

classification = Rollup::Report::Classification.define do
  category "pending_verify", label: "待核", rule: :nullish, dimension: "档号"
  category "archive_1", label: "1档", rule: :text_eq, dimension: "档号", value: "1"
end

publisher = Rollup::Report::Publisher.new(
  name: FLOW, interval: INTERVAL, classification: classification
)

INITIAL_LIST = "LIST-20261206-000-INITIAL-CLASSIFICATION"
v1_result = publisher.accept_manifest!(
  INITIAL_LIST,
  title: "初始批准归类：档号空值两形态合为待核；数字/字符串1合为1档",
  operations: []
)
v1 = v1_result.version

check("v1 版本号", v1.version_number, 1)
check("v1 待核小计（5+7）", v1.category_value("待核"), 12)
check("v1 1档小计（2+3）", v1.category_value("1档"), 5)
check("v1 投影桶总数（含无关小时）", v1.buckets.count, 5)
check("v1 本小时精确-缺失=5", v1.precise_bucket(time: HOUR, dimensions: {}).value, 5)
check("v1 本小时精确-null=7", v1.precise_bucket(time: HOUR, dimensions: { "档号" => nil }).value, 7)
check("v1 本小时精确-整数1=2", v1.precise_bucket(time: HOUR, dimensions: { "档号" => 1 }).value, 2)
check("v1 本小时精确-字符串1=3", v1.precise_bucket(time: HOUR, dimensions: { "档号" => "1" }).value, 3)

# ---------------------------------------------------------------------------
# C2：撤回字符串 "1" 桶
# ---------------------------------------------------------------------------
step("受理更正 C2：撤回字符串 \"1\" 的那条（值 3）")

WITHDRAW_STRING_LIST = "LIST-20261206-001-WITHDRAW-STRING-ONE"
withdraw_string_op = {
  op: "withdraw_bucket",
  time: HOUR,
  dimensions: { "档号" => "1" },
  note: "小站旧录字符串 \"1\" 的一条撤回"
}

c2_result = publisher.accept_manifest!(
  WITHDRAW_STRING_LIST,
  title: "撤回字符串档号1桶",
  operations: [withdraw_string_op]
)
v2 = c2_result.version
c2_change = c2_result.changes.first

check("v2 版本号", v2.version_number, 2)
check("C2 恰好改动一个已发布桶", c2_result.changes.size, 1)
check("C2 改动桶指纹（字符串1）", c2_change[:fingerprint], fingerprint_of({ "档号" => "1" }))
check("C2 改动前值", c2_change[:before][:value], 3)
check("C2 改动后状态", c2_change[:after][:state], "withdrawn")
check("v2 1档小计（仅剩整数1=2）", v2.category_value("1档"), 2)
check("v2 待核小计不受影响", v2.category_value("待核"), 12)
check_falsy("新版精确查找看不见字符串桶", v2.precise_bucket(time: HOUR, dimensions: { "档号" => "1" }))
check("v2 新版精确查找整数桶仍为 2",
      v2.precise_bucket(time: HOUR, dimensions: { "档号" => 1 }).value, 2)
string_tombstone = v2.buckets.find do |bucket|
  bucket.fingerprint == fingerprint_of({ "档号" => "1" }) && same_hour?(bucket, HOUR)
end
check("字符串旧键在 v2 仍以撤回墓碑保留（值3可审计）",
      [string_tombstone&.state, string_tombstone&.value], ["withdrawn", 3.0])

step("同一受理清单重复提交：新版只算一次（幂等）")
duplicate = publisher.accept_manifest!(WITHDRAW_STRING_LIST, operations: [withdraw_string_op])
check("重复受理标记为未再次应用", duplicate.applied?, false)
check("重复受理返回同一 v2", duplicate.version.version_number, 2)
check("受理台账清单数（初始 + C2）", publisher.manifest_count, 2)
check("版本数仍为 2", Rollup::Report::Version.where(name: FLOW, interval: INTERVAL).count, 2)
check("重复受理后 v2 1档仍为 2", publisher.version(2).category_value("1档"), 2)

# ---------------------------------------------------------------------------
# C3：更正只能把整数 1 的值写成 nil，桶保留
# ---------------------------------------------------------------------------
step("受理更正 C3：整数 1 的报数更正为 nil，桶保留")

CORRECT_INT_NIL_LIST = "LIST-20261206-002-CORRECT-INTEGER-ONE-NIL"
correct_nil_op = {
  op: "set_bucket_value",
  time: HOUR,
  dimensions: { "档号" => 1 },
  value: nil,
  note: "该更正仅将整数1桶的值写成 nil，维度桶仍保留"
}

c3_result = publisher.accept_manifest!(
  CORRECT_INT_NIL_LIST,
  title: "整数1报数更正为空（桶保留）",
  operations: [correct_nil_op]
)
v3 = c3_result.version
c3_change = c3_result.changes.first

check("v3 版本号", v3.version_number, 3)
check("C3 恰好改动一个已发布桶", c3_result.changes.size, 1)
check("C3 精准命中整数1指纹（不碰字符串桶）",
      c3_change[:fingerprint], fingerprint_of({ "档号" => 1 }))
check("C3 改动前值", c3_change[:before][:value], 2)
check("C3 改动后值为 nil", c3_change[:after][:value], nil)
check("C3 桶状态仍为 live（桶保留）", c3_change[:after][:state], "live")

archive_one_v3 = v3.category("1档")
check_truthy("v3 1档类别仍发布（未整体消失）", archive_one_v3)
check("v3 1档仅剩有效但无数的桶 => 小计列为 nil", archive_one_v3&.value, nil)
check("v3 1档成员数为 1", archive_one_v3&.member_count, 1)
integer_live_v3 = v3.precise_bucket(time: HOUR, dimensions: { "档号" => 1 })
check_truthy("v3 整数1桶仍可精准查到", integer_live_v3)
check("v3 整数1桶自身值为 nil", integer_live_v3&.value, nil)
check("v3 待核小计仍为 12", v3.category_value("待核"), 12)

# ---------------------------------------------------------------------------
# C4：再撤去整数 1 桶 -> 1档整体消失
# ---------------------------------------------------------------------------
step("受理更正 C4：再撤去整数 1 的桶，1档整体消失")

WITHDRAW_INTEGER_LIST = "LIST-20261206-003-WITHDRAW-INTEGER-ONE"
c4_result = publisher.accept_manifest!(
  WITHDRAW_INTEGER_LIST,
  title: "撤回整数档号1桶",
  operations: [
    { op: "withdraw_bucket", time: HOUR, dimensions: { "档号" => 1 } }
  ]
)
v4 = c4_result.version

check("v4 版本号", v4.version_number, 4)
check("C4 改动指纹（整数1）", c4_result.changes.first[:fingerprint], fingerprint_of({ "档号" => 1 }))
check_falsy("v4 1档类别整体消失（无存活成员）", v4.category("1档"))
check("v4 1档读取值为 nil（类别不存在）", v4.category_value("1档"), nil)
check("v4 待核小计仍为 12", v4.category_value("待核"), 12)
live_hour_fingerprints_v4 =
  v4.live_buckets.select { |bucket| same_hour?(bucket, HOUR) }.map(&:fingerprint).sort
check("v4 本小时仅剩待核两桶（缺失/null）",
      live_hour_fingerprints_v4,
      [fingerprint_of({ "档号" => nil }), fingerprint_of({})].sort)

# ---------------------------------------------------------------------------
# 无关小时始终原样携带
# ---------------------------------------------------------------------------
step("核对无关小时的实际签收无需重交，各版本原样保留")
[1, 2, 3, 4].each do |number|
  version = publisher.version(number)
  other = version.buckets.find { |bucket| same_hour?(bucket, OTHER_HOUR) }
  check("v#{number} 无关小时桶存在且为 live", other&.state, "live")
  check("v#{number} 无关小时报数仍为 41", other&.value, 41)
end

# ---------------------------------------------------------------------------
# 旧版复核：两个已签入口与 v1 快照永远读到原两组
# ---------------------------------------------------------------------------
step("旧版复核：原始 Rollup 两入口仍读到最初两组实际值")

raw_missing = precise.call({})
raw_null = precise.call({ "档号" => nil })
raw_integer = precise.call({ "档号" => 1 })
raw_string = precise.call({ "档号" => "1" })

check("旧精准入口-缺失桶仍为 5", raw_missing&.value, 5)
check("旧精准入口-null桶仍为 7", raw_null&.value, 7)
check("旧精准入口-整数1仍为 2", raw_integer&.value, 2)
check("旧精准入口-字符串1仍为 3", raw_string&.value, 3)
check("旧 where_dimensions(档号:nil) 仍展开两条合计 12",
      Rollup.where_dimensions(档号: nil).where(name: FLOW, interval: INTERVAL, time: HOUR).sum(:value).to_i, 12)
check("旧 where_dimensions(档号:1) 仍展开同形两条合计 5",
      Rollup.where_dimensions(档号: 1).where(name: FLOW, interval: INTERVAL, time: HOUR).sum(:value).to_i, 5)
check("原始 rollups 表行数始终为 5（更正不改写旧仓）",
      Rollup.where(name: FLOW, interval: INTERVAL).count, 5)

v1_review = Rollup::Report::Version.find_by!(name: FLOW, interval: INTERVAL, version_number: 1)
check("v1 快照旧归类 1档=5 可重读", v1_review.category_value("1档"), 5)
check("v1 快照字符串旧键仍指回原值 3",
      v1_review.precise_bucket(time: HOUR, dimensions: { "档号" => "1" })&.value, 3)
check("v1 快照整数旧键仍指回原值 2",
      v1_review.precise_bucket(time: HOUR, dimensions: { "档号" => 1 })&.value, 2)

# 新版查询只走投影小计表；不会与旧明细混读
total_rows = Rollup::Report::CategoryTotal.where(version_id: [v1.id, v2.id, v3.id, v4.id]).order(:version_id, :id).map do |total|
  [total.version_id, total.category_key, total.value, total.member_count]
end
expected_total_rows = [
  [v1.id, "pending_verify", 12.0, 2],
  [v1.id, "archive_1", 5.0, 2],
  [v2.id, "pending_verify", 12.0, 2],
  [v2.id, "archive_1", 2.0, 1],
  [v3.id, "pending_verify", 12.0, 2],
  [v3.id, "archive_1", nil, 1],
  [v4.id, "pending_verify", 12.0, 2]
]
check("新版小计表逐版本内容（nil 小计成行；v4 无 1档行）", total_rows, expected_total_rows)

# ---------------------------------------------------------------------------
# 逐步重放与恢复：清空派生投影，仅靠台账 + 原始仓重建
# ---------------------------------------------------------------------------
step("恢复演练：清空 report 投影表，按受理台账逐步重放")

before_replay = publisher.export_replay
check("重放前台账清单数", publisher.manifest_count, 4)

rebuilt_current = publisher.rebuild!

check("重放后当前版本为 v4", rebuilt_current&.version_number, 4)
after_replay = publisher.export_replay
check("重放版本数与发布时一致", after_replay.size, before_replay.size)
check("重放投影（桶状态/值/小计）与逐步发布完全一致", after_replay, before_replay)
check("重放后 v1 待核=12", publisher.version(1).category_value("待核"), 12)
check("重放后 v1 1档=5", publisher.version(1).category_value("1档"), 5)
check("重放后 v2 1档=2", publisher.version(2).category_value("1档"), 2)
check("重放后 v3 1档=nil（无数桶语义保留）", publisher.version(3).category_value("1档"), nil)
check_truthy("重放后 v3 1档类别仍在", publisher.version(3).category("1档"))
check_falsy("重放后 v4 1档类别消失", publisher.version(4).category("1档"))
check("重放后无关小时仍为 41",
      publisher.version(4).buckets.find { |bucket| same_hour?(bucket, OTHER_HOUR) }&.value, 41)

publisher.rebuild!
check("二次重放结果稳定（仍 v4）", publisher.current_version&.version_number, 4)
check("二次重放后台账清单仍为 4（重放不产生新受理）", publisher.manifest_count, 4)

# 重放后重复受理旧清单依旧幂等
late_duplicate = publisher.accept_manifest!(WITHDRAW_INTEGER_LIST, operations: [{
  op: "withdraw_bucket", time: HOUR, dimensions: { "档号" => 1 }
}])
check("重放后重复提交 C4 仍只算一次", late_duplicate.applied?, false)
check("重放后版本数仍为 4", Rollup::Report::Version.where(name: FLOW, interval: INTERVAL).count, 4)

# 恢复后两个旧读口的组与实际值仍可重读
check("恢复后旧精准-字符串1仍为 3", precise.call({ "档号" => "1" })&.value, 3)
check("恢复后旧精准-整数1仍为 2", precise.call({ "档号" => 1 })&.value, 2)
check("恢复后旧 where_dimensions(档号:nil) 仍为 12",
      Rollup.where_dimensions(档号: nil).where(name: FLOW, interval: INTERVAL, time: HOUR).sum(:value).to_i, 12)
check("恢复后旧 where_dimensions(档号:1) 仍为 5",
      Rollup.where_dimensions(档号: 1).where(name: FLOW, interval: INTERVAL, time: HOUR).sum(:value).to_i, 5)

# ---------------------------------------------------------------------------
# 产物：逐版本重放 JSON 落盘（便于复核每个旧键留在哪里、更正改动了哪些桶）
# ---------------------------------------------------------------------------
step("写出逐版本重放产物 tmp/archive_report_replay.json")
artifact = {
  question_id: "GSB1109-PERSONAL-60121",
  flow: FLOW,
  interval: INTERVAL,
  hour: HOUR.utc.iso8601,
  adapter: "sqlite-json",
  checks: @checks,
  timeline: [
    { version: 1, manifest_id: INITIAL_LIST, category_totals: { "待核" => 12, "1档" => 5 } },
    { version: 2, manifest_id: WITHDRAW_STRING_LIST, correction: "withdraw {档号:\"1\"} value=3", category_totals: { "待核" => 12, "1档" => 2 } },
    { version: 3, manifest_id: CORRECT_INT_NIL_LIST, correction: "set {档号:1} value=nil (bucket retained)", category_totals: { "待核" => 12, "1档" => nil } },
    { version: 4, manifest_id: WITHDRAW_INTEGER_LIST, correction: "withdraw {档号:1}", category_totals: { "待核" => 12, "1档" => "absent" } }
  ],
  correction_impacts: [c2_result, c3_result, c4_result].map do |result|
    {
      manifest_id: result.manifest.manifest_id,
      version: result.version.version_number,
      changes: result.changes.map do |change|
        {
          op: change[:op].to_s,
          time: Rollup::Report.normalize_time(change[:time]).utc.iso8601,
          fingerprint: change[:fingerprint],
          dimensions: change[:dimensions],
          before: change[:before],
          after: change[:after],
          note: change[:note]
        }
      end
    }
  end,
  replay: publisher.export_replay
}

begin
  FileUtils.mkdir_p(File.join(ROOT, "tmp"))
  artifact_path = File.join(ROOT, "tmp", "archive_report_replay.json")
  File.write(artifact_path, JSON.pretty_generate(artifact))
  puts "  已写出 #{artifact_path}"
rescue StandardError => e
  puts "  （产物落盘跳过：#{e.class}: #{e.message}）"
end

# ---------------------------------------------------------------------------
# 汇总时间线
# ---------------------------------------------------------------------------
step("时间线汇总（每版本每小时真实仓内桶 + 批准新归类）")
publisher.export_replay.each do |version_data|
  puts "  v#{version_data[:version]} (#{version_data[:manifest_id]})"
  version_data[:buckets].each do |bucket|
    next unless bucket[:time].start_with?(HOUR.utc.strftime("%Y-%m-%dT%H:%M")) ||
                bucket[:time].start_with?(OTHER_HOUR.utc.strftime("%Y-%m-%dT%H:%M"))

    puts "    bucket #{bucket[:time]} dims=#{bucket[:dimensions].inspect} value=#{bucket[:value].inspect} state=#{bucket[:state]} origin=#{bucket[:origin]}"
  end
  version_data[:totals].each do |total|
    puts "    total #{total[:label]}(#{total[:key]}) value=#{total[:value].inspect} members=#{total[:member_count]}"
  end
end

puts "\n" + "=" * 72
puts "ACCEPTANCE PASSED：#{@checks} 项断言全部通过"
puts "两个原读口在 SQLite JSON 本地适配器上实读通过；v1..v4 发布、幂等、" \
     "重放恢复与旧版复核均符合题面。"
puts "=" * 72
exit 0
