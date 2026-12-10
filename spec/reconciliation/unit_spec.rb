# frozen_string_literal: true

require './spec/spec_helper'
require 'tmpdir'
require 'fileutils'

RSpec.describe Creek::Reconciliation::CellRef do
  it 'splits and normalizes A1-style references' do
    expect(described_class.split('b12')).to eq(['B', 12])
    expect(described_class.normalize('a7')).to eq('A7')
    expect(described_class.split('X99')).to eq(['X', 99])
  end

  it 'converts column letters and indexes beyond Z' do
    expect(described_class.letters_to_index('A')).to eq(1)
    expect(described_class.letters_to_index('Z')).to eq(26)
    expect(described_class.letters_to_index('AA')).to eq(27)
    expect(described_class.index_to_letters(27)).to eq('AA')
    expect(described_class.index_to_letters(52)).to eq('AZ')
    expect(described_class.index_to_letters(53)).to eq('BA')
  end
end

RSpec.describe Creek::Reconciliation::Dictionary do
  it 'normalizes Chinese and English headers to canonical keys' do
    expect(described_class.canonical_key('工作表永久编号')).to eq(:permanent_id)
    expect(described_class.canonical_key('应保留原件编号')).to eq(:retain_order_no)
    expect(described_class.canonical_key('撤销工作表永久编号')).to eq(:revoke_permanent_id)
    expect(described_class.canonical_key('sheetId')).to eq(:permanent_id)
  end

  it 'canonicalizes field labels including the 1462 coincidence fields' do
    expect(described_class.canonical_field('盘点日期')).to eq(:date)
    expect(described_class.canonical_field('箱数')).to eq(:cartons)
    expect(described_class.canonical_field('普通箱数')).to eq(:cartons)
    expect(described_class.canonical_field('格式留痕')).to eq(:format_trace)
  end

  it 'recognizes 甲/乙 book scopes' do
    expect(described_class.book_role('甲册')).to eq(:jia)
    expect(described_class.book_role('乙')).to eq(:yi)
    expect(described_class.book_role('1904')).to eq(:yi)
    expect(described_class.book_role('1900')).to eq(:jia)
    expect(described_class.book_role('')).to be_nil
  end
end

RSpec.describe Creek::Reconciliation::Table do
  around do |example|
    Dir.mktmpdir do |dir|
      @dir = dir
      example.run
    end
  end

  it 'parses quoted CSV with commas, doubled quotes, BOM and CRLF' do
    path = File.join(@dir, 'register.csv')
    File.write(path, "﻿永久编号,原单号,备注\r\n1,ORD-1,\"含,逗号\"\r\n2,ORD-2,\"引号\"\"转义\"\r\n", encoding: 'UTF-8')
    table = described_class.load(path)
    expect(table.headers).to eq(['永久编号', '原单号', '备注'])
    expect(table.rows.size).to eq(2)
    expect(table.rows.first['备注']).to eq('含,逗号')
    expect(table.rows.last['备注']).to eq('引号"转义')
  end

  it 'loads JSON arrays' do
    path = File.join(@dir, 'items.json')
    File.write(path, JSON.generate([{ '原单号' => 'ORD-9', '箱数' => '0' }]))
    table = described_class.load(path)
    expect(table.rows.first['原单号']).to eq('ORD-9')
  end
end

RSpec.describe Creek::Reconciliation::XlsxWriter do
  around do |example|
    Dir.mktmpdir do |dir|
      @path = File.join(dir, 'roundtrip.xlsx')
      example.run
    end
  end

  it 'writes explicit zero integers and date-format cells that Creek reopens without blanks' do
    writer = described_class.new(@path)
    sheet = writer.add_sheet('接收台')
    sheet.add_row([
      described_class.cell('原单号', :header),
      described_class.cell('箱数', :header),
      described_class.cell('日期', :header)
    ])
    sheet.add_row(['YD-1', described_class.cell(0, :integer), described_class.cell(Date.new(1904, 1, 1), :date)])
    sheet.add_row(['YD-2', described_class.cell(1462, :integer), described_class.cell(Date.new(2025, 3, 1), :date)])
    writer.write

    book = Creek::Book.new(@path)
    expect(book.sheets.map(&:name)).to eq(['接收台'])
    rows = book.sheets.first.rows.to_a
    hero = rows[1]
    expect(hero['B2']).to eq(0)
    expect(hero['B2'].class).to eq(Integer)
    expect(hero['C2']).to eq(Date.new(1904, 1, 1))
    second = rows[2]
    expect(second['B3']).to eq(1462)
    expect(second['C3']).to eq(Date.new(2025, 3, 1))
    expect(hero['A2']).to eq('YD-1')
    book.close
  end
end
