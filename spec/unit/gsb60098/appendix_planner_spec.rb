# encoding: utf-8

require "json"
require "open3"
require_relative "../../../gsb60098/lib/gsb60098"

# GSB1109-PERSONAL-60098 验收：
# 同一份 JSON 旧档 + 一张审批附表，在三条登记路线下恢复原 HOCON 的
# “对象阻挡后备合并”行为，并给出最小总费用与每条起机路线的条目回列。
RSpec.describe "GSB1109-PERSONAL-60098 appendix blocking planner" do
  let(:archive) { Gsb60098::JsonArchive.from_data_dir }
  let(:defaults) { Gsb60098::DefaultObjects.from_data_dir }
  let(:table) do
    Gsb60098::ApprovalTable.from_json_file(Gsb60098.data_path("approval_entries.json"))
  end

  def solve(scenario, catalog = table)
    Gsb60098::Planner.new(archive, catalog, defaults).solve(scenario)
  end

  describe "actual path accounting" do
    it "treats unquoted north.levels as the two-level path north -> levels" do
      expect(Gsb60098::ActualPath.parse("north.levels").elements).to eq(["north", "levels"])
    end

    it "treats quoted \"north.levels\" as one literal dotted key" do
      expect(Gsb60098::ActualPath.parse('"north.levels"').elements).to eq(["north.levels"])
    end

    it "renders the two-level path canonically without quotes" do
      expect(Gsb60098::ActualPath.from_elements(["north", "levels"]).render).to eq("north.levels")
    end

    it "renders the literal dotted key quoted" do
      expect(Gsb60098::ActualPath.from_elements(["north.levels"]).render).to eq('"north.levels"')
    end
  end

  describe "the JSON archive is the library's ordinary JSON export" do
    it "matches the expanded original HOCON export" do
      expect(archive.export_matches_archive?).to be(true)
    end

    it "contains exactly the report-side plain JSON values" do
      expect(archive.plain_hash).to eq(
        "east" => { "route" => {} },
        "north" => { "levels" => { "dry" => 1 }, "route" => {} }
      )
    end

    it "carries the native ignore-fallbacks markers only on north and north.levels" do
      native_flags = archive.blocking_flags(archive.native_station)
      blocked = native_flags.select { |_, blocked_flag| blocked_flag }.keys
                           .map { |key| Gsb60098::ActualPath.from_elements(key.split("\0")).render }
      expect(blocked.sort).to eq(["north", "north.levels"])
      expect(native_flags[Gsb60098::ActualPath.parse("east").key]).to be(false)
    end
  end

  describe "appendix entries only change merge behavior" do
    it "keeps every JSON field and value identical while setting blocking flags" do
      marked = archive.with_entries(table, ["B", "C"])
      expect(marked.root.unwrapped).to eq(archive.plain_hash)

      flags = archive.blocking_flags(marked)
      expect(flags[Gsb60098::ActualPath.parse("north").key]).to be(true)
      expect(flags[Gsb60098::ActualPath.parse("north.levels").key]).to be(true)
      expect(flags[Gsb60098::ActualPath.parse("east").key]).to be(false)
    end

    it "applying entry A marks all three paths in its indivisible group" do
      marked = archive.with_entries(table, ["A"])
      flags = archive.blocking_flags(marked)
      %w[north north.levels east].each do |path_expr|
        expect(flags[Gsb60098::ActualPath.parse(path_expr).key]).to be(true)
      end
    end
  end

  describe "north-only check" do
    let(:solution) { solve(Gsb60098::Scenario.north_only) }

    it "finds A as the unique minimum-cost plan at cost 1" do
      expect(solution.minimum_cost).to eq(1)
      expect(solution.best_ids).to eq(["A"])
    end

    it "makes A necessary on every one of the three registration routes" do
      attribution = solution.attribution
      expect(attribution[Gsb60098::Routes::ROUTE_WHOLE][:necessary]).to eq(["A"])
      expect(attribution[Gsb60098::Routes::ROUTE_SUB_GET][:necessary]).to eq(["A"])
      expect(attribution[Gsb60098::Routes::ROUTE_DEFAULTS_THEN_GET][:necessary]).to eq(["A"])
    end

    it "shows B alone cannot protect the extracted north.levels workstation" do
      row_b = solution.rows.find { |row| row[:ids] == ["B"] }
      wet = row_b[:run].state(Gsb60098::Routes::ROUTE_SUB_GET, "wet")
      expect(wet[:state]).to eq(:present)
      expect(wet[:value]).to eq(2)
      expect(row_b[:feasible]).to be(false)
    end

    it "shows C alone leaks north.route.early on the whole-tree route" do
      row_c = solution.rows.find { |row| row[:ids] == ["C"] }
      early = row_c[:run].state(Gsb60098::Routes::ROUTE_WHOLE, "north.route.early")
      expect(early[:state]).to eq(:present)
      expect(early[:value]).to eq("N-early")
      expect(row_c[:feasible]).to be(false)
    end
  end

  describe "combined North+East with baseline defaults D0" do
    let(:solution) { solve(Gsb60098::Scenario.combined_base) }

    it "outputs B+C as the minimum total cost plan at cost 2" do
      expect(solution.minimum_cost).to eq(2)
      expect(solution.best_ids.sort).to eq(["B", "C"])
    end

    it "rejects A because its east group blocks east.route.early (one value missing)" do
      row_a = solution.rows.find { |row| row[:ids] == ["A"] }
      expect(row_a[:feasible]).to be(false)

      finding = row_a[:findings].find do |item|
        item.route == Gsb60098::Routes::ROUTE_WHOLE && item.path == "east.route.early"
      end
      expect(finding).not_to be_nil
      expect(finding.kind).to eq(:missing_expected)
      expect(finding.actual).to be_nil
      expect(finding.expected).to eq("E-early")
    end

    it "keeps east.route.early merging under B+C via the real library merge" do
      row_bc = solution.rows.find { |row| row[:ids] == ["B", "C"] }
      early = row_bc[:run].state(Gsb60098::Routes::ROUTE_WHOLE, "east.route.early")
      expect(early[:state]).to eq(:present)
      expect(early[:value]).to eq("E-early")

      north_early = row_bc[:run].state(Gsb60098::Routes::ROUTE_WHOLE, "north.route.early")
      north_wet = row_bc[:run].state(Gsb60098::Routes::ROUTE_WHOLE, "north.levels.wet")
      expect(north_early[:state]).to eq(:absent)
      expect(north_wet[:state]).to eq(:absent)

      g_wet = row_bc[:run].state(Gsb60098::Routes::ROUTE_SUB_GET, "wet")
      expect(g_wet[:state]).to eq(:absent)
    end

    it "attributes B to the whole-tree route and C to the get_config sub-config route" do
      attribution = solution.attribution
      expect(attribution[Gsb60098::Routes::ROUTE_WHOLE][:necessary]).to eq(["B"])
      expect(attribution[Gsb60098::Routes::ROUTE_SUB_GET][:necessary]).to eq(["C"])
      expect(attribution[Gsb60098::Routes::ROUTE_SUB_GET][:engaged]).to eq(["C"])
      expect(attribution[Gsb60098::Routes::ROUTE_WHOLE][:engaged].sort).to eq(["B", "C"])
    end
  end

  describe "combined North+East with narrowed East defaults D1" do
    let(:solution) { solve(Gsb60098::Scenario.combined_narrow_east) }

    it "re-checks A through the real merge and selects A at minimum cost 1" do
      expect(solution.minimum_cost).to eq(1)
      expect(solution.best_ids).to eq(["A"])
    end

    it "proves A's east blocking no longer drops any value D1 would add" do
      trace = Gsb60098::Diagnostics.reopen_east(archive, defaults, table, ["A"], :narrow_east)
      expect(trace[:default_east_unwrapped]).to eq("route" => {})
      expect(trace[:marked_east_ignores_fallbacks]).to be(true)
      expect(trace[:reopened_marked_east]).to eq("route" => {})
      expect(trace[:reopened_plain_east]).to eq("route" => {})
      expect(trace[:marked_route_early_state][:state]).to eq(:absent)
    end
  end

  describe "library reopen diagnostics" do
    it "reports the exact wrong path/value for A under baseline D0" do
      trace = Gsb60098::Diagnostics.reopen_east(archive, defaults, table, ["A"], :base)
      expect(trace[:marked_east_ignores_fallbacks]).to be(true)
      expect(trace[:marked_route_early_state]).to include(state: :absent, value: nil)
      expect(trace[:plain_route_early_state]).to include(state: :present, value: "E-early")
    end

    it "reports wet=2 wrongly entering the levels workstation without C" do
      trace = Gsb60098::Diagnostics.reopen_levels_workstation(archive, defaults, table, [])
      expect(trace[:plain_wet_state]).to include(state: :present, value: 2)

      trace_c = Gsb60098::Diagnostics.reopen_levels_workstation(archive, defaults, table, ["C"])
      expect(trace_c[:marked_levels_ignores_fallbacks]).to be(true)
      expect(trace_c[:marked_wet_state][:state]).to eq(:absent)
      expect(trace_c[:reopened_marked_levels]).to eq("dry" => 1)
    end
  end

  describe "literal dotted key versus nested objects" do
    it "marks each by its own actual path in a mixed document" do
      demo_json = JSON.generate(
        "north" => { "levels" => { "dry" => 1 } },
        "north.levels" => { "literal_key" => true }
      )
      demo_archive = Gsb60098::JsonArchive.new(demo_json)
      mixed_table = Gsb60098::ApprovalTable.new([
        Gsb60098::ApprovalEntry.new("C", 1, ["north.levels"]),
        Gsb60098::ApprovalEntry.new("L", 1, ['"north.levels"'])
      ])

      flags_c = demo_archive.blocking_flags(demo_archive.with_entries(mixed_table, ["C"]))
      blocked_c = flags_c.select { |_, flag| flag }.keys.map { |key| key.split("\0") }
      expect(blocked_c).to eq([["north", "levels"]])

      flags_l = demo_archive.blocking_flags(demo_archive.with_entries(mixed_table, ["L"]))
      blocked_l = flags_l.select { |_, flag| flag }.keys.map { |key| key.split("\0") }
      expect(blocked_l).to eq([["north.levels"]])
    end
  end

  describe "many overlapping approved entries" do
    let(:overlap_table) do
      Gsb60098::ApprovalTable.from_json_file(
        Gsb60098.data_path("approval_entries_overlap.json")
      )
    end

    it "keeps the canonical optimum while reusing proven merge effects" do
      planner = Gsb60098::Planner.new(archive, overlap_table, defaults)
      base_solution = planner.solve(Gsb60098::Scenario.combined_base)
      narrow_solution = planner.solve(Gsb60098::Scenario.combined_narrow_east)

      expect(base_solution.best_ids.sort).to eq(["B", "C"])
      expect(base_solution.minimum_cost).to eq(2)
      expect(narrow_solution.best_ids).to eq(["A"])
      expect(narrow_solution.minimum_cost).to eq(1)
      expect(planner.cache.stats[:hits]).to be > 100
    end
  end

  describe "CLI entry" do
    it "prints a valid JSON result with the headline answers" do
      run_rb = File.expand_path("../../../gsb60098/run.rb", __dir__)
      stdout, status = Open3.capture2(RbConfig.ruby, run_rb, "--json")
      expect(status.success?).to be(true)
      result = JSON.parse(stdout)
      expect(result["headline"]).to eq(
        "north_only_min_cost" => 1,
        "north_only_best_plan" => ["A"],
        "combined_base_min_cost" => 2,
        "combined_base_best_plan" => ["B", "C"],
        "combined_narrow_east_min_cost" => 1,
        "combined_narrow_east_best_plan" => ["A"]
      )
    end
  end
end
