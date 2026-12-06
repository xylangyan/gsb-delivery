# frozen_string_literal: true

require_relative '../../lib/gsb_review'

RSpec.describe '规划器与证据引擎的通用规则' do
  def fact(row, field, state, **kwargs)
    GsbReview::Fact.new(row: row, field: field, state: state, **kwargs)
  end

  def result(config_id, facts)
    row_count = facts.keys.map(&:first).max || 1
    GsbReview::Runner::Result.new(
      config: GsbReview::Config.new(id: config_id, options: {}),
      rows: row_count.times.map { {} }, facts: facts, path: :ruby, native_loaded: false, headers: []
    )
  end

  def probe(row, field, granularity)
    GsbReview::Probe.new(row: row, field: field, granularity: granularity)
  end

  def ticket(id, price, probes)
    GsbReview::Ticket.new(id: id, price: price, probes: probes)
  end

  def synthetic_case(tickets:, config_ids: %w[X Y], fields: ['金额'])
    GsbReview::Case.new(
      name: 'synthetic', dir: '.', csv_path: 'original.csv', fields: fields,
      configs: config_ids.map { |id| GsbReview::Config.new(id: id, options: {}) },
      tickets: tickets
    )
  end

  describe '同价字典序 tie-break' do
    # 三个配置 X/Y/Z，两个分歧单元格产生三对可区分配置；
    # 三套同价（均为 3）方案：[10]、[1,20]、[2,30]，字典序最小为 [1,20]。
    let(:runs) do
      [
        result('X', {
          [1, '金额'] => GsbReview::Fact.absent(1, '金额'),
          [2, '金额'] => fact(2, '金额', :string, value: 'a', ruby_class: 'String')
        }),
        result('Y', {
          [1, '金额'] => GsbReview::Fact.from_value(1, '金额', nil),
          [2, '金额'] => fact(2, '金额', :string, value: 'a', ruby_class: 'String')
        }),
        result('Z', {
          [1, '金额'] => GsbReview::Fact.absent(1, '金额'),
          [2, '金额'] => fact(2, '金额', :string, value: 'b', ruby_class: 'String')
        })
      ]
    end

    let(:tickets) do
      [
        ticket(10, 3, [probe(1, '金额', 'key'), probe(2, '金额', 'ruby_value')]),
        ticket(1, 1, [probe(1, '金额', 'key')]),
        ticket(20, 2, [probe(2, '金额', 'ruby_value')]),
        ticket(2, 1, [probe(1, '金额', 'key')]),
        ticket(30, 2, [probe(2, '金额', 'ruby_value')])
      ]
    end

    it '同价时取升序票号列表字典序最小的方案 [1,20]' do
      plan = GsbReview::Planner.plan(synthetic_case(tickets: tickets, config_ids: %w[X Y Z]), runs, %w[X Y Z])
      expect(plan.total_cost).to eq 3
      expect(plan.chosen_ids).to eq [1, 20]
    end

    it '单票同覆盖同价时取票号较小者 [10] 而非 [20]' do
      simple_runs = [
        result('X', { [1, '金额'] => GsbReview::Fact.absent(1, '金额') }),
        result('Y', { [1, '金额'] => GsbReview::Fact.from_value(1, '金额', nil) })
      ]
      simple_tickets = [
        ticket(20, 2, [probe(1, '金额', 'key')]),
        ticket(10, 2, [probe(1, '金额', 'key')])
      ]
      plan = GsbReview::Planner.plan(synthetic_case(tickets: simple_tickets), simple_runs, %w[X Y])
      expect(plan.chosen_ids).to eq [10]
      expect(plan.total_cost).to eq 2
    end
  end

  describe '不可区分配置对' do
    it '买齐全部票仍只有纸面粒度时，absent 与 nil 被列为不可区分对，且票单为空、费用 0' do
      runs = [
        result('P', { [1, '金额'] => GsbReview::Fact.absent(1, '金额') }),
        result('Q', { [1, '金额'] => GsbReview::Fact.from_value(1, '金额', nil) })
      ]
      tickets = [ticket(1, 10, [probe(1, '金额', 'paper')])]
      plan = GsbReview::Planner.plan(synthetic_case(tickets: tickets, config_ids: %w[P Q]), runs, %w[P Q])
      expect(plan.chosen_ids).to eq []
      expect(plan.total_cost).to eq 0
      expect(plan.indistinguishable_pairs.map(&:ids)).to eq [['P', 'Q']]
      cell = plan.indistinguishable_pairs.first.cells.first
      expect([cell.row, cell.field]).to eq [1, '金额']
    end

    it '部分可分开时，其余对仍按最低费用查，不可区分对照常列出' do
      runs = [
        result('P', {
          [1, '金额'] => GsbReview::Fact.absent(1, '金额'),
          [2, '金额'] => fact(2, '金额', :string, value: 'z', ruby_class: 'String')
        }),
        result('Q', {
          [1, '金额'] => GsbReview::Fact.from_value(1, '金额', nil),
          [2, '金额'] => fact(2, '金额', :string, value: 'z', ruby_class: 'String')
        }),
        result('R', {
          [1, '金额'] => fact(1, '金额', :numeric, value: 1, ruby_class: 'Integer'),
          [2, '金额'] => fact(2, '金额', :string, value: 'x', ruby_class: 'String')
        }),
        result('S', {
          [1, '金额'] => fact(1, '金额', :numeric, value: 1, ruby_class: 'Integer'),
          [2, '金额'] => fact(2, '金额', :string, value: 'y', ruby_class: 'String')
        })
      ]
      # P/Q 的分歧只在第1行且只有纸面票（不可区分）；R/S 在第2行有 ruby_value 票可分。
      tickets = [
        ticket(1, 5, [probe(1, '金额', 'paper')]),
        ticket(20, 2, [probe(2, '金额', 'ruby_value')])
      ]
      plan = GsbReview::Planner.plan(
        synthetic_case(tickets: tickets, config_ids: %w[P Q R S], fields: %w[金额]),
        runs, %w[P Q R S]
      )
      expect(plan.chosen_ids).to eq [20]
      expect(plan.total_cost).to eq 2
      expect(plan.indistinguishable_pairs.map(&:ids)).to include(['P', 'Q'])
      separable = plan.required_pairs.map(&:ids)
      expect(separable).to include(['R', 'S'])
      expect(separable).not_to include(['P', 'Q'])
    end
  end

  describe '没有匹配配置时定位最先无法相容的已知核查记录' do
    it '顺序过滤在第二条记录处清空候选集时，报告第二条记录及其逐配置投影' do
      runs = [
        result('X', { [1, '金额'] => fact(1, '金额', :numeric, value: 9, ruby_class: 'Integer') }),
        result('Y', { [1, '金额'] => fact(1, '金额', :numeric, value: 1, ruby_class: 'Integer') })
      ]
      r1 = GsbReview::Record.new(
        id: 'r1-paper-9', row: 1, field: '金额', granularity: 'paper',
        observed: { 'surface' => 'text', 'text' => '9' }
      )
      r2 = GsbReview::Record.new(
        id: 'r2-key-absent', row: 1, field: '金额', granularity: 'key',
        observed: { 'key_present' => false }
      )
      outcome = GsbReview::Evidence.filter(runs, [r1, r2])
      expect(outcome.survivors).to eq []
      expect(outcome.conflict.index).to eq 1
      expect(outcome.conflict.record.id).to eq 'r2-key-absent'
      expect(outcome.conflict.diagnostics.map { |d| d['config_id'] }).to eq %w[X Y]
      expect(outcome.steps.first.compatible_ids).to eq ['X']
    end

    it '第一条记录就与所有配置不相容时，报告第一条' do
      runs = [
        result('X', { [1, '金额'] => fact(1, '金额', :numeric, value: 1, ruby_class: 'Integer') })
      ]
      r0 = GsbReview::Record.new(
        id: 'r0-impossible', row: 1, field: '金额', granularity: 'paper',
        observed: { 'surface' => 'text', 'text' => '7' }
      )
      outcome = GsbReview::Evidence.filter(runs, [r0])
      expect(outcome.conflict.index).to eq 0
      expect(outcome.conflict.record.id).to eq 'r0-impossible'
      expect(GsbReview::TextReport.conflict_lines(outcome.conflict).join("\n")).to include('r0-impossible')
    end
  end

  describe '补查替身的固定粒度约束' do
    let(:sample_dir) { File.expand_path('../../review/sample', __dir__) }

    it '回执探针超出票单声明（如 key 票返回 ruby_value 类型）时拒绝回放' do
      sample = GsbReview::CaseLoader.load(sample_dir)
      tampered = GsbReview::Case.new(
        name: 'tampered', dir: sample.dir, csv_path: sample.csv_path, fields: sample.fields,
        configs: sample.configs, stubs: sample.stubs,
        tickets: [ticket(10, 2, [probe(1, '金额', 'key')])],
        receipts: {
          '10' => [
            { 'row' => 1, 'field' => '金额', 'granularity' => 'ruby_value',
              'observed' => { 'state' => 'nil', 'ruby_class' => 'NilClass' } }
          ]
        }
      )
      expect { GsbReview::LookupDouble.new(tampered).fetch(10) }
        .to raise_error(GsbReview::UnscheduledProbeError, /未声明探针/)
    end

    it '查询目录中不存在的票号时报 UnknownTicketError' do
      sample = GsbReview::CaseLoader.load(sample_dir)
      expect { GsbReview::LookupDouble.new(sample).fetch(999) }
        .to raise_error(GsbReview::UnknownTicketError)
    end
  end
end
