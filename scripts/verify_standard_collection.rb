#!/usr/bin/env ruby
# frozen_string_literal: true

# GSB1109-PERSONAL-60121 — 回归核对：未启用 dimensions 迁移的普通 Rollup 采集
# 继续按当前方式出表（标准 rollups 表，无 dimensions 列）。
#
# 运行：
#   ruby scripts/verify_standard_collection.rb
# （脚本会尝试挂载任务预置 gem home；也可带 GEM_HOME/GEM_PATH 环境变量。）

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

require "rollups"
require "active_record"
require "sqlite3"

class StandardVerifyFailure < StandardError; end

$checks = 0
def check(description, actual, expected)
  $checks += 1
  if actual == expected
    puts "  ✓ #{description} => #{actual.inspect}"
  else
    puts "  ✗ #{description}: expected #{expected.inspect}, got #{actual.inspect}"
    raise StandardVerifyFailure, description
  end
end

ActiveRecord::Base.establish_connection(adapter: "sqlite3", database: ":memory:")
ActiveRecord.default_timezone = :utc
Time.zone = "UTC"
ActiveRecord::Base.logger = Logger.new(nil)
ActiveRecord::Migration.verbose = false

# 与 lib/generators/templates/standard.rb.tt 一致：没有 dimensions 列。
ActiveRecord::Schema.define do
  create_table :rollups, force: true do |table|
    table.string :name, null: false
    table.string :interval, null: false
    table.datetime :time, null: false
    table.float :value
  end
  add_index :rollups, [:name, :interval, :time], unique: true

  create_table :users, force: true do |table|
    table.string :browser
    table.timestamps
  end
end

class User < ActiveRecord::Base
end

puts "普通 Rollup 采集回归（标准表，未启用 dimensions 迁移）"
puts "Ruby #{RUBY_VERSION} | ActiveRecord #{ActiveRecord::VERSION::STRING} | SQLite #{Rollup.connection.select_value('select sqlite_version()')}"

check("dimensions 列不存在", Rollup.column_names.include?("dimensions"), false)
check("Utils.dimensions_supported? 为 false", Rollup::Utils.dimensions_supported?, false)

# 三天各一个用户，按天计数采集。
day = Time.utc(2026, 12, 6, 12, 0, 0)
3.times do |i|
  User.create!(browser: %w[Firefox Chrome Safari][i], created_at: day - i.days, updated_at: day - i.days)
end

User.rollup("普通收件采集")

check("生成 3 条日粒度 rollup 桶", Rollup.where(name: "普通收件采集", interval: "day").count, 3)
check("桶列不含 dimensions", Rollup.last.attributes.key?("dimensions"), false)

series = Rollup.series("普通收件采集")
expected = {
  Date.new(2026, 12, 4) => 1,
  Date.new(2026, 12, 5) => 1,
  Date.new(2026, 12, 6) => 1
}
check("按天出表值正确", series.transform_values(&:to_i), expected)

# 维度读口在未迁移时保持原来的“不支持”行为，而不是静默走错 SQL。
error = nil
begin
  Rollup.where_dimensions(browser: "Firefox").to_a
rescue RuntimeError => e
  error = e
end
check("where_dimensions 在无 dimensions 列时仍报 Dimensions not supported",
      error&.message, "Dimensions not supported")

puts "\n" + "=" * 72
puts "STANDARD COLLECTION PASSED：#{$checks} 项断言通过；未启用迁移的采集路径保持现状。"
puts "=" * 72
exit 0
