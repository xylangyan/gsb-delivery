# frozen_string_literal: true

RSpec.describe Dry::Transformer::Recipe do
  let(:fixture) { Dry::Transformer::Specs::BillingFixture }
  let(:registry) { fixture.registry }
  let(:pipeline) { fixture.pipeline(registry).first }
  let(:recipe) { described_class.build(pipeline) }

  def field_results(result)
    result.output.values_at(:east_field, :west_field, :shared_field)
  end

  describe ".build" do
    it "records the exact identity of every usage" do
      expect(recipe.usages.map { |usage| usage.identity }).to eq(
        [
          ["ledger", "field", 1],
          ["east", "rate", 1],
          ["ledger", "field", 1],
          ["west", "rate", 1],
          ["ledger", "field", 1],
          ["west", "rate", 1]
        ]
      )
    end

    it "gives each usage its own stable id" do
      ids = recipe.usages.map(&:id)

      expect(ids).to eq(%w[u0 u1 u2 u3 u4 u5])
      expect(ids).to all(be_a(String))
      expect(ids.uniq.size).to eq(ids.size)
    end

    it "keeps separate usages for the same shared function object" do
      _, shared = fixture.pipeline(registry)
      shared_rate = shared.fetch("shared_rate")

      west_usages = recipe.usages.select { |usage| usage.name == "rate" && usage.warehouse == "west" }
      expect(west_usages.map(&:version)).to eq([1, 1])
      expect(west_usages.map(&:id)).to eq(%w[u3 u5])

      expect(shared_rate).to be_a(Dry::Transformer::Function)
    end

    it "records ordinary values with their distinguished kinds" do
      value_nodes = collect_values(recipe.root)

      expect(value_nodes.map { |node| node["content"]["kind"] })
        .to contain_exactly("symbol", "symbol", "symbol", "array", "array", "array")

      arrays = value_nodes.select { |node| node["content"]["kind"] == "array" }
      expect(arrays.map { |node| node["content"] }).to all(eq(encoded_function_like))
    end

    it "does not embed the registry or any proc" do
      json = recipe.to_json

      expect(json).not_to include("Proc")
      expect(json).not_to include("Implementation")
      expect(json).not_to include("Dry::Transformer")

      parsed = described_class.from_json(json)
      missing = parsed.missing_implementations(Dry::Transformer::ImplementationRegistry.new)

      expect(missing.map(&:first)).to eq(%w[u0 u1 u2 u3 u4 u5])
      expect(missing.size).to eq(parsed.usages.size)
    end

    it "accepts an explicit sequence of functions" do
      unit = fixture.registry.function("east", "rate", 1)

      built = described_class.build([unit, unit])

      expect(built.reopen(fixture.registry).call(3)).to eq(5)
      expect(built.usages.map(&:id)).to eq(%w[u0 u1])
    end

    it "accepts a Pipe instance" do
      fixture_class = fixture
      klass = Class.new(Dry::Transformer::Pipe) do
        define_method(:initialize) do |transproc|
          @transproc = transproc
        end

        define_singleton_method(:build_pipeline) do |registry|
          rate = registry.function("west", "rate", 1)
          new(registry.function("ledger", "field", 1, :west_field, rate, fixture_class::FUNCTION_LIKE))
        end
      end

      pipe = klass.build_pipeline(registry)

      expect(described_class.build(pipe).usages.map(&:identity))
        .to eq([["ledger", "field", 1], ["west", "rate", 1]])
    end

    it "supports a composed function passed as another function's argument" do
      east = registry.function("east", "rate", 1)
      west = registry.function("west", "rate", 1)
      composed = east >> west
      outer = registry.function("ledger", "field", 1, :west_field, composed, fixture::FUNCTION_LIKE)

      built = described_class.build(outer)

      expect(built.reopen(registry).call(value: 3)).to eq(value: 3, west_field: 8)
      expect(built.usages.map(&:id)).to eq(%w[u0 u1 u2])
    end

    it "supports a Dry::Transformer.recipe helper" do
      expect(Dry::Transformer.recipe(pipeline).reopen(registry).call(fixture.input(3)))
        .to eq(value: 3, east_field: 4, west_field: 6, shared_field: 6)
    end
  end

  describe "#to_json / .from_json" do
    it "round-trips the recipe document" do
      parsed = described_class.from_json(recipe.to_json)

      expect(parsed.to_h).to eq(recipe.to_h)
      expect(parsed).to eq(recipe)
    end
  end

  describe "#save / .load" do
    it "writes and opens the recipe from another process" do
      path = File.expand_path("recipe-#{SecureRandom.hex(4)}.json", Dir.pwd)
      recipe.save(path)

      reopened = described_class.load(path).reopen(registry)

      expect(reopened.run(fixture.input(3)).output.values_at(:east_field, :west_field))
        .to eq([4, 6])
    ensure
      File.delete(path) if path && File.exist?(path)
    end

    it "reopens in a fresh Ruby process from the same implementation registry" do
      path = File.expand_path("recipe-#{SecureRandom.hex(4)}.json", Dir.pwd)
      child = File.expand_path("recipe_child.rb", Dir.pwd)

      recipe.save(path)
      File.write(child, <<~RUBY)
        $LOAD_PATH.unshift(File.expand_path("lib", Dir.pwd))
        require "dry/transformer"
        require File.expand_path("spec/fixtures/billing_fixture", Dir.pwd)

        registry = Dry::Transformer::Specs::BillingFixture.registry
        result = Dry::Transformer::Recipe.load(ARGV[0]).reopen(registry)
          .run(Dry::Transformer::Specs::BillingFixture.input(4))

        puts result.output.values_at(:east_field, :west_field, :shared_field).inspect
        calls = result.calls.map { |call| [call["usage"], call["warehouse"], call["version"]].join(":") }
        puts calls.join(",")
      RUBY

      output, calls = IO.popen([RbConfig.ruby, child, path], chdir: Dir.pwd, &:readlines)

      expect(output.strip).to eq("[5, 8, 8]")
      expect(calls.strip).to eq(
        "u0:ledger:1,u1:east:1,u2:ledger:1,u3:west:1,u4:ledger:1,u5:west:1"
      )
    ensure
      File.delete(path) if path && File.exist?(path)
      File.delete(child) if child && File.exist?(child)
    end
  end

  describe "#reopen" do
    let(:opened) { recipe.reopen(registry) }

    it "builds a callable pipeline from the original entry" do
      result = opened.run(fixture.input(3))

      expect(field_results(result)).to eq([4, 6, 6])
    end

    it "records every actual implementation usage and its version" do
      result = opened.run(fixture.input(3))

      expect(result.calls).to eq(
        [
          {"usage" => "u0", "warehouse" => "ledger", "name" => "field", "version" => 1},
          {"usage" => "u1", "warehouse" => "east", "name" => "rate", "version" => 1},
          {"usage" => "u2", "warehouse" => "ledger", "name" => "field", "version" => 1},
          {"usage" => "u3", "warehouse" => "west", "name" => "rate", "version" => 1},
          {"usage" => "u4", "warehouse" => "ledger", "name" => "field", "version" => 1},
          {"usage" => "u5", "warehouse" => "west", "name" => "rate", "version" => 1}
        ]
      )
    end

    it "passes the ordinary array argument through verbatim" do
      seen = []
      log = []
      reg = fixture.registry(log: log)
      opened = fixture.pipeline(reg).first.then { |pipe| described_class.build(pipe) }.reopen(reg)

      opened.run(fixture.input(3))

      log.each { |entry| seen << entry[:function_like] }

      expect(seen).to all(eq(fixture::FUNCTION_LIKE))
    end

    it "returns 4 and 6 for both fields when inputs are 3" do
      result = opened.run(fixture.input(3))

      expect(result.output.values_at(:east_field, :west_field)).to eq([4, 6])
    end

    it "names the usage and exact identity when a version is missing" do
      partial = trimmed_registry

      expect {
        recipe.reopen(partial)
      }.to raise_error(Dry::Transformer::MissingImplementationError) do |error|
        expect(error.identity).to eq(["west", "rate", 1])
        expect(error.path).to include("args[1]")
        expect(error.message).to include("west/rate v1")
      end
    end

    it "does not substitute a same-named current version" do
      partial = trimmed_registry

      expect { recipe.reopen(partial) }
        .to raise_error(Dry::Transformer::MissingImplementationError) do |error|
          expect(error.identity).to eq(["west", "rate", 1])
        end

      expect(partial.versions(warehouse: "west", name: "rate")).to eq([2])
    end
  end

  describe "#revise" do
    let(:usage_id) { "u3" }
    let(:approved) { [%w[west rate 2]] }

    it "switches exactly the named usage" do
      revised = recipe.revise(usage_id, approve: approved)

      expect(revised.usage(usage_id).identity).to eq(["west", "rate", 2])
    end

    it "leaves the original recipe untouched" do
      recipe.revise(usage_id, approve: approved)

      expect(recipe.usage(usage_id).identity).to eq(["west", "rate", 1])
      expect(recipe.to_h).to eq(described_class.build(pipeline).to_h)
    end

    it "does not disturb the other usage that shares the same function object" do
      revised = recipe.revise(usage_id, approve: approved)

      expect(revised.usage("u5").identity).to eq(["west", "rate", 1])
      expect(revised.usage("u1").identity).to eq(["east", "rate", 1])
    end

    it "yields old 5/8/8 and new 5/7/8 for input 4" do
      old = recipe.reopen(registry).run(fixture.input(4))
      new = recipe.revise(usage_id, approve: approved).reopen(registry).run(fixture.input(4))

      expect(field_results(old)).to eq([5, 8, 8])
      expect(field_results(new)).to eq([5, 7, 8])
    end

    it "reports the west version change in the call records" do
      old = recipe.reopen(registry).run(fixture.input(3)).calls
      new = recipe.revise(usage_id, approve: approved).reopen(registry).run(fixture.input(3)).calls

      old_west = west_versions(old)
      new_west = west_versions(new)

      expect(old_west).to eq(["1", "1"])
      expect(new_west).to eq(["2", "1"])
    end

    it "refuses a target outside the approved list" do
      expect {
        recipe.revise(usage_id, approve: [%w[west rate 1]], to: %w[west rate 2])
      }.to raise_error(Dry::Transformer::UnapprovedRevisionError, /not in the approved list/)
    end

    it "accepts the approved list in alternate shapes" do
      revised = recipe.revise(usage_id, approve: [{"warehouse" => "west", "name" => "rate", "version" => 2}])

      expect(revised.usage(usage_id).identity).to eq(["west", "rate", 2])

      single = recipe.revise(usage_id, approve: %w[west rate 2])

      expect(single.usage(usage_id).identity).to eq(["west", "rate", 2])
    end

    it "refuses to revise an unknown usage" do
      expect { recipe.revise("u99", approve: approved) }
        .to raise_error(Dry::Transformer::UnknownUsageError)
    end

    it "refuses a replacement from another warehouse or name" do
      expect {
        recipe.revise(usage_id, approve: [%w[east rate 2]])
      }.to raise_error(Dry::Transformer::UnapprovedRevisionError)
    end

    it "opens both recipes by their own versions after revision" do
      revised = recipe.revise(usage_id, approve: approved)

      expect(recipe.reopen(registry).run(fixture.input(4)).output.values_at(:west_field))
        .to eq([8])
      expect(revised.reopen(registry).run(fixture.input(4)).output.values_at(:west_field))
        .to eq([7])
    end
  end

  describe "rejecting unregistered code" do
    it "does not accept an unregistered proc" do
      fn = Dry::Transformer::Function.new(->(value) { value }, name: :anonymous)

      expect { described_class.build(fn) }
        .to raise_error(Dry::Transformer::UnsupportedRecipeArgumentError)
    end

    it "does not accept an ordinary proc argument" do
      fn = registry.function(
        "ledger", "field", 1, :west_field, ->(value) { value }, fixture::FUNCTION_LIKE
      )

      expect { described_class.build(fn) }
        .to raise_error(Dry::Transformer::UnsupportedRecipeArgumentError)
    end
  end

  def trimmed_registry
    registry = Dry::Transformer::ImplementationRegistry.new
    registry.register(warehouse: "east", name: "rate", version: 1, fn: ->(value) { value + 1 })
    registry.register(warehouse: "west", name: "rate", version: 2, fn: ->(value) { value + 3 })
    registry.register(
      warehouse: "ledger", name: "field", version: 1,
      fn: ->(record, _key, _rate, _function_like) { record }
    )
    registry
  end

  def west_versions(calls)
    calls.select { |call| call["warehouse"] == "west" }.map { |call| call["version"].to_s }
  end

  def collect_values(node)
    values = []
    values << node if node["type"] == "value"

    Array(node["steps"]).each { |step| values.concat(collect_values(step)) }
    Array(node["args"]).each { |arg| values.concat(collect_values(arg)) }

    values
  end

  def encoded_function_like
    {
      "kind" => "array",
      "items" => [
        {
          "kind" => "map",
          "entries" => [
            [{"kind" => "string", "value" => "warehouse"}, {"kind" => "string", "value" => "west"}],
            [{"kind" => "string", "value" => "name"}, {"kind" => "string", "value" => "rate"}],
            [{"kind" => "string", "value" => "version"}, {"kind" => "integer", "value" => 1}]
          ]
        }
      ]
    }
  end
end
