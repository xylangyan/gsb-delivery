# frozen_string_literal: true

require './spec/spec_helper'
require_relative '../support/gsb_scenario'
require 'tmpdir'
require 'fileutils'
require 'json'
require 'stringio'

RSpec.describe 'GSB1109-PERSONAL-62448 库存盘点两版差异核对卷' do
  let(:work_dir) { Dir.mktmpdir('gsb62448-') }
  let(:scenario) { GsbScenario.build(work_dir) }
  let(:job) { Creek::Reconciliation::Job.load(scenario[:job]) }
  let(:volume) { Creek::Reconciliation::Reconciler.new(job).run }

  after do
    FileUtils.rm_rf(work_dir)
  end

  def finding(round, record_id)
    round.findings.find { |finding| finding.record_id == record_id }
  end

  describe 'Creek 身份与日期系统' do
    it '读取 OOXML sheetId 作为工作表永久编号（修复小写 sheetid 取空）' do
      jia = Creek::Book.new(scenario[:jia])
      yi = Creek::Book.new(scenario[:yi])
      expect(jia.sheets.map(&:sheetid)).to eq(['1'])
      expect(yi.sheets.map(&:sheetid)).to eq(%w[2 3 4])
      expect(jia.sheets.first.sheetfile).to eq('worksheets/sheet1.xml')
      jia.close
      yi.close
    end

    it 'Creek 自身按各册 date1904 把 1462/14(1900) 与 0/14(1904) 解析为同一天' do
      jia = Creek::Book.new(scenario[:jia])
      yi = Creek::Book.new(scenario[:yi])
      expect(jia.base_date).to eq(Date.new(1899, 12, 30))
      expect(yi.base_date).to eq(Date.new(1904, 1, 1))

      jia_hero = jia.sheets.first.rows.find { |row| row['A2'] == 'YD-2026-001' }
      yi_main = yi.sheets.find { |sheet| sheet.sheetid == '2' }
      yi_hero = yi_main.rows.find { |row| row['A2'] == 'YD-2026-001' }

      expect(jia_hero['B2']).to eq(Date.new(1904, 1, 1))
      expect(yi_hero['C2']).to eq(Date.new(1904, 1, 1))
      jia.close
      yi.close
    end
  end

  describe '发件登记' do
    it '同一永久编号下原单号唯一' do
      register = Creek::Reconciliation::DispatchRegister.load(scenario[:register])
      expect(register.uniqueness_violations).to eq([])
      expect(register.entries_for_order('YD-2026-001').map(&:permanent_id)).to contain_exactly('1', '2', '3')
    end
  end

  describe '第一次出件' do
    let(:first_round) { volume.rounds.first }

    it 'BD-001：跨 1900/1904 系统的同一天判未改，并保留重复页第二地址' do
      finding = finding(first_round, 'BD-001')
      expect(finding.status).to eq(:unchanged)
      expect(finding.comparison_kind).to eq(:date_system_identity)

      jia = finding.jia_evidence
      yi_main = finding.yi_evidences.find { |evidence| evidence.permanent_id == '2' }
      yi_dup = finding.yi_evidences.find { |evidence| evidence.permanent_id == '3' }

      expect(jia).to have_attributes(raw_value: '1462', date_system: 1900, num_fmt_id: 14, cell: 'B2')
      expect(yi_main).to have_attributes(raw_value: '0', date_system: 1904, num_fmt_id: 14, cell: 'C2')
      expect(jia.date_value).to eq(Date.new(1904, 1, 1))
      expect(yi_main.date_value).to eq(Date.new(1904, 1, 1))
      expect(yi_dup.cell).to eq('B2')

      expect(finding.summary).to include('1462')
      expect(finding.summary).to include('1904-01-01')
      expect(finding.notes.any? { |note| note.include?('3/B2') }).to be true
    end

    it 'BD-002：普通箱数 1462 对显式零 0 是真实数量更正，但因重复页冲突暂缓并列出两处' do
      finding = finding(first_round, 'BD-002')
      expect(finding.status).to eq(:hold_duplicate)
      expect(finding.comparison_kind).to eq(:duplicate_order_conflict)
      expect(finding.yi_locations.size).to eq(2)

      jia = finding.jia_evidence
      expect(jia).to have_attributes(cell: 'C2', raw_value: '1462', value_kind: :number)
      expect(jia.value).to eq(1462)

      locations = finding.yi_locations.map { |location| location.evidence }
      main = locations.find { |evidence| evidence.permanent_id == '2' }
      duplicate = locations.find { |evidence| evidence.permanent_id == '3' }
      expect(main).to have_attributes(cell: 'B2', raw_value: '0', value_kind: :number, zero_value: true)
      expect(main.value).to eq(0)
      expect(duplicate).to have_attributes(cell: 'C2', raw_value: '99', value_kind: :number)
      expect(finding.summary).to include('2!B2=0')
      expect(finding.summary).to include('3!C2=99')
    end

    it 'BD-003/BD-004：两处真的没有来件值，保留甲册证据并登记缺失格位' do
      bd003 = finding(first_round, 'BD-003')
      bd004 = finding(first_round, 'BD-004')

      expect(bd003.status).to eq(:missing_incoming)
      expect(bd003.jia_evidence).to have_attributes(cell: 'B3', raw_value: '45658', value_kind: :date)
      missing_date = bd003.yi_evidences.first
      expect(missing_date).to have_attributes(permanent_id: '2', cell: 'C3', value_kind: :missing, exists: false)

      expect(bd004.status).to eq(:missing_incoming)
      expect(bd004.jia_evidence).to have_attributes(cell: 'C4', raw_value: '24', value_kind: :number)
      missing_cartons = bd004.yi_evidences.first
      expect(missing_cartons).to have_attributes(permanent_id: '2', cell: 'B4', value_kind: :missing, exists: false)
    end

    it 'BD-005：空格仅留非默认格式，记录格式变动但不产生虚构日期' do
      finding = finding(first_round, 'BD-005')
      expect(finding.status).to eq(:format_only)
      expect(finding.comparison_kind).to eq(:format_change_on_empty)

      yi = finding.yi_evidences.first
      expect(yi).to have_attributes(cell: 'F5', value_kind: :empty, value: nil, num_fmt_id: 164)
      expect(yi.format_code).to include('年')
      expect(yi.style_kind).to eq(:date_time)
      expect(finding.summary).to include('格式')
      expect(finding.notes.any? { |note| note.include?('不虚构日期') }).to be true
    end

    it 'BD-006：已登记但部件不可访问且未撤销的表继续待核' do
      finding = finding(first_round, 'BD-006')
      expect(finding.status).to eq(:pending_inaccessible)
      evidence = finding.yi_evidences.first
      expect(evidence).to have_attributes(
        permanent_id: '4', cell: 'B2', value_kind: :inaccessible, readable: false,
        sheet_name: '待核附表', sheet_part: 'worksheets/sheet4.xml'
      )
    end

    it 'BD-007/BD-008：同日与同数量对照行正常发布为未改' do
      expect(finding(first_round, 'BD-007').status).to eq(:unchanged)
      expect(finding(first_round, 'BD-007').jia_evidence.date_value).to eq(Date.new(2025, 3, 1))
      expect(finding(first_round, 'BD-007').yi_evidences.first.date_value).to eq(Date.new(2025, 3, 1))
      expect(finding(first_round, 'BD-008').status).to eq(:unchanged)
      expect(finding(first_round, 'BD-008').jia_evidence.value).to eq(30)
      expect(finding(first_round, 'BD-008').yi_evidences.first.value).to eq(30)
    end

    it '范围报告给出本轮实际核对范围与全部未确认格位' do
      scope = first_round.scope
      totals = scope[:totals]
      expect(totals[:change_items]).to eq(8)
      expect(totals[:registered_sheets]).to eq(4)
      expect(totals[:accessible_sheets]).to eq(3)
      expect(totals[:inaccessible_sheets]).to eq(1)
      expect(totals[:style_only_cells]).to eq(1)

      states = scope[:registered_sheets].to_h { |sheet| [sheet[:permanent_id], sheet[:state]] }
      expect(states).to eq(
        '1' => :scanned,
        '2' => :scanned,
        '3' => :scanned,
        '4' => :inaccessible_part
      )

      positions = scope[:unconfirmed_positions].map { |position| [position[:record_id], position[:cell]] }
      expect(positions).to contain_exactly(
        ['BD-002', 'B2'], ['BD-002', 'C2'],
        ['BD-003', 'C3'], ['BD-004', 'B4'], ['BD-006', 'B2']
      )
    end
  end

  describe '修订卷（签收撤销 + 补证）' do
    let(:first_round) { volume.rounds.first }
    let(:revision_round) { volume.rounds.last }

    it '签收记录解析出撤销编号、保留单号与可读格' do
      signoff = Creek::Reconciliation::SignoffBook.load([scenario[:signoffs]])
      expect(signoff.revoked_permanent_ids).to eq(['3'])
      retain = signoff.retain_directives.first
      expect(retain.order_no).to eq('YD-2026-001')
      expect(retain.retain_permanent_id).to eq('2')
      expect(signoff.evidence_cells.map { |record| [record.permanent_id, record.cell, record.value] })
        .to include(['2', 'B2', '0'], ['2', 'C2', '0'])
    end

    it 'BD-002 仅因撤销重复页与补证而解除暂缓，发布真实更正 1462→0' do
      revised = finding(revision_round, 'BD-002')
      expect(revised.status).to eq(:corrected)
      expect(revised.changed_vs_first).to be true

      active = revised.yi_locations.reject(&:revoked)
      expect(active.size).to eq(1)
      expect(active.first.evidence.permanent_id).to eq('2')
      expect(active.first.evidence.value).to eq(0)

      revoked = revised.yi_locations.select(&:revoked)
      expect(revoked.size).to eq(1)
      expect(revoked.first.evidence.permanent_id).to eq('3')
      expect(revised.revision_actions.map { |action| action[:type] }).to include(:revoke_sheet_occurrence)
    end

    it 'BD-001 结论仍未改，但修订卷保留被撤销的重复位置证据' do
      revised = finding(revision_round, 'BD-001')
      expect(revised.status).to eq(:unchanged)
      expect(revised.yi_locations.size).to eq(2)
      expect(revised.yi_locations.any? { |location| location.revoked && location.evidence.permanent_id == '3' }).to be true
      expect(revised.revision_touched).to be true
    end

    it '其他记录结论与第一次出件完全一致，待核表继续待核' do
      %w[BD-003 BD-004 BD-005 BD-006 BD-007 BD-008].each do |record_id|
        expect(finding(revision_round, record_id).status)
          .to eq(finding(first_round, record_id).status)
      end

      remaining = revision_round.scope[:unconfirmed_positions].map { |position| [position[:record_id], position[:cell]] }
      expect(remaining).to contain_exactly(['BD-003', 'C3'], ['BD-004', 'B4'], ['BD-006', 'B2'])
      expect(revision_round.scope[:registered_sheets].find { |sheet| sheet[:permanent_id] == '4' }[:state])
        .to eq(:inaccessible_part)
    end

    it '修订差异只包含真正受撤销/补证影响的 BD-001 与 BD-002' do
      diff_ids = volume.revision_diff.map { |diff| diff[:record_id] }.sort
      expect(diff_ids).to eq(%w[BD-001 BD-002])

      bd002 = volume.revision_diff.find { |diff| diff[:record_id] == 'BD-002' }
      expect(bd002[:status_changed]).to be true
      expect(bd002[:first_status]).to eq(:hold_duplicate)
      expect(bd002[:revision_status]).to eq(:corrected)

      bd001 = volume.revision_diff.find { |diff| diff[:record_id] == 'BD-001' }
      expect(bd001[:status_changed]).to be false
      expect(bd001[:evidence_changed]).to be true
    end

    it '第一次出件快照不被修订改写' do
      expect(finding(first_round, 'BD-002').status).to eq(:hold_duplicate)
      expect(finding(first_round, 'BD-002').changed_vs_first).to be false
    end
  end

  describe '核对卷产物' do
    before do
      volume.write_json(job.json_path)
      volume.write_xlsx(job.out_path)
    end

    it '写出含两轮完整数据的 JSON 侧车' do
      data = JSON.parse(File.read(job.json_path))
      expect(data['tool']).to eq('creek-reconciliation')
      expect(data['rounds'].size).to eq(2)
      expect(data['revision_diff'].size).to eq(2)
      expect(data['rounds'][0]['findings'].size).to eq(8)
    end

    it '写出 Creek 可重开的 XLSX，且零与日期重开不空白' do
      expect(File.file?(job.out_path)).to be true
      book = Creek::Book.new(job.out_path)
      expect(book.sheets.map(&:name)).to eq(%w[
        说明 第一次出件 修订卷 逐项证据 重复与暂缓 未确认格位
        核对范围 范围汇总 修订影响 签收撤销
      ])

      revision = book.sheets.find { |sheet| sheet.name == '修订卷' }
      rows = revision.rows.to_a
      columns = rows.first.each_with_object({}) do |(ref, value), map|
        map[value] = ref[/[A-Z]+/] if value
      end
      id_column = columns['记录ID']
      jia_value_column = columns['甲·核对值']
      yi_value_column = columns['乙·核对值']
      status_column = columns['结论']

      bd001_row = rows.each_with_index.find { |row, index| row["#{id_column}#{index + 1}"] == 'BD-001' }
      bd002_entry = rows.each_with_index.find { |row, index| row["#{id_column}#{index + 1}"] == 'BD-002' }
      bd002_row = bd002_entry.first
      bd002_row_number = bd002_entry.last + 1
      bd001_row_number = rows.index(bd001_row.first) + 1

      expect(bd001_row.first["#{jia_value_column}#{bd001_row_number}"]).to eq(Date.new(1904, 1, 1))
      expect(bd001_row.first["#{yi_value_column}#{bd001_row_number}"]).to eq(Date.new(1904, 1, 1))

      expect(bd002_row["#{jia_value_column}#{bd002_row_number}"]).to eq(1462)
      expect(bd002_row["#{yi_value_column}#{bd002_row_number}"]).to eq(0)
      expect(bd002_row["#{status_column}#{bd002_row_number}"]).to eq('真实更正')

      first_issue = book.sheets.find { |sheet| sheet.name == '第一次出件' }
      v1_rows = first_issue.rows.to_a
      v1_columns = v1_rows.first.each_with_object({}) do |(ref, value), map|
        map[value] = ref[/[A-Z]+/] if value
      end
      v1_id = v1_columns['记录ID']
      v1_status = v1_columns['结论']
      v1_bd002 = v1_rows.each_with_index.find { |row, index| row["#{v1_id}#{index + 1}"] == 'BD-002' }
      expect(v1_bd002.first["#{v1_status}#{v1_bd002.last + 1}"]).to include('暂缓')

      ledger = book.sheets.find { |sheet| sheet.name == '逐项证据' }
      ledger_rows = ledger.rows.to_a
      ledger_columns = ledger_rows.first.each_with_object({}) do |(ref, value), map|
        map[value] = ref[/[A-Z]+/] if value
      end
      revoked_column = ledger_columns['已撤销']
      revoked_count = ledger_rows.drop(1).each_with_index.count do |row, index|
        row["#{revoked_column}#{index + 2}"] == '是'
      end
      expect(revoked_count).to eq(2)

      book.close
    end

    it 'CLI 可按 JOB.json 一键生成核对卷' do
      output = +''
      original_stdout = $stdout
      $stdout = StringIO.new(output)
      begin
        result = Creek::Reconciliation::CLI.new(['run', '--job', scenario[:job]]).run
      ensure
        $stdout = original_stdout
      end
      expect(result).to eq(0)
      expect(output).to include('核对卷已写出')
      expect(File.file?(scenario[:out])).to be true
    end
  end

  describe 'Job.discover 目录自动识别' do
    it '按中文文件名关键词识别甲/乙册、登记、变动单与签收记录' do
      discovered = Creek::Reconciliation::Job.discover(
        scenario[:data_dir],
        out: File.join(work_dir, 'auto.xlsx'),
        json: File.join(work_dir, 'auto.json')
      )
      expect(File.basename(discovered.jia_path)).to include('甲册')
      expect(File.basename(discovered.yi_path)).to include('乙册')
      expect(File.basename(discovered.register_path)).to include('发件登记')
      expect(discovered.change_paths.map { |path| File.basename(path) }).to include('变动单-第一轮.csv')
      expect(discovered.signoff_paths.map { |path| File.basename(path) }).to include('签收记录-第二轮.csv')
      expect(discovered.revision?).to be true
      expect(discovered.validate!).to be true
    end

    it 'CLI --dir 可直接对数据目录出卷' do
      output = +''
      original_stdout = $stdout
      $stdout = StringIO.new(output)
      begin
        result = Creek::Reconciliation::CLI.new([
          'run', '--dir', scenario[:data_dir],
          '--out', File.join(work_dir, 'dir-volume.xlsx'),
          '--json', File.join(work_dir, 'dir-volume.json')
        ]).run
      ensure
        $stdout = original_stdout
      end
      expect(result).to eq(0)
      expect(File.file?(File.join(work_dir, 'dir-volume.xlsx'))).to be true
      expect(output).to include('真实更正=1')
    end
  end
end
