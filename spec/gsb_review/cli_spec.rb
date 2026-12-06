# frozen_string_literal: true

require 'open3'
require 'rbconfig'
require 'json'

RSpec.describe 'bin/gsb-review 本机复核入口' do
  ROOT = File.expand_path('../..', __dir__)
  BIN = File.join(ROOT, 'bin', 'gsb-review')
  RUBY = RbConfig.ruby

  def run_cli(*args)
    out, status = Open3.capture2e(RUBY, BIN, *args, chdir: ROOT)
    [out, status.exitstatus]
  end

  it 'demo 子命令退出 0 并打印题面规定的选择与结论' do
    out, status = run_cli('demo')
    expect(status).to eq(0), out
    expect(out).to include('DEMO OK')
    expect(out).to include('选定: [30] 总费用 3')
    expect(out).to include('选定: [10, 20] 总费用 4')
    expect(out).to include('回执后选定配置: A')
    expect(out).to include('两路径矩阵一致: true')
  end

  it 'verify-paths 子命令回验 Ruby 与原生 C 路径一致' do
    out, status = run_cli('verify-paths')
    expect(status).to eq(0), out
    expect(out).to include('VERIFY OK')
    expect(out).to include('原生 C 解析路径: 扩展已加载')
  end

  it 'plan --format json 给出补查前固定票单 [30] / 费用 3' do
    out, status = run_cli('plan', '--format', 'json')
    expect(status).to eq(0), out
    json = JSON.parse(out)
    expect(json['plan']['ticket_ids']).to eq [30]
    expect(json['plan']['total_cost']).to eq 3
    expect(json['baseline']['surviving_configs']).to eq %w[A B C]
  end

  it 'review 子命令输出新仓补入清单并以 0 退出' do
    out, status = run_cli('review')
    expect(status).to eq(0), out
    expect(out).to include('回执后剩余配置: A')
    expect(out).to include('第1行 货号: 文本 "001"')
    expect(out).to include('第1行 金额: 键不出现 (absent)')
    expect(out).to include('全部复核字段已在剩余配置下共同确定')
  end

  it 'double 子命令打印票 30 的离线替身回执' do
    out, status = run_cli('double', '30', '--format', 'json')
    expect(status).to eq(0), out
    json = JSON.parse(out)
    expect(json['ticket_id']).to eq 30
    expect(json['offline_double']).to be true
    expect(json['records'].map { |r| r['granularity'] }).to eq %w[key ruby_value]
  end

  it '未知子命令返回非零并给出帮助' do
    _out, status = run_cli('frobnicate')
    expect(status).not_to eq(0)
  end
end
