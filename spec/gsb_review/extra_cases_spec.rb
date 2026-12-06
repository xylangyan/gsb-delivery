# frozen_string_literal: true

require_relative '../../lib/gsb_review'
require 'open3'
require 'rbconfig'

RSpec.describe '随附额外案件：冲突定位与不可区分对' do
  CASES_DIR = File.expand_path('../../review/cases', __dir__)
  EXTRA_BIN = File.expand_path('../../bin/gsb-review', __dir__)

  describe 'review/cases/conflict（无匹配配置）' do
    let(:case_) { GsbReview::CaseLoader.load(File.join(CASES_DIR, 'conflict')) }

    it '顺序过滤在第二条记录处清空候选集，并指出该记录及各配置投影' do
      review = GsbReview::Review.new(case_)
      expect(review.baseline.ok?).to be false
      conflict = review.baseline.conflict
      expect(conflict.index).to eq 1
      expect(conflict.record.id).to eq 'stub-r2-ruby-numeric-zero'
      expect(conflict.record.granularity).to eq 'ruby_value'
      expect(conflict.diagnostics.map { |d| d['config_id'] }).to eq %w[X Y]
      projections = conflict.diagnostics.map { |d| d['projected'] }
      expect(projections).to include('state' => 'absent')
      expect(projections).to include('state' => 'nil', 'ruby_class' => 'NilClass')
      report = GsbReview::TextReport.plan_sheet(review)
      expect(report).to include('最先无法相容的已知核查记录（第 2 条）')
      expect(report).to include('stub-r2-ruby-numeric-zero')
    end

    it 'CLI plan 以退出码 3 报告冲突（文本与 JSON）' do
      out, status = Open3.capture2e(RbConfig.ruby, EXTRA_BIN, 'plan', '--case', File.join(CASES_DIR, 'conflict'))
      expect(status.exitstatus).to eq 3
      expect(out).to include('最先无法相容的已知核查记录')
      expect(out).to include('stub-r2-ruby-numeric-zero')

      json_out, json_status = Open3.capture2e(
        RbConfig.ruby, EXTRA_BIN, 'plan', '--case', File.join(CASES_DIR, 'conflict'), '--format', 'json'
      )
      expect(json_status.exitstatus).to eq 3
      json = JSON.parse(json_out)
      expect(json['baseline']['conflict']['record']['id']).to eq 'stub-r2-ruby-numeric-zero'
      expect(json['plan']).to be_nil
      expect(json['fields']).to eq []
    end
  end

  describe 'review/cases/indistinguishable（买齐票仍不可区分）' do
    let(:case_) { GsbReview::CaseLoader.load(File.join(CASES_DIR, 'indistinguishable')) }

    it 'absent 与 nil 在仅有的纸面票下被列为不可区分配置对，票单为空、费用 0' do
      review = GsbReview::Review.new(case_)
      expect(review.baseline.survivors).to eq %w[P Q]
      plan = review.plan
      expect(plan.chosen_ids).to eq []
      expect(plan.total_cost).to eq 0
      expect(plan.indistinguishable_pairs.map(&:ids)).to eq [['P', 'Q']]
      report = GsbReview::TextReport.plan_sheet(review)
      expect(report).to include('配置 P 与 Q')
      expect(report).to include('不可区分')
      expect(report).to include('没有任何可购买的票能分开剩余分歧')
    end

    it '回放纸面替身后字段仍分歧，review 以退出码 4 提示仍需裁定' do
      review = GsbReview::Review.new(case_)
      review.apply_offline_double!
      expect(review.application.survivors).to eq %w[P Q]
      entries = review.field_report
      amount = entries.find { |e| e.row == 1 && e.field == '金额' }
      expect(amount.determined).to be false
      expect(amount.facts_by_config.map { |id, fact| [id, fact.state] }).to eq [['P', :absent], ['Q', :nil]]

      out, status = Open3.capture2e(
        RbConfig.ruby, EXTRA_BIN, 'review', '--case', File.join(CASES_DIR, 'indistinguishable')
      )
      expect(status.exitstatus).to eq 4
      expect(out).to include('配置 P:')
      expect(out).to include('配置 Q:')
      expect(out).to include('不可区分配置对')
    end
  end
end
