# frozen_string_literal: true

require 'spec_helper'

describe Hashdiff::Reconcile do
  let(:original) do
    {
      'rows' => [
        { 'id' => 'A', 'count' => 10 },
        { 'id' => 'B', 'count' => 10 },
        { 'id' => 'C', 'count' => 10 }
      ],
      'source.id' => 'open',
      'source' => { 'id' => '备用' }
    }
  end

  let(:stations) do
    {
      'M' => [
        ['-', 'rows[0]', { 'id' => 'A', 'count' => 10 }]
      ],
      'W' => [
        ['~', 'rows[0].count', 10, 11],
        ['~', ['source.id'], 'open', 'closed']
      ]
    }
  end

  def cell(report, station, index)
    report['orders'][station].find { |item| item['order'] == index }
  end

  def replay(witness, base)
    document = Marshal.load(Marshal.dump(base))
    witness['replay'].each { |change| Hashdiff.patch!(document, [change]) }
    document
  end

  describe 'the fully observed inventory count' do
    let(:observations) do
      [
        { 'stable_parts' => ['rows', 0], 'state' => 'absent' },
        { 'stable_parts' => ['rows', 1, 'count'], 'state' => 'present', 'value' => 10 },
        { 'stable_parts' => ['rows', 2, 'count'], 'state' => 'present', 'value' => 10 },
        { 'parts' => ['source.id'], 'state' => 'present', 'value' => 'closed' },
        { 'parts' => ['source', 'id'], 'state' => 'present', 'value' => '备用' }
      ]
    end

    let(:report) do
      described_class.audit(
        original: original,
        stations: stations,
        prefixes: { 'M' => [0, 1], 'W' => [2, 2] },
        observations: observations
      )
    end

    it 'is satisfiable and gives a direct conclusion for every order' do
      expect(report['satisfiable']).to eq(true)
      report['orders'].each_value do |cells|
        expect(cells.map { |item| item['status'] }).to all(eq('certain'))
      end
    end

    it 'keeps both W changes and the M deletion on the books' do
      expect(cell(report, 'W', 0)['applied']).to eq(true)
      expect(cell(report, 'W', 1)['applied']).to eq(true)
      expect(cell(report, 'M', 0)['applied']).to eq(true)
    end

    it 'pins the first W change to original row A and value 10' do
      target = cell(report, 'W', 0)
      expect(target['target_parts']).to eq(['rows', 0, 'count'])
      expect(target['replaced']).to eq(10)
    end

    it 'records that M actually replaced A carrying count 11' do
      target = cell(report, 'M', 0)
      expect(target['target_parts']).to eq(['rows', 0])
      expect(target['replaced']).to eq({ 'id' => 'A', 'count' => 11 })
    end

    it 'changes only the literal root key, leaving nested source/id alone' do
      target = cell(report, 'W', 1)
      expect(target['target_parts']).to eq(['source.id'])
      expect(target['replaced']).to eq('open')
      expect(report['witnesses'].first['final_document']['source']).to eq('id' => '备用')
    end

    it 'ships witnesses that replay through native Hashdiff.patch!' do
      report['witnesses'].each do |witness|
        expect(replay(witness, original)).to eq(witness['final_document'])
        expect(witness['applied_prefix_lengths']).to eq('M' => 1, 'W' => 2)
      end
    end
  end

  describe 'when B count is not checked' do
    let(:report) do
      described_class.audit(
        original: original,
        stations: stations,
        prefixes: { 'M' => [0, 1], 'W' => [2, 2] },
        observations: [
          { 'stable_parts' => ['rows', 0], 'state' => 'absent' },
          { 'stable_parts' => ['rows', 2, 'count'], 'state' => 'present', 'value' => 10 },
          { 'parts' => ['source.id'], 'state' => 'present', 'value' => 'closed' },
          { 'parts' => ['source', 'id'], 'state' => 'present', 'value' => '备用' }
        ]
      )
    end

    it 'leaves the first W change uncertain between original rows A and B' do
      target = cell(report, 'W', 0)
      expect(target['status']).to eq('uncertain')
      paths = target['profiles'].map { |profile| profile['target_parts'] }
      expect(paths).to contain_exactly(['rows', 0, 'count'], ['rows', 1, 'count'])
      expect(target['witness_pair'].size).to eq(2)
    end

    it 'offers an M-first witness whose first W change lands on row B' do
      witness = report['witnesses'].find do |item|
        item['applied_order'] == ['M#0', 'W#0', 'W#1']
      end
      expect(witness).not_to be_nil
      event = witness['events'].find { |item| item['step'] == 'W#0' }
      expect(event['target_parts']).to eq(['rows', 1, 'count'])
      expect(event['replaced']).to eq(10)
      expect(replay(witness, original)).to eq(witness['final_document'])
    end

    it 'shows M replacing count 10 or 11 depending on the interleaving' do
      profiles = cell(report, 'M', 0)['profiles']
      expect(profiles.map { |profile| profile['replaced']['count'] }).to contain_exactly(10, 11)
    end
  end

  describe 'when only B and C counts are checked' do
    let(:report) do
      described_class.audit(
        original: original,
        stations: stations,
        prefixes: { 'M' => [0, 1], 'W' => [0, 2] },
        observations: [
          { 'stable_parts' => ['rows', 1, 'count'], 'state' => 'present', 'value' => 10 },
          { 'stable_parts' => ['rows', 2, 'count'], 'state' => 'present', 'value' => 10 }
        ]
      )
    end

    it 'includes a witness in which the first W change never landed' do
      witness = report['witnesses'].find { |item| item['applied_order'] == ['W#0'] }
      expect(witness).not_to be_nil
      target = cell(report, 'W', 0)
      expect(target['profiles'].map { |profile| profile['applied'] }).to include(false)
    end

    it 'marks never-applied orders without target or replaced value' do
      profile = cell(report, 'W', 0)['profiles'].find { |item| item['applied'] == false }
      expect(profile['target_parts']).to be_nil
      expect(profile['replaced']).to be_nil
    end
  end

  describe 'observation states' do
    it 'distinguishes an absent field from an empty value' do
      report = described_class.audit(
        original: { 'a' => nil, 'b' => '' },
        stations: { 'S' => [['-', 'a', nil]] },
        prefixes: { 'S' => [0, 1] },
        observations: [
          { 'parts' => ['a'], 'state' => 'absent' },
          { 'parts' => ['b'], 'state' => 'present', 'value' => '' }
        ]
      )
      expect(report['satisfiable']).to eq(true)
      expect(cell(report, 'S', 0)['status']).to eq('certain')
      expect(cell(report, 'S', 0)['applied']).to eq(true)
      expect(cell(report, 'S', 0)['replaced']).to be_nil
    end

    it 'ignores cells explicitly marked unknown' do
      report = described_class.audit(
        original: { 'a' => 1 },
        stations: { 'S' => [['~', 'a', 1, 2]] },
        prefixes: { 'S' => [0, 1] },
        observations: [{ 'parts' => ['a'], 'state' => 'unknown' }]
      )
      expect(cell(report, 'S', 0)['status']).to eq('uncertain')
    end
  end

  describe 'native patch semantics' do
    it 'does not validate the old value reported by a station' do
      report = described_class.audit(
        original: { 'a' => 2 },
        stations: { 'S' => [['~', 'a', 99, 3]] },
        prefixes: { 'S' => [1, 1] },
        observations: [{ 'parts' => ['a'], 'state' => 'present', 'value' => 3 }]
      )
      expect(cell(report, 'S', 0)['applied']).to eq(true)
      expect(cell(report, 'S', 0)['replaced']).to eq(2)
    end

    it 'accepts string and typed-array paths as the same addressing' do
      string_report = described_class.audit(
        original: { 'a' => { 'b' => 1 } },
        stations: { 'S' => [['~', 'a.b', 1, 2]] },
        prefixes: { 'S' => [1, 1] },
        observations: [{ 'parts' => ['a', 'b'], 'state' => 'present', 'value' => 2 }]
      )
      array_report = described_class.audit(
        original: { 'a' => { 'b' => 1 } },
        stations: { 'S' => [['~', ['a', 'b'], 1, 2]] },
        prefixes: { 'S' => [1, 1] },
        observations: [{ 'parts' => ['a', 'b'], 'state' => 'present', 'value' => 2 }]
      )
      expect(string_report['witnesses'].first['final_document'])
        .to eq(array_report['witnesses'].first['final_document'])
    end

    it 'marks additions to previously missing cells with @added' do
      report = described_class.audit(
        original: { 'a' => 1 },
        stations: { 'S' => [['+', 'b', 7]] },
        prefixes: { 'S' => [1, 1] },
        observations: [{ 'parts' => ['b'], 'state' => 'present', 'value' => 7 }]
      )
      expect(cell(report, 'S', 0)['replaced']).to eq('@added')
    end

    it 'keeps station prefixes ordered and atomic' do
      report = described_class.audit(
        original: { 'rows' => [{ 'v' => 0 }] },
        stations: {
          'S' => [
            ['+', 'rows[1]', { 'v' => 1 }],
            ['~', 'rows[1].v', 1, 2]
          ]
        },
        prefixes: { 'S' => [0, 2] },
        observations: []
      )
      orders = report['witnesses'].map { |witness| witness['applied_order'] }
      expect(orders).to include(['S#0', 'S#1'])
      expect(orders.any? { |order| order == ['S#1'] }).to eq(false)
    end
  end

  describe 'unsatisfiable constraints' do
    it 'names the observation and prefix range that jointly block every interleave' do
      report = described_class.audit(
        original: { 'a' => 1 },
        stations: { 'S' => [['~', 'a', 1, 2]] },
        prefixes: { 'S' => [1, 1] },
        observations: [{ 'parts' => ['a'], 'state' => 'present', 'value' => 1 }]
      )
      expect(report['satisfiable']).to eq(false)
      kinds = report['unsatisfiable']['blocking_constraints'].map { |item| item['kind'] }
      expect(kinds).to contain_exactly('observation', 'prefix')
    end

    it 'reports no solution when a required change cannot apply' do
      report = described_class.audit(
        original: { 'a' => 1 },
        stations: { 'S' => [['~', 'missing.x', 1, 2]] },
        prefixes: { 'S' => [1, 1] },
        observations: []
      )
      expect(report['satisfiable']).to eq(false)
    end
  end

  describe 'bounded local inventory' do
    it 'handles fourteen orders without enumerating final-state diffs' do
      rows = (0...7).map { |index| { 'id' => index, 'count' => 0 } }
      stations = (0...7).each_with_object({}) do |index, result|
        result["S#{index}"] = [
          ['~', "rows[#{index}].count", 0, index + 1],
          ['~', "rows[#{index}].id", index, index + 100]
        ]
      end
      started = Time.now
      report = described_class.audit(
        original: { 'rows' => rows },
        stations: stations,
        prefixes: {},
        observations: []
      )
      expect(Time.now - started).to be < 30
      total = report['orders'].values.sum(&:size)
      expect(total).to eq(14)
      report['witnesses'].each do |witness|
        expect(replay(witness, 'rows' => rows)).to eq(witness['final_document'])
      end
    end
  end
end
