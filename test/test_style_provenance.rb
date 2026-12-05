require 'minitest/autorun'
require 'roo-xls'

class StyleProvenanceTest < Minitest::Test
  FIXTURE = File.join(File.dirname(__FILE__), 'files', 'style_provenance.xml')

  def setup
    @book = Roo::Excel2003XML.new(FIXTURE)
    @book.default_sheet = @book.sheets.first
    @changes = Roo::Excel2003XML::StyleProvenance
  end

  def test_cell_row_column_and_default_selection
    assert_equal 'Default', audit(2, 1)[:style_id]
    assert_equal 'C', audit(2, 2)[:style_id]
    assert_equal 'C', audit(2, 3)[:style_id]
    assert_equal 'P', audit(3, 1)[:style_id]
    assert_equal 'C', audit(3, 2)[:style_id]
    assert_equal 'P', audit(3, 3)[:style_id]
    assert_equal false, @book.font(2, 2).bold?
    assert_equal false, @book.font(3, 2).bold?
    assert_equal true, @book.font(3, 3).bold?
  end

  def test_explicit_zero_overrides_parent_and_missing_font_uses_parent
    assert_equal false, audit(2, 2)[:marks][:bold][:effective]
    assert_equal 'Explicit', audit(2, 2)[:marks][:bold][:source]
    assert_equal 'C', audit(2, 2)[:marks][:bold][:style_id]

    @book.style_apply([@changes.new_style('C_inherit', parent: 'P'),
                       @changes.set_cell_style(3, 2, 'C_inherit')])
    marks = audit(3, 2)[:marks]
    assert_equal 'C_inherit', audit(3, 2)[:style_id]
    assert_equal true, marks[:bold][:effective]
    assert_equal 'Parent', marks[:bold][:source]
  end

  def test_merge_only_reports_anchor_evidence
    assert_equal true, audit(3, 5)[:covered]
    assert_equal [3, 4], audit(3, 5)[:evidence_cell]
    assert_equal 'P', audit(3, 5)[:style_id]
    assert_equal true, audit(3, 5)[:marks][:bold][:effective]
    assert_equal [], @book.style_registration('Recipients', 3, 5)
  end

  def test_impact_preview_changes_parent_and_preserves_explicit_child
    change = @changes.set_mark('P', 'Italic', '1')
    impact = @book.style_impact(2, 1, 3, 5, [change])
    by_cell = impact.map { |entry| [[entry[:row], entry[:column]], entry] }.to_h

    assert_equal false, by_cell[[2, 1]][:affected]
    assert_equal true, by_cell[[2, 2]][:affected]
    assert_equal true, by_cell[[2, 3]][:affected]
    assert_equal true, by_cell[[3, 2]][:affected]

    assert_equal false, by_cell[[2, 2]][:before]['Italic'][:effective]
    assert_equal true, by_cell[[2, 2]][:after]['Italic'][:effective]
    assert_equal 'Parent', by_cell[[2, 2]][:after]['Italic'][:source]
    assert_equal false, by_cell[[2, 1]][:after]['Italic'][:effective]
    assert_equal true, by_cell[[3, 5]][:after]['Italic'][:effective]
  end

  def test_contrast_child_with_explicit_italic_zero_keeps_signature
    @book.style_apply([@changes.set_mark('P', 'Italic', '1'),
                       @changes.set_mark('C', 'Italic', '0')])
    assert_equal false, audit(2, 3)[:marks][:italic][:effective]
    assert_equal 'Explicit', audit(2, 3)[:marks][:italic][:source]
    assert_equal false, audit(3, 2)[:marks][:italic][:effective]
  end

  def test_version_history_reads_pre_change_values
    @book.style_apply([@changes.set_mark('P', 'Italic', '1')], nil, 'apply P italic')
    assert_equal 2, @book.style_versions.length
    assert_equal false, @book.style_at_version(0, 2, 3)[:marks][:italic][:effective]
    assert_equal 'Parent', @book.style_at_version(0, 2, 3)[:marks][:italic][:source]
    assert_equal true, @book.style_at_version(1, 2, 3)[:marks][:italic][:effective]
    assert_equal 'Parent', @book.style_at_version(1, 2, 3)[:marks][:italic][:source]
    assert_equal true, @book.style_at_version(1, 3, 2)[:marks][:italic][:effective]
  end

  def test_delivery_plan_chooses_third_proposal
    confirmations = {
      c2: { cells: [[2, 3]], mark: 'Italic', expect: true },
      b2: { cells: [[2, 2]], mark: 'Italic', expect: true },
      b3: { cells: [[3, 2]], mark: 'Italic', expect: false }
    }
    only_p = [@changes.set_mark('P', 'Italic', '1')]
    add_c_zero = only_p + [@changes.set_mark('C', 'Italic', '0')]
    new_b3 = only_p + [@changes.new_style('B_keep', parent: 'P', marks: { Italic: '0' }),
                       @changes.set_cell_style(3, 2, 'B_keep')]
    result = @book.style_delivery_plan(confirmations, [only_p, add_c_zero, new_b3])

    assert_equal 2, result[:selected]
    assert_equal true, result[:met]
    assert_equal [true, true, true], result[:plan][:confirmations].values.map { |value| value[:met] }
    assert_equal false, result[:plans][0][:met]
    assert_equal false, result[:plans][1][:met]
  end

  def test_patch_only_touches_required_declarations
    changes = [@changes.set_mark('P', 'Italic', '1'),
               @changes.new_style('B_keep', parent: 'P', marks: { Italic: '0' }),
               @changes.set_cell_style(3, 2, 'B_keep')]
    patch = @book.style_patch(changes)
    assert_equal [{ style_id: 'P', attribute: 'Italic', value: '1' }], patch[:styles]
    assert_equal [{ row: 3, column: 2, style_id: 'B_keep' }], patch[:cells]
    assert_equal [{ style_id: 'B_keep', parent: 'P', marks: { 'Italic' => '0' } }], patch[:new_styles]
  end

  def test_empty_b3_stays_an_explicit_cell_after_apply
    @book.style_apply([@changes.set_mark('P', 'Italic', '1'),
                       @changes.new_style('B_keep', parent: 'P', marks: { Italic: '0' }),
                       @changes.set_cell_style(3, 2, 'B_keep')])
    registration = @book.style_registration('Recipients', 3, 2).first
    assert_equal false, registration.has_data
    assert_equal 'B_keep', registration.style_id
    assert_equal :cell, registration.kind
  end

  private

  def audit(row, col)
    @book.style_audit(row, col)
  end
end
