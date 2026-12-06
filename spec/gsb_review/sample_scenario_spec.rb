# frozen_string_literal: true

require_relative '../../lib/gsb_review'
require 'json'
require 'open3'
require 'rbconfig'

RSpec.describe '题面小样：三条 001 / 金额 0,NA,1 的票联复核' do
  SAMPLE_DIR = File.expand_path('../../review/sample', __dir__)

  let(:case_) { GsbReview::CaseLoader.load(SAMPLE_DIR) }
  let(:runs) { GsbReview::Runner.read_case(case_, path: :ruby) }
  let(:runs_by_id) { runs.each_with_object({}) { |run, acc| acc[run.config_id] = run } }

  it '案件目录包含原 CSV、三个核准配置、票联与补查票目录、离线回执' do
    expect(File.file?(File.join(SAMPLE_DIR, 'original.csv'))).to be true
    expect(case_.configs.map(&:id)).to eq %w[A B C]
    expect(case_.stubs.size).to eq 2
    expect(case_.tickets.map(&:id).map(&:to_s)).to eq %w[1 2 10 20 30]
    expect(case_.receipt_records('30').size).to eq 2
  end

  describe '用给出的配置分别实际读取原件（SmarterCSV Ruby 解析路径）' do
    it '三个配置都读出 3 条数据行，货号始终是文本 "001"' do
      expect(runs.size).to eq 3
      runs.each do |run|
        expect(run.row_count).to eq 3
        (1..3).each do |row|
          huo = run.fact_at(row, '货号')
          expect(huo.state).to eq :string
          expect(huo.value).to eq '001'
          expect(huo.ruby_class).to eq 'String'
        end
      end
    end

    it 'A：去掉零 → 第一行金额键不出现；NA 判 nil → 第二行键存在且为 NilClass；第三行数值 1' do
      a = runs_by_id['A']
      expect(a.fact_at(1, '金额')).to have_attributes(state: :absent)
      expect(a.fact_at(2, '金额')).to have_attributes(state: :nil, value: nil, ruby_class: 'NilClass')
      expect(a.fact_at(3, '金额')).to have_attributes(state: :numeric, value: 1, ruby_class: 'Integer')
    end

    it 'B：0 与 NA 都判 nil（键保留），第一行与第二行金额都是 nil' do
      b = runs_by_id['B']
      expect(b.fact_at(1, '金额')).to have_attributes(state: :nil, ruby_class: 'NilClass')
      expect(b.fact_at(2, '金额')).to have_attributes(state: :nil, ruby_class: 'NilClass')
      expect(b.fact_at(3, '金额')).to have_attributes(state: :numeric, value: 1)
    end

    it 'C：去掉零 → 第一行键不出现；NA 不判 nil → 第二行留下字符串 "NA"' do
      c = runs_by_id['C']
      expect(c.fact_at(1, '金额')).to have_attributes(state: :absent)
      expect(c.fact_at(2, '金额')).to have_attributes(state: :string, value: 'NA', ruby_class: 'String')
      expect(c.fact_at(3, '金额')).to have_attributes(state: :numeric, value: 1, ruby_class: 'Integer')
    end

    it 'absent / nil / string / numeric 是四种互不相同的事实' do
      facts = [
        GsbReview::Fact.absent(1, '金额'),
        GsbReview::Fact.from_value(1, '金额', nil),
        GsbReview::Fact.from_value(1, '金额', '0'),
        GsbReview::Fact.from_value(1, '金额', 0)
      ]
      facts.each_with_index do |fact, i|
        facts.each_with_index do |other, j|
          next if i == j

          expect(fact.same_as?(other)).to be(false), "事实 #{i} 不应等于 #{j}"
        end
      end
      expect(GsbReview::Fact.from_value(3, '金额', '1')).not_to eq(GsbReview::Fact.from_value(3, '金额', 1))
    end
  end

  describe '现存票联（旧纸面）排除' do
    let(:baseline) { GsbReview::Evidence.filter(runs, case_.stubs) }

    it '旧纸只留第一行空栏与第三行 1，三个配置都相容' do
      expect(baseline.conflict).to be_nil
      expect(baseline.survivors).to eq %w[A B C]
      expect(baseline.steps.map(&:compatible_ids)).to eq [%w[A B C], %w[A B C]]
    end

    it '纸面粒度不会暴露键存在性或 Ruby 类型（absent 与 nil 的纸面投影都是 blank）' do
      a_row1 = runs_by_id['A'].fact_at(1, '金额')
      b_row1 = runs_by_id['B'].fact_at(1, '金额')
      expect(a_row1.state).to eq :absent
      expect(b_row1.state).to eq :nil
      expect(a_row1.observation('paper')).to eq('surface' => 'blank')
      expect(b_row1.observation('paper')).to eq('surface' => 'blank')
    end
  end

  describe '补查前固定的最低费用票单' do
    let(:baseline) { GsbReview::Evidence.filter(runs, case_.stubs) }
    let(:plan) { GsbReview::Planner.plan(case_, runs, baseline.survivors) }

    it '应选票 30：升序票号列表 [30]，总费用 3（一票覆盖两个探针只收一次费）' do
      expect(plan.chosen_ids).to eq [30]
      expect(plan.total_cost).to eq 3
      expect(plan.tickets.map(&:id)).to eq [30]
      expect(plan.tickets.first.probes.size).to eq 2
      expect(plan.indistinguishable_pairs).to be_empty
    end

    it '两张更便宜的复述票（1、2，各花 1）只复述已知纸面，永远不会被选入' do
      expect(case_.tickets.find { |t| t.id == 1 }.price).to eq 1
      expect(case_.tickets.find { |t| t.id == 2 }.price).to eq 1
      expect(plan.chosen_ids).not_to include(1, 2)
    end

    it '撤去票 30 后应选 10、20，总费用 4' do
      catalog = GsbReview::Case.new(
        name: case_.name, dir: case_.dir, csv_path: case_.csv_path, fields: case_.fields,
        configs: case_.configs, stubs: case_.stubs,
        tickets: case_.tickets.reject { |t| t.id.to_s == '30' },
        receipts: case_.receipts
      )
      plan_without_30 = GsbReview::Planner.plan(catalog, runs, baseline.survivors)
      expect(plan_without_30.chosen_ids).to eq [10, 20]
      expect(plan_without_30.total_cost).to eq 4
    end

    it '票单保证：无论票 30 返回哪种允许结果，剩余配置的补入事实都一致' do
      %w[A B C].each do |config_id|
        true_run = runs_by_id[config_id]
        records = plan.tickets.flat_map do |ticket|
          ticket.probes.map do |probe|
            GsbReview::Record.new(
              row: probe.row, field: probe.field, granularity: probe.granularity,
              observed: true_run.fact_at(probe.row, probe.field).observation(probe.granularity),
              id: "sim-#{config_id}-#{probe.row}-#{probe.granularity}",
              ticket: ticket.id
            )
          end
        end
        result = GsbReview::Evidence.filter(runs, case_.stubs + records)
        expect(result.conflict).to be_nil
        expect(result.survivors).to eq([config_id])
      end
    end

    it '撤去 30 后，[10,20] 票单对每种允许结果同样能唯一锁定配置' do
      catalog = GsbReview::Case.new(
        name: case_.name, dir: case_.dir, csv_path: case_.csv_path, fields: case_.fields,
        configs: case_.configs, stubs: case_.stubs,
        tickets: case_.tickets.reject { |t| t.id.to_s == '30' },
        receipts: case_.receipts
      )
      plan10_20 = GsbReview::Planner.plan(catalog, runs, baseline.survivors)
      expect(plan10_20.chosen_ids).to eq [10, 20]
      %w[A B C].each do |config_id|
        true_run = runs_by_id[config_id]
        records = plan10_20.tickets.flat_map do |ticket|
          ticket.probes.map do |probe|
            GsbReview::Record.new(
              row: probe.row, field: probe.field, granularity: probe.granularity,
              observed: true_run.fact_at(probe.row, probe.field).observation(probe.granularity)
            )
          end
        end
        result = GsbReview::Evidence.filter(runs, case_.stubs + records)
        expect(result.survivors).to eq [config_id]
      end
    end
  end

  describe '离线补查替身与实查票 30 的结果' do
    it '替身只回放 receipts.yml 中票 30 已声明的两个固定粒度回执' do
      receipt = GsbReview::LookupDouble.new(case_).fetch(30)
      expect(receipt.ticket.price).to eq 3
      expect(receipt.records.map { |r| [r.row, r.field, r.granularity] }).to eq [
        [1, '金额', 'key'],
        [2, '金额', 'ruby_value']
      ]
      expect(receipt.records[0].observed).to eq('key_present' => false)
      expect(receipt.records[1].observed['state']).to eq 'nil'
      expect(receipt.records[1].observed['ruby_class']).to eq 'NilClass'
    end

    it '实查 30 返回“第一行没有金额、第二行金额为 nil”后选定 A，货号仍为文本 001' do
      review = GsbReview::Review.new(case_, path: :ruby)
      review.apply_offline_double!
      expect(review.application.conflict).to be_nil
      expect(review.application.survivors).to eq ['A']

      entries = review.field_report
      by_cell = entries.each_with_object({}) { |e, acc| acc[[e.row, e.field]] = e }
      expect(by_cell[[1, '货号']]).to have_attributes(determined: true)
      expect(by_cell[[1, '货号']].fact).to have_attributes(state: :string, value: '001', ruby_class: 'String')
      expect(by_cell[[1, '金额']].fact.state).to eq :absent
      expect(by_cell[[2, '金额']].fact).to have_attributes(state: :nil, ruby_class: 'NilClass')
      expect(by_cell[[3, '金额']].fact).to have_attributes(state: :numeric, value: 1, ruby_class: 'Integer')
      expect(entries.all?(&:determined)).to be true

      json = JSON.parse(review.to_json)
      expect(json['application']['surviving_configs']).to eq ['A']
      huo1 = json['fields'].find { |f| f['row'] == 1 && f['field'] == '货号' }
      expect(huo1['new_warehouse']['mode']).to eq 'set_text'
      expect(huo1['new_warehouse']['value']).to eq '001'
      amt1 = json['fields'].find { |f| f['row'] == 1 && f['field'] == '金额' }
      expect(amt1['new_warehouse']['mode']).to eq 'omit_key'
      amt2 = json['fields'].find { |f| f['row'] == 2 && f['field'] == '金额' }
      expect(amt2['new_warehouse']['mode']).to eq 'set_null'
    end
  end

  describe 'Ruby 路径与原生 C 解析路径双回验' do
    it '两条路径对三个配置产出完全相同的事实矩阵' do
      GsbReview::NativePath.ensure_available!
      expect(GsbReview::NativePath.available?).to be true
      ruby_runs = GsbReview::Runner.read_case(case_, path: :ruby)
      native_runs = GsbReview::Runner.read_case(case_, path: :native)
      key = lambda do |rs|
        rs.map { |run| [run.config_id, run.facts.sort.map { |(row, field), fact| [[row, field], fact.to_h] }] }
      end
      expect(key.call(native_runs)).to eq(key.call(ruby_runs))
    end
  end

  describe 'Demo 自检入口' do
    it 'GsbReview::Demo.run 全部检查通过' do
      result = GsbReview::Demo.run(io: StringIO.new, case_dir: SAMPLE_DIR)
      failed = result[:checks].reject(&:ok)
      expect(failed.map(&:name)).to eq([])
      expect(result[:ok]).to be true
      expect(result[:checks].size).to be >= 20
    end
  end
end
