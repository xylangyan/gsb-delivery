# frozen_string_literal: true

require "hanami/utils/receiving"

RSpec.describe Hanami::Utils::Receiving do
  let(:service) { described_class.service }

  def recipe(recipe_no: "R", version: 1, checks:)
    service.register_recipe(recipe_no: recipe_no, version: version, checks: checks)
  end

  def check(check_no:, original_no:, name:, position: nil)
    {
      check_no: check_no,
      original_no: original_no,
      name: name,
      position: position
    }.compact
  end

  def accept(item_id, recipe_no: "R", **options)
    service.accept_item(item_id: item_id, recipe_no: recipe_no, **options)
  end

  def run(item_id, name, waiting_external: false)
    service.start_check(item_id: item_id, check: name)
    service.complete_check(item_id: item_id, check: name, waiting_external: waiting_external)
  end

  describe "combined receipt" do
    before do
      recipe(recipe_no: "R1", checks: [
        check(check_no: "1", original_no: "A1", name: "称量"),
        check(check_no: "2", original_no: "A2", name: "外观")
      ])
      recipe(recipe_no: "R2", checks: [
        check(check_no: "1", original_no: "B1", name: "外观"),
        check(check_no: "2", original_no: "B2", name: "水分")
      ])
    end

    it "runs a same-named check once and retains each recipe's own numbers" do
      receipt = accept("ITEM-1", recipes: ["R1", "R2"])
      names = receipt.checks.map { |record| record.definition.name }

      expect(names).to eq(%w[称量 外观 水分])
      expect(receipt.checks.find { |r| r.definition.name == "外观" }.definition.to_h)
        .to include(recipe_no: "R1", check_no: "2", original_no: "A2")
    end

    it "reruns only the selected check, not the whole item" do
      accept("ITEM-1", recipes: ["R1", "R2"])
      run("ITEM-1", "外观")
      service.start_check(item_id: "ITEM-1", check: "外观")
      service.complete_check(item_id: "ITEM-1", check: "外观")

      response = service.response("ITEM-1")
      expect(response.executed_checks.map { |record| record[:name] }).to eq(["外观"])
      expect(response.executed_checks.first.slice(:entries, :completions)).to eq(entries: 2, completions: 2)
      expect(response.unexecuted_checks.map { |record| record[:name] }).to eq(%w[称量 水分])
    end

    it "answers accept, query, and continuation for the same receipt" do
      receipt = accept("ITEM-1", recipes: ["R1", "R2"])
      run("ITEM-1", "称量", waiting_external: true)
      service.pause_item(item_id: "ITEM-1")
      resumed = service.resume_item(item_id: "ITEM-1")

      expect(service.response("ITEM-1").receipt_id).to eq(receipt.id)
      expect(resumed.id).to eq(receipt.id)
      expect(service.response("ITEM-1").state).to eq(:received)
    end
  end

  describe "recipe registry" do
    before do
      recipe(recipe_no: "R1", checks: [
        check(check_no: "1", original_no: "A1", name: "称量"),
        check(check_no: "2", original_no: "A2", name: "外观")
      ])
      recipe(recipe_no: "R2", checks: [
        check(check_no: "1", original_no: "B1", name: "外观"),
        check(check_no: "2", original_no: "B2", name: "水分")
      ])
    end

    it "keeps a same-named check available after one recipe is withdrawn" do
      old = accept("OLD", recipe_no: "R1")
      service.withdraw_recipe(recipe_no: "R1", version: 1)

      expect(service.check_available?("外观")).to be(true)
      expect(service.accept_item(item_id: "NEW", recipe_no: "R2").checks.map { |c| c.definition.name })
        .to eq(%w[外观 水分])
      expect(service.response("OLD").checks.map { |c| c[:name] }).to eq(%w[称量 外观])
      expect(old.recipe.version).to eq(1)
    end

    it "keeps the old item's acceptance basis after withdrawal and a new version" do
      old = accept("OLD", recipe_no: "R1")
      run("OLD", "称量")
      recipe(recipe_no: "R1", version: 2, checks: [
        check(check_no: "9", original_no: "Z9", name: "称量")
      ])

      response = service.response("OLD")
      expect(response.retained_recipes).to eq([
        {recipe_no: "R1", version: 1, checks: ["称量"]}
      ])
      expect(service.response("OLD").executed_checks.first[:version]).to eq(1)
      expect(old.checks.find { |record| record.definition.name == "称量" }.definition.version).to eq(1)
    end
  end

  describe "pause, resume, and completion" do
    before do
      recipe(checks: [
        check(check_no: "1", original_no: "A", name: "称量"),
        check(check_no: "2", original_no: "B", name: "外观"),
        check(check_no: "3", original_no: "C", name: "水分")
      ])
    end

    it "allows continuation only after a completed external-paper check" do
      accept("I")
      run("I", "称量", waiting_external: true)
      service.pause_item(item_id: "I")

      expect(service.response("I").resumable?).to be(true)
      expect(service.resume_item(item_id: "I").state).to eq(:received)
    end

    it "does not allow a stopped item to resume" do
      accept("I")
      service.start_check(item_id: "I", check: "称量")
      service.stop_check(item_id: "I", check: "称量", reason: "提前停件")

      expect(service.response("I").outcome).to eq(:stopped)
      expect(service.response("I").resumable?).to be(false)
      expect { service.resume_item(item_id: "I") }.to raise_error(described_class::NotResumable)
    end

    it "does not allow a started-but-unfinished item to resume" do
      accept("I")
      service.start_check(item_id: "I", check: "称量")

      expect(service.response("I").started_checks.map { |c| c[:name] }).to eq(["称量"])
      expect(service.response("I").resumable?).to be(false)
      expect { service.resume_item(item_id: "I") }.to raise_error(described_class::NotResumable)
    end

    it "does not allow resume after an error even if another check completed" do
      accept("I")
      run("I", "称量", waiting_external: true)
      service.pause_item(item_id: "I")
      service.resume_item(item_id: "I")
      service.start_check(item_id: "I", check: "外观")
      service.error_check(item_id: "I", check: "外观", reason: "设备故障")

      expect(service.response("I").outcome).to eq(:errored)
      expect(service.response("I").resumable?).to be(false)
    end

    it "produces distinct actual outcomes for normal, stopped, and errored items" do
      accept("NORMAL")
      run("NORMAL", "称量")
      run("NORMAL", "外观")
      run("NORMAL", "水分")
      normal = service.close_item(item_id: "NORMAL")

      accept("STOPPED")
      run("STOPPED", "称量")
      service.start_check(item_id: "STOPPED", check: "外观")
      service.stop_check(item_id: "STOPPED", check: "外观", reason: "停件")
      stopped = service.close_item(item_id: "STOPPED")

      accept("ERRORED")
      run("ERRORED", "称量")
      service.start_check(item_id: "ERRORED", check: "外观")
      service.error_check(item_id: "ERRORED", check: "外观", reason: "错误")
      errored = service.close_item(item_id: "ERRORED")

      expect([normal.state, stopped.state, errored.state]).to all(eq(:closed))
      expect([normal.outcome, stopped.outcome, errored.outcome]).to eq(%i[completed stopped errored])
    end

    it "keeps unexecuted checks blank and records actual entered/completed counts" do
      accept("I")
      service.start_check(item_id: "I", check: "称量")
      service.complete_check(item_id: "I", check: "称量")
      service.close_item(item_id: "I")

      checks = service.response("I").checks
      measurement = checks.find { |record| record[:name] == "称量" }
      untouched = checks.find { |record| record[:name] == "水分" }

      expect(measurement.slice(:entries, :completions)).to eq(entries: 1, completions: 1)
      expect(untouched.slice(:entries, :completions)).to eq(entries: nil, completions: nil)
    end

    it "closes an externally confirmed item with a completed outcome" do
      accept("I")
      run("I", "称量", waiting_external: true)
      service.close_item(item_id: "I")

      expect(service.response("I").state).to eq(:closed)
      expect(service.response("I").outcome).to eq(:completed)
      expect(service.response("I").resumable?).to be(false)
    end
  end

  describe "receipt isolation" do
    before do
      recipe(checks: [check(check_no: "1", original_no: "A", name: "称量")])
    end

    it "returns the same receipt for parallel acceptance of one item" do
      results = 8.times.map { Thread.new { accept("SAME") } }.map(&:value)

      expect(results.map(&:id).uniq.length).to eq(1)
      expect(service.receipt_for("SAME").id).to eq(results.first.id)
    end

    it "gives two items separate receipts and separate completion states" do
      first = accept("ITEM-1")
      second = accept("ITEM-2")
      run("ITEM-1", "称量")
      service.close_item(item_id: "ITEM-1")

      expect(first.id).not_to eq(second.id)
      expect(service.response("ITEM-1").executed_checks.length).to eq(1)
      expect(service.response("ITEM-2").executed_checks).to be_empty

      expect(service.response_for_receipt(first.id).item_id).to eq("ITEM-1")
      expect(service.response_for_receipt(second.id).outcome).to eq(:in_progress)
      expect { service.response_for_receipt("unknown") }
        .to raise_error(described_class::UnknownReceipt)
    end

    it "does not let a repeated callback for one item change another item" do
      accept("ITEM-1")
      accept("ITEM-2")
      run("ITEM-1", "称量")
      service.close_item(item_id: "ITEM-1")
      run("ITEM-2", "称量")

      first = service.response("ITEM-1")
      second = service.response("ITEM-2")
      expect(first.outcome).to eq(:completed)
      expect(second.outcome).to eq(:completed)
      expect(first.receipt_id).not_to eq(second.receipt_id)
    end

    it "audits a paused item and a normally inspected item from their own receipts" do
      accepts = 2.times.map do |index|
        Thread.new { accept("ITEM-#{index}", recipes: ["R"]) }
      end.map(&:value)

      run("ITEM-0", "称量", waiting_external: true)
      service.pause_item(item_id: "ITEM-0")
      run("ITEM-1", "称量")
      service.close_item(item_id: "ITEM-1")

      paused = service.response("ITEM-0")
      normal = service.response("ITEM-1")

      expect(paused.state).to eq(:paused)
      expect(paused.resumable?).to be(true)
      expect(paused.executed_checks.map { |c| [c[:name], c[:entries], c[:completions]] })
        .to eq([["称量", 1, 1]])
      expect(normal.state).to eq(:closed)
      expect(normal.completion.slice(:entered, :completed)).to eq(entered: 1, completed: 1)
      expect([paused.receipt_id, normal.receipt_id]).to match_array(accepts.map(&:id))
    end
  end

  describe "approval and transfer" do
    let(:base) do
      [
        check(check_no: "1", original_no: "A", name: "称量"),
        check(check_no: "2", original_no: "B", name: "外观"),
        check(check_no: "3", original_no: "C", name: "水分")
      ]
    end

    it "transfers only the genuinely unstarted tail" do
      recipe(recipe_no: "R", version: 1, checks: base)
      recipe(recipe_no: "R", version: 2, checks: [
        check(check_no: "1", original_no: "A", name: "称量"),
        check(check_no: "2", original_no: "B", name: "外观"),
        check(check_no: "9", original_no: "C", name: "水分"),
        check(check_no: "10", original_no: "D", name: "色度")
      ])
      old = accept("I", recipe_no: "R", version: 1)
      run("I", "称量")
      run("I", "外观", waiting_external: true)
      service.pause_item(item_id: "I")

      approval = service.register_approval(receipt_id: old.id, recipe_no: "R", version: 2)
      expect(approval.checks.map { |entry| entry[:name] }).to eq(%w[水分 色度])

      moved = service.transfer_item(item_id: "I", approval_id: approval.id)
      expect(moved.recipe.version).to eq(2)
      expect(moved.checks.map { |record| [record.definition.name, record.definition.version, record.state] })
        .to eq([["称量", 1, :completed], ["外观", 1, :completed],
                ["水分", 2, :pending], ["色度", 2, :pending]])
      expect(service.response("I").approval_sources).to eq(["supervisor"])
    end

    it "refuses a completed check renumbered under another original item" do
      recipe(recipe_no: "R", version: 1, checks: base)
      recipe(recipe_no: "R", version: 2, checks: [
        check(check_no: "1", original_no: "A2", name: "称量"),
        check(check_no: "2", original_no: "B", name: "外观"),
        check(check_no: "3", original_no: "C", name: "水分")
      ])
      accept("I", recipe_no: "R", version: 1)
      run("I", "称量", waiting_external: true)
      service.pause_item(item_id: "I")

      gaps = service.transfer_gaps(item_id: "I", recipe_no: "R", version: 2)
      expect(gaps.map { |gap| gap[:code] }).to include(:completed_check_renumbered)

      approval = service.register_approval(
        receipt_id: service.receipt_for("I").id,
        recipe_no: "R",
        version: 2
      )
      expect { service.transfer_item(item_id: "I", approval_id: approval.id) }
        .to raise_error(described_class::TransferRejected)
      expect(service.response("I").version).to eq(1)
      expect(service.response("I").rejection[:approval_id]).to eq(approval.id)
    end

    it "refuses a completed check removed from the current recipe" do
      recipe(recipe_no: "R", version: 1, checks: base)
      recipe(recipe_no: "R", version: 2, checks: [
        check(check_no: "1", original_no: "A", name: "称量"),
        check(check_no: "3", original_no: "C", name: "水分")
      ])
      accept("I", recipe_no: "R", version: 1)
      run("I", "称量")
      run("I", "外观", waiting_external: true)
      service.pause_item(item_id: "I")

      expect(service.transfer_gaps(item_id: "I", recipe_no: "R", version: 2).map { |gap| gap[:code] })
        .to include(:completed_check_removed)
    end

    it "refuses a check inserted before an already completed check" do
      recipe(recipe_no: "R", version: 1, checks: base)
      recipe(recipe_no: "R", version: 2, checks: [
        check(check_no: "1", original_no: "A", name: "称量"),
        check(check_no: "X", original_no: "X", name: "插入"),
        check(check_no: "2", original_no: "B", name: "外观"),
        check(check_no: "3", original_no: "C", name: "水分")
      ])
      accept("I", recipe_no: "R", version: 1)
      run("I", "称量")
      run("I", "外观", waiting_external: true)
      service.pause_item(item_id: "I")

      expect(service.transfer_gaps(item_id: "I", recipe_no: "R", version: 2).map { |gap| gap[:code] })
        .to include(:inserted_before_completed)
    end

    it "does not let a same-named but differently numbered check bypass the gate" do
      recipe(recipe_no: "R", version: 1, checks: base)
      recipe(recipe_no: "R", version: 2, checks: [
        check(check_no: "1", original_no: "A", name: "称量"),
        check(check_no: "2", original_no: "B", name: "外观"),
        check(check_no: "3", original_no: "C", name: "水分"),
        check(check_no: "4", original_no: "D", name: "色度")
      ])
      accept("I", recipe_no: "R", version: 1)
      run("I", "称量")
      run("I", "外观", waiting_external: true)
      service.pause_item(item_id: "I")

      approval = service.register_approval(receipt_id: service.receipt_for("I").id, recipe_no: "R", version: 2)
      expect(approval.checks.map { |entry| entry[:original_no] }).to eq(%w[C D])

      service.start_check(item_id: "I", check: "水分")
      expect do
        service.transfer_item(item_id: "I", approval_id: approval.id)
      end.to raise_error(described_class::TransferRejected)
    end

    it "keeps the refused original usable under its original signature" do
      recipe(recipe_no: "R", version: 1, checks: base)
      recipe(recipe_no: "R", version: 2, checks: [
        check(check_no: "1", original_no: "A", name: "称量"),
        check(check_no: "X", original_no: "X", name: "插入"),
        check(check_no: "2", original_no: "B", name: "外观"),
        check(check_no: "3", original_no: "C", name: "水分")
      ])
      old = accept("I", recipe_no: "R", version: 1)
      run("I", "称量")
      run("I", "外观", waiting_external: true)
      service.pause_item(item_id: "I")

      approval = service.register_approval(receipt_id: old.id, recipe_no: "R", version: 2)
      expect { service.transfer_item(item_id: "I", approval_id: approval.id) }
        .to raise_error(described_class::TransferRejected)

      response = service.response("I")
      expect(response.recipe_no).to eq("R")
      expect(response.version).to eq(1)
      expect(response.rejection[:approval_id]).to eq(approval.id)
      expect(response.checks.map { |record| [record[:name], record[:version]] })
        .to eq([["称量", 1], ["外观", 1], ["水分", 1]])

      service.resume_item(item_id: "I")
      run("I", "水分")
      expect(service.response("I").executed_checks.map { |record| record[:name] }).to eq(%w[称量 外观 水分])
    end

    it "does not allow a repeated callback for another item's receipt" do
      recipe(recipe_no: "R", version: 1, checks: base)
      first = accept("ITEM-1", recipe_no: "R", version: 1)
      accept("ITEM-2", recipe_no: "R", version: 1)

      expect { service.response_for_receipt("missing") }
        .to raise_error(described_class::UnknownReceipt)
      expect(service.response_for_receipt(first.id).item_id).to eq("ITEM-1")
    end

    it "is idempotent for repeated start and complete callbacks" do
      recipe(recipe_no: "R", version: 1, checks: base)
      accept("I", recipe_no: "R", version: 1)
      3.times { service.start_check(item_id: "I", check: "称量") }
      3.times { service.complete_check(item_id: "I", check: "称量") }

      record = service.response("I").checks.find { |entry| entry[:name] == "称量" }
      expect(record.slice(:state, :entries, :completions)).to eq(state: :completed, entries: 1, completions: 1)
    end

    it "does not rebind completed checks when the current recipe renumbers them" do
      recipe(recipe_no: "R", version: 1, checks: base)
      recipe(recipe_no: "R", version: 2, checks: [
        check(check_no: "7", original_no: "A", name: "称量"),
        check(check_no: "8", original_no: "B", name: "外观"),
        check(check_no: "9", original_no: "C", name: "水分"),
        check(check_no: "10", original_no: "D", name: "色度")
      ])
      old = accept("I", recipe_no: "R", version: 1)
      run("I", "称量")
      run("I", "外观", waiting_external: true)
      service.pause_item(item_id: "I")

      approval = service.register_approval(receipt_id: old.id, recipe_no: "R", version: 2)
      moved = service.transfer_item(item_id: "I", approval_id: approval.id)

      measurement = moved.checks.find { |record| record.definition.name == "称量" }
      expect(measurement.definition.to_h).to include(check_no: "1", version: 1, original_no: "A")
      expect(measurement.entries).to eq(1)
      expect(measurement.completions).to eq(1)
    end

  end
end
