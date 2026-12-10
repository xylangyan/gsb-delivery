# frozen_string_literal: true

require 'stringio'

# Builds a minimal dBase III DBF in memory with two logical gates:
# ITEM (C,6), GATE1 (L,1), GATE2 (L,1), UNITS (N,5). Logical bytes are kept
# exactly as given, including a space for a blank conclusion.
module AuditDbfHelper
  COLUMNS = [
    ['ITEM', 'C', 6],
    ['GATE1', 'L', 1],
    ['GATE2', 'L', 1],
    ['UNITS', 'N', 5]
  ].freeze

  module_function

  # @param rows [Array<Array(String, String, String, Integer)>]
  # @param deleted [Array<Integer>] row indexes marked with the 0x2A flag
  def build(rows, deleted: [])
    record_length = 1 + COLUMNS.sum { |_, _, length| length }
    header_length = 33 + (COLUMNS.size * 32)
    header = +"\x03".b
    header << [126, 1, 1].pack('CCC')
    header << [rows.size].pack('V')
    header << [header_length, record_length].pack('v2')
    header << "\x00".b * 20
    COLUMNS.each do |name, type, length|
      descriptor = name.ljust(11, "\x00").b
      descriptor << type
      descriptor << "\x00".b * 4
      descriptor << [length, 0].pack('CC')
      descriptor << "\x00".b * 14
      header << descriptor
    end
    header << "\x0D".b

    body = +''
    rows.each_with_index do |(item, gate1, gate2, units), index|
      body << (deleted.include?(index) ? "\x2A".b : ' '.b)
      body << item.ljust(6, ' ').b
      body << gate1.b
      body << gate2.b
      body << units.to_s.rjust(5, '0').b
    end
    DBF::Table.new(StringIO.new(header + body))
  end
end
