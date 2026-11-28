# frozen_string_literal: true

require "spec_helper"

describe Roo::Excelx::MappingSwitchAudit do
  let(:workbook) { Roo::Excelx.new("test/files/mapping_switch_audit.xlsx") }
  let(:audit) { described_class.new(workbook) }

  let(:old_mapping) do
    { name: :old, main_mode: :display, blank_kind: :blank, backup_column: "D", backup_mode: :display }
  end
  let(:new_mapping) do
    { name: :new, main_mode: :display, blank_kind: :blank, backup_column: "E", backup_mode: :display }
  end

  let(:candidates) do
    { "North!C3" => %w[7 8], "North!C4" => %w[9 10] }
  end

  let(:rows) do
    [
      { unit: "U1", item: "P", sheet: "North", main: "C2" },
      { unit: "U1", item: "Q", sheet: "North", main: "C3" },
      { unit: "U1", item: "R", sheet: "North", main: "C4" },
      { unit: "U1", item: "S", sheet: "North", main: "C5" },
      { unit: "U1", item: "S", sheet: "South", main: "C2" },
      { unit: "U2", item: "T", sheet: "North", main: "C6" },
      { unit: "U3", item: "V", sheet: "North", main: "C7" },
      { unit: "U3", item: "V", sheet: "South", main: "C3" },
      { unit: "U4", item: "X", sheet: "North", main: "C8" },
      { unit: "U5", item: "Y", sheet: "North", main: "C9" },
      { unit: "U6", item: "W", sheet: "North", main: "C10" },
      { unit: "U7", item: "Z", sheet: "North", main: "C11" },
      { unit: "U8", item: "AA", sheet: "North", main: "C12" },
      { unit: "U8", item: "AB", sheet: "North", main: "C13" }
    ]
  end

  let(:report) do
    audit.audit(rows: rows, old_mapping: old_mapping, new_mapping: new_mapping, candidates: candidates)
  end

  def cells_of(unit_report, completion_key)
    unit_report.to_h[completion_key][:cells].each_with_object({}) do |cell, hash|
      hash[cell[:cell]] = cell
    end
  end

  describe "raw cell facts" do
    it "keeps an uncached formula distinct from a blank cell" do
      fact = audit.send(:fact_for, "North", "C3")
      expect(fact.kind).to eq(:uncached_formula)
      expect(fact.formula).to eq("1+7")
      expect(fact.raw_value).to be_nil

      blank = audit.send(:fact_for, "North", "C5")
      expect(blank.kind).to eq(:blank)
    end

    it "treats a never-written cell as absent" do
      fact = audit.send(:fact_for, "North", "C11")
      expect(fact.kind).to eq(:absent)
    end

    it "reads the cached value of a formula cell" do
      fact = audit.send(:fact_for, "North", "C12")
      expect(fact.kind).to eq(:value)
      expect(fact.formula).to eq("1+1")
      expect(fact.raw_value).to eq("2")
    end

    it "reads an inline string as a value, not a blank" do
      fact = audit.send(:fact_for, "North", "C9")
      expect(fact.kind).to eq(:value)
      expect(fact.cell_type).to eq(:string)
      expect(fact.raw_value).to eq("AB1")
    end
  end

  describe "reading modes" do
    let(:mode_rows) do
      [
        { unit: "M", item: "P", sheet: "North", main: "C2" },
        { unit: "M", item: "Y", sheet: "North", main: "C9" }
      ]
    end

    it "returns raw text and numeric raw strings unchanged" do
      %i[text number_raw].each do |mode|
        mapping = { name: :old, main_mode: mode }
        result = audit.audit(rows: mode_rows, old_mapping: mapping, new_mapping: mapping)
        cells = cells_of(result.for_unit("M"), :old_completion)
        expect(cells["North!C2"][:value]).to eq("7")
        expect(cells["North!C9"][:value]).to eq("AB1")
      end
    end

    it "returns the leading-zero display value in display mode" do
      mapping = { name: :old, main_mode: :display }
      result = audit.audit(rows: mode_rows, old_mapping: mapping, new_mapping: mapping)
      cells = cells_of(result.for_unit("M"), :old_completion)
      expect(cells["North!C2"][:value]).to eq("007")
    end
  end

  describe "the headline P/Q/R/S unit (U1)" do
    let(:unit) { report.for_unit("U1") }

    it "is feasible under each mapping but never simultaneously" do
      expect(unit.feasible_old?).to eq(true)
      expect(unit.feasible_new?).to eq(true)
      expect(unit.simultaneously_feasible?).to eq(false)
    end

    it "renders P as 007 under both mappings" do
      old_cells = cells_of(unit, :old_completion)
      new_cells = cells_of(unit, :new_completion)
      expect(old_cells["North!C2"][:value]).to eq("007")
      expect(new_cells["North!C2"][:value]).to eq("007")
    end

    it "requires Q=008 and R=009 for the old mapping" do
      cells = cells_of(unit, :old_completion)
      expect(cells["North!C3"][:value]).to eq("008")
      expect(cells["North!C4"][:value]).to eq("009")
      expect(unit.old_completions.first.assignment).to eq("North!C3" => "8", "North!C4" => "9")
    end

    it "requires Q=008 and R=010 for the new mapping" do
      cells = cells_of(unit, :new_completion)
      expect(cells["North!C3"][:value]).to eq("008")
      expect(cells["North!C4"][:value]).to eq("010")
      expect(unit.new_completions.first.assignment).to eq("North!C3" => "8", "North!C4" => "10")
    end

    it "never borrows Q's filled backup 010 while its main cell is an uncached formula" do
      cells = cells_of(unit, :old_completion)
      q_cell = cells["North!C3"]
      expect(q_cell[:kind]).to eq(:confirmed)
      expect(q_cell[:source][:ref]).to eq("C3")
      expect(q_cell[:value]).not_to eq("010")
    end

    it "merges the two S alias rows across sheets and keeps them consistent" do
      old_cells = cells_of(unit, :old_completion)
      new_cells = cells_of(unit, :new_completion)
      expect(old_cells["North!C5"][:value]).to eq("010")
      expect(old_cells["South!C2"][:value]).to eq("010")
      expect(new_cells["North!C5"][:value]).to eq("009")
      expect(new_cells["South!C2"][:value]).to eq("009")
    end

    it "uses the old backup column D and the new backup column E for S" do
      old_cells = cells_of(unit, :old_completion)
      new_cells = cells_of(unit, :new_completion)
      expect(old_cells["North!C5"][:source][:ref]).to eq("D5")
      expect(new_cells["North!C5"][:source][:ref]).to eq("E5")
    end

    it "explains that no shared completion exists because R has no shared raw" do
      incompatibility = unit.incompatibility.each_with_object({}) do |entry, hash|
        hash[entry[:cell]] = entry
      end
      expect(incompatibility["North!C3"][:shared_raws]).to eq(["8"])
      expect(incompatibility["North!C4"][:old_requires]).to eq(["009"])
      expect(incompatibility["North!C4"][:new_requires]).to eq(["010"])
      expect(incompatibility["North!C4"][:shared_raws]).to eq([])
    end

    it "traces the backup column change and the pending cells it implicates" do
      impact = unit.backup_change_impact.find { |entry| entry[:cell] == "North!C5" }
      expect(impact[:old][:value]).to eq("010")
      expect(impact[:new][:value]).to eq("009")
      expect(impact[:pending_cells]).to eq(%w[North!C3 North!C4])
    end

    it "flags candidate occupation collisions with the items and source cells" do
      new_conflict = unit.conflicts(:new).find { |conflict| conflict[:value] == "009" }
      expect(new_conflict[:kind]).to eq(:occupied)
      expect(new_conflict[:severity]).to eq(:candidate)
      expect(new_conflict[:items]).to eq(%w[U1/R U1/S])
      expect(new_conflict[:sources].map { |source| source[:ref] }).to include("C4", "E5")
    end
  end

  describe "a directly switchable unit (U2)" do
    let(:unit) { report.for_unit("U2") }

    it "is feasible under both mappings and simultaneously" do
      expect(unit.feasible_old?).to eq(true)
      expect(unit.feasible_new?).to eq(true)
      expect(unit.simultaneously_feasible?).to eq(true)
    end

    it "exposes one common cell-by-cell completion" do
      cells = cells_of(unit, :common_completion)
      expect(cells["North!C6"][:old_value]).to eq("008")
      expect(cells["North!C6"][:new_value]).to eq("008")
    end
  end

  describe "an alias conflict across worksheets (U3)" do
    let(:unit) { report.for_unit("U3") }

    it "is infeasible under both mappings and has no common completion" do
      expect(unit.feasible_old?).to eq(false)
      expect(unit.feasible_new?).to eq(false)
      expect(unit.simultaneously_feasible?).to eq(false)
    end

    it "names the item, the colliding values and both source cells" do
      conflict = unit.alias_conflicts(:old).first
      expect(conflict[:item]).to eq("U3/V")
      expect(conflict[:values]).to eq(%w[011 012])
      refs = conflict[:sources].map { |source| "#{source[:sheet]}!#{source[:ref]}" }
      expect(refs).to eq(%w[North!C7 South!C3])
    end
  end

  describe "an uncached formula without candidates (U4)" do
    let(:unit) { report.for_unit("U4") }

    it "stays pending under both mappings" do
      expect(unit.pending_cells).to eq(["North!C8"])
      expect(unit.feasible_old?).to eq(false)
      expect(unit.feasible_new?).to eq(false)
    end

    it "states which conclusions cannot be confirmed" do
      entry = unit.unconfirmed.find { |block| block[:rule] == :old }
      expect(entry[:reason]).to eq("uncached_formula_no_cached_value")
      expect(entry[:unconfirmed_conclusions]).to include("feasible_old", "simultaneously_feasible")
    end

    it "does not borrow an adjacent backup when no candidates are supplied" do
      mapping = { name: :old, main_mode: :display, blank_kind: :blank, backup_column: "D", backup_mode: :display }
      result = audit.audit(
        rows: [{ unit: "Q1", item: "Q", sheet: "North", main: "C3" }],
        old_mapping: mapping,
        new_mapping: mapping,
        candidates: { "North!C4" => %w[9] }
      )
      pending = result.for_unit("Q1").blockers.find { |block| block.cell_key == "North!C3" }
      expect(pending.reason).to eq("uncached_formula_no_cached_value")
      expect(pending.location[:ref]).to eq("C3")
    end
  end

  describe "a string main cell (U5)" do
    let(:unit) { report.for_unit("U5") }

    it "is read directly instead of falling through to a backup" do
      cells = cells_of(unit, :old_completion)
      expect(cells["North!C9"][:kind]).to eq(:fixed)
      expect(cells["North!C9"][:value]).to eq("AB1")
      expect(unit.feasible_old?).to eq(true)
      expect(unit.simultaneously_feasible?).to eq(true)
    end
  end

  describe "blank versus absent main cells" do
    it "uses the new backup for a truly blank cell whose old backup is missing (U6)" do
      unit = report.for_unit("U6")
      expect(unit.feasible_old?).to eq(false)
      expect(unit.feasible_new?).to eq(true)
      cells = cells_of(unit, :new_completion)
      expect(cells["North!C10"][:source][:ref]).to eq("E10")
      expect(cells["North!C10"][:value]).to eq("013")
    end

    it "keeps an absent main cell pending when the mapping only allows blanks (U7)" do
      unit = report.for_unit("U7")
      expect(unit.pending_cells).to eq(["North!C11"])
      expect(unit.blockers.first.reason).to eq("main_cell_absent_mapping_allows_blank")
      expect(unit.feasible_old?).to eq(false)
      expect(unit.feasible_new?).to eq(false)
    end

    it "accepts an absent main cell when the mapping declares blank_kind :absent" do
      absent_mapping = { name: :old, main_mode: :display, blank_kind: :absent, backup_column: "E", backup_mode: :display }
      result = audit.audit(
        rows: [{ unit: "U7", item: "Z", sheet: "North", main: "C11" }],
        old_mapping: absent_mapping,
        new_mapping: absent_mapping
      )
      cells = cells_of(result.for_unit("U7"), :old_completion)
      expect(cells["North!C11"][:value]).to eq("014")
    end
  end

  describe "a cached formula occupying another item's number (U8)" do
    let(:unit) { report.for_unit("U8") }

    it "is infeasible under both mappings" do
      expect(unit.feasible_old?).to eq(false)
      expect(unit.feasible_new?).to eq(false)
      expect(unit.simultaneously_feasible?).to eq(false)
    end

    it "adopts the cached value and reports a hard occupation conflict" do
      conflict = unit.occupation_conflicts(:new).first
      expect(conflict[:severity]).to eq(:hard)
      expect(conflict[:value]).to eq("002")
      expect(conflict[:items]).to eq(%w[U8/AA U8/AB])
      expect(conflict[:sources].map { |source| source[:ref] }).to eq(%w[C12 C13])
    end
  end

  describe "shared completion semantics" do
    it "uses one candidate list for both mappings rather than separate confirmations" do
      unit = report.for_unit("U1")
      old_raws = unit.old_completions.map { |completion| completion.assignment["North!C4"] }
      new_raws = unit.new_completions.map { |completion| completion.assignment["North!C4"] }
      expect(old_raws).to eq(["9"])
      expect(new_raws).to eq(["10"])
      expect(unit.common_completions).to eq([])
    end
  end

  describe "unit filtering" do
    it "audits only the requested units even when more rows are supplied" do
      result = audit.audit(
        rows: rows,
        old_mapping: old_mapping,
        new_mapping: new_mapping,
        candidates: candidates,
        units: %w[U2 U4]
      )
      expect(result.unit_reports.map(&:unit)).to eq(%w[U2 U4])
    end
  end

  describe "ordinary Roo reads" do
    it "still exposes the formula cell through Roo's own API without recalculation" do
      expect(workbook.formatted_value(2, 3, "North")).to eq("007")
      expect(workbook.sheets).to include("South")
    end
  end
end
