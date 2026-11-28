require 'minitest/autorun'
require File.expand_path('../../lib/roo-xls', __FILE__)

class TestExcel2003MergeLayout < Minitest::Test
  RECON_FILE = File.join(File.dirname(__FILE__), 'files', 'reconcile_merge.xml')

  def open_book(sheet)
    book = Roo::Excel2003XML.new(RECON_FILE)
    book.default_sheet = sheet
    book
  end

  def test_explicit_e5_pins_header_to_d3_and_amount_to_e4
    book = open_book('ReconE5')
    assert_equal :unique, book.layout_status
    assert_equal 'D3标题', book.cell(3, 'D')
    assert_nil book.cell(3, 'B')
    assert_nil book.cell(3, 'C')
    assert_equal 120.0, book.cell(4, 'E')
    assert_nil book.cell(4, 'D')
    assert_equal 'E5', book.cell(5, 'E')
  end

  def test_e5_formula_origin_resolves_range_and_merge_intersections
    book = open_book('ReconE5')
    meta = book.formula_origin(4, 'E')
    assert_equal '=SUM(R[-1]C[-2]:RC[-1])', meta[:formula]
    assert_equal 'E4', meta[:origin]
    assert_equal ['C3:D4'], meta[:ranges]
    assert_equal(
      [
        { anchor: 'B2', merged_range: 'B2:C3', range: 'C3:D4',
          intersection: 'C3:C3' },
        { anchor: 'D3', merged_range: 'D3:D4', range: 'C3:D4',
          intersection: 'D3:D4' }
      ],
      meta[:intersections]
    )
  end

  def test_explicit_d5_moves_header_to_e3_and_amount_to_d4
    book = open_book('ReconD5')
    assert_equal :unique, book.layout_status
    assert_equal 'E3标题', book.cell(3, 'E')
    assert_nil book.cell(3, 'D')
    assert_equal 120.0, book.cell(4, 'D')
    assert_nil book.cell(4, 'E')
    meta = book.formula_origin(4, 'D')
    assert_equal 'D4', meta[:origin]
    assert_equal ['B3:C4'], meta[:ranges]
    assert_equal(
      [{ anchor: 'B2', merged_range: 'B2:C3', range: 'B3:C4',
         intersection: 'B3:C3' }],
      meta[:intersections]
    )
  end

  def test_without_later_anchor_cached_amount_is_not_assigned
    book = open_book('ReconAmbiguous')
    assert_equal :ambiguous, book.layout_status
    assert_nil book.cell(4, 'D')
    assert_nil book.cell(4, 'E')
    refute book.confirmed?(4, 'D')
    refute book.confirmed?(4, 'E')
    assert book.confirmed?(4, 'C')
  end

  def test_ambiguous_amount_exposes_both_checkable_placements
    book = open_book('ReconAmbiguous')
    amount = book.ambiguous_cells.find { |entry| entry[:formula] }
    refute_nil amount
    coordinates = amount[:alternatives].map { |option| option[:coordinate] }
    assert_equal %w[E4 D4], coordinates
    by_coordinate = amount[:alternatives].to_h { |option| [option[:coordinate], option] }
    assert_equal ['C3:D4'], by_coordinate['E4'][:ranges]
    assert_equal ['B3:C4'], by_coordinate['D4'][:ranges]
    e4_intersections = by_coordinate['E4'][:intersections].map { |i| i[:anchor] }
    assert_equal %w[B2 D3], e4_intersections
    assert_equal ['B2'], by_coordinate['D4'][:intersections].map { |i| i[:anchor] }
  end

  def test_ambiguous_blank_placeholder_lists_both_roles
    book = open_book('ReconAmbiguous')
    blank = book.ambiguous_cells.find { |entry| entry[:content].nil? && entry[:formula].nil? }
    modes = blank[:alternatives].to_h { |option| [option[:coordinate], option] }
    assert_equal :placeholder, modes['B3'][:mode]
    assert_equal :real, modes['D3'][:mode]
  end

  def test_covered_cells_never_return_anchor_values
    book = open_book('ReconE5')
    assert_nil book.cell(2, 'C')
    assert_nil book.cell(3, 'C')
    assert_nil book.cell(4, 'D')
  end

  def test_mixed_placeholder_styles_in_one_sheet
    book = open_book('MixedStyles')
    assert_equal :unique, book.layout_status
    assert_equal 'C2-省略占位写法', book.cell(2, 'C')
    assert_nil book.cell(2, 'A')
    assert_equal 'C3-保留占位写法', book.cell(3, 'C')
    assert_nil book.cell(3, 'B')
    assert_equal 'C4真实空格后', book.cell(4, 'C')
  end

  def test_invalid_sheet_reports_conflicting_declarations_but_other_sheets_read
    broken = open_book('Conflicts')
    assert_equal :invalid, broken.layout_status
    assert(broken.layout_errors.any? { |message| message.include?('A1:B2') })
    assert(broken.layout_errors.any? { |message| message.include?('B1') })

    clean = open_book('CleanSheet')
    assert_equal :unique, clean.layout_status
    assert_equal '无关工作表', clean.cell(1, 1)
  end

  def test_formula_without_cached_data_is_still_traceable
    book = open_book('FormulaNoCache')
    assert_nil book.cell(2, 1)
    assert_equal '=SUM(R[-1]C:R[-1]C[1])', book.formula(2, 1)
    meta = book.formula_origin(2, 1)
    assert_equal ['A1:B1'], meta[:ranges]
    assert_equal [], meta[:intersections]
  end

  def test_reading_order_does_not_change_the_result
    book = open_book('ReconE5')
    book.formula_origin(4, 'E')
    book.cell(5, 'E')
    book.cell(3, 'D')
    assert_equal 120.0, book.cell(4, 'E')
    assert_equal 'D3标题', book.cell(3, 'D')
    assert_equal :unique, book.layout_status
  end

  def test_absolute_and_relative_r1c1_ranges
    book = Roo::Excel2003XML.new(File.join(File.dirname(__FILE__), 'files', 'formula.xml'))
    book.default_sheet = 'Sheet1'
    assert_equal ['A1:A6'], book.formula_origin(7, 1)[:ranges]
    assert_equal ['A1:B6'], book.formula_origin(7, 2)[:ranges]
  end

  def test_merged_block_cannot_cover_another_real_cell
    elements = [
      element(row: 1, ordinal: 1, across: 1, down: 1),
      element(row: 1, ordinal: 2, index: 2)
    ]
    result = Roo::Excel2003XML::GridLayout.resolve(elements)
    assert_equal :invalid, result.status
    assert(result.errors.any? { |message| message.include?('covered') })
  end

  def test_explicit_index_beyond_the_row_stream_is_rejected
    elements = [
      element(row: 1, ordinal: 1),
      element(row: 1, ordinal: 2, index: 1)
    ]
    result = Roo::Excel2003XML::GridLayout.resolve(elements)
    assert_equal :invalid, result.status
    assert(result.errors.any? { |message| message.include?('cell order') })
  end

  def test_blank_cell_has_two_legal_roles_until_pinned
    anchor = element(row: 2, ordinal: 1, index: 2, across: 1, down: 1)
    first = element(row: 3, ordinal: 2)
    blank = element(row: 3, ordinal: 3, blank: true)
    trailing = element(row: 3, ordinal: 4)
    result = Roo::Excel2003XML::GridLayout.resolve([anchor, first, blank, trailing])
    assert_equal :ambiguous, result.status

    placeholder_solution = result.solutions.find { |s| s.placeholder?(blank[:id]) }
    assert_equal 2, placeholder_solution.column_of(blank[:id])
    assert_equal 4, placeholder_solution.column_of(trailing[:id])

    real_solution = result.solutions.find { |s| !s.placeholder?(blank[:id]) }
    assert_equal 4, real_solution.column_of(blank[:id])
    assert_equal 5, real_solution.column_of(trailing[:id])
  end

  private

  def element(overrides)
    @element_counter ||= 0
    @element_counter += 1
    defaults = {
      id: 10_000 + @element_counter,
      row: 1, ordinal: 1, index: nil, across: 0, down: 0,
      blank: false, label: "test cell ##{@element_counter}"
    }
    defaults.merge(overrides)
  end
end
