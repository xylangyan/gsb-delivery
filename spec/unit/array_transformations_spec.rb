# frozen_string_literal: true

RSpec.describe Dry::Transformer::ArrayTransformations do
  let(:hashes) { Dry::Transformer::HashTransformations }

  describe ".extract_key" do
    it "extracts values by key from all hashes" do
      extract_key = described_class.t(:extract_key, "name")

      input = [
        {"name" => "Alice", "role" => "sender"},
        {"name" => "Bob", "role" => "receiver"},
        {"role" => "listener"}
      ].freeze

      output = ["Alice", "Bob", nil]

      expect(extract_key[input]).to eql(output)
    end
  end

  it { expect(described_class).not_to be_contain(:extract_key!) }

  describe ".insert_key" do
    it "wraps values to tuples with given key" do
      insert_key = described_class.t(:insert_key, "name")

      input = ["Alice", "Bob", nil].freeze

      output = [
        {"name" => "Alice"},
        {"name" => "Bob"},
        {"name" => nil}
      ]

      expect(insert_key[input]).to eql(output)
    end
  end

  it { expect(described_class).not_to be_contain(:insert_key!) }

  describe ".add_keys" do
    it "returns a new array with missed keys added to tuples" do
      add_keys = described_class.t(:add_keys, [:foo, :bar, :baz])

      input = [{foo: "bar"}, {bar: "baz"}].freeze

      output = [
        {foo: "bar", bar: nil, baz: nil},
        {foo: nil, bar: "baz", baz: nil}
      ]

      expect(add_keys[input]).to eql(output)
    end
  end

  it { expect(described_class).not_to be_contain(:add_keys!) }

  describe ".map_array" do
    it "applies funtions to all values" do
      map = described_class.t(:map_array, hashes[:symbolize_keys])

      input = [
        {"name" => "Jane", "title" => "One"}.freeze,
        {"name" => "Jane", "title" => "Two"}.freeze
      ].freeze

      output = [
        {name: "Jane", title: "One"},
        {name: "Jane", title: "Two"}
      ]

      expect(map[input]).to eql(output)
    end

    it "handles huge arrays" do
      map = described_class.t(:map_array, hashes[:symbolize_keys])

      input = Array.new(138_706) { |i| {"key" => i} }

      expect { map[input] }.to_not raise_error
    end

    it "handles flat value arrays" do
      map = described_class.t(:map_array, :upcase.to_proc)

      expect(map["foo"]).to eql(%w[FOO])
    end
  end

  it { expect(described_class).not_to be_contain(:map_array!) }

  describe ".wrap" do
    it "returns a new array with wrapped hashes" do
      wrap = described_class.t(:wrap, :task, [:title])

      input = [{name: "Jane", title: "One"}]
      output = [{name: "Jane", task: {title: "One"}}]

      expect(wrap[input]).to eql(output)
    end

    it "returns a array new with deeply wrapped hashes" do
      wrap =
        described_class.t(
          :map_array,
          hashes[:nest, :user, [:name, :title]] +
          hashes[:map_value, :user, hashes[:nest, :task, [:title]]]
        )

      input = [{name: "Jane", title: "One"}]
      output = [{user: {name: "Jane", task: {title: "One"}}}]

      expect(wrap[input]).to eql(output)
    end

    it "adds data to the existing tuples" do
      wrap = described_class.t(:wrap, :task, [:title])

      input  = [{name: "Jane", task: {priority: 1}, title: "One"}]
      output = [{name: "Jane", task: {priority: 1, title: "One"}}]

      expect(wrap[input]).to eql(output)
    end
  end

  describe ".group" do
    subject(:group) { described_class.t(:group, :tasks, [:title]) }

    it "returns a new array with grouped hashes" do
      input  = [{name: "Jane", title: "One"}, {name: "Jane", title: "Two"}]
      output = [{name: "Jane", tasks: [{title: "One"}, {title: "Two"}]}]

      expect(group[input]).to eql(output)
    end

    it "updates the existing group" do
      input = [
        {
          name: "Jane",
          title: "One",
          tasks: [{type: "one"}, {type: "two"}]
        },
        {
          name: "Jane",
          title: "Two",
          tasks: [{type: "one"}, {type: "two"}]
        }
      ]
      output = [
        {
          name: "Jane",
          tasks: [
            {title: "One", type: "one"},
            {title: "One", type: "two"},
            {title: "Two", type: "one"},
            {title: "Two", type: "two"}
          ]
        }
      ]

      expect(group[input]).to eql(output)
    end

    it "ingnores old values except for array of tuples" do
      input = [
        {name: "Jane", title: "One", tasks: [{priority: 1}, :wrong]},
        {name: "Jane", title: "Two", tasks: :wrong}
      ]
      output = [
        {
          name: "Jane",
          tasks: [{title: "One", priority: 1}, {title: "Two"}]
        }
      ]

      expect(group[input]).to eql(output)
    end
  end

  describe ".group with provenance" do
    subject(:group) { described_class.t(:group, :details, [:grade], provenance: true) }

    let(:input) do
      [
        {supplier: "S", sku: "K", details: [{grade: 1}, {grade: 2}], grade: 3},
        {supplier: "S", sku: "K", details: []},
        {supplier: "S", sku: "K"}
      ]
    end

    it "keeps each order separate and stores header values apart from details" do
      output = [
        {
          supplier: "S",
          sku: "K",
          orders: [
            {order: 1, header: {grade: 3}, details: [{grade: 1}, {grade: 2}]},
            {order: 2, details: []},
            {order: 3}
          ]
        }
      ]

      expect(group[input]).to eql(output)
    end

    it "does not let a header value overwrite detail values" do
      orders = group[input].first[:orders]

      expect(orders[0][:details]).to eql([{grade: 1}, {grade: 2}])
      expect(orders[0][:header]).to eql({grade: 3})
    end

    it "records an explicitly empty detail list" do
      orders = group[input].first[:orders]

      expect(orders[1]).to have_key(:details)
      expect(orders[1][:details]).to eql([])
    end

    it "records a missing detail column as absent" do
      orders = group[input].first[:orders]

      expect(orders[2]).not_to have_key(:details)
    end

    it "does not mutate the input" do
      expect { group[input] }.not_to change { input }
    end

    it "keeps an existing order identifier when one is provided" do
      orders = group[[{supplier: "S", sku: "K", grade: 3, order: "A-1"}]].first[:orders]

      expect(orders.first[:order]).to eql("A-1")
    end

    it "numbers orders per group when no identifier is provided" do
      input = [
        {supplier: "S", sku: "K"},
        {supplier: "A", sku: "K"}
      ]

      expect(group[input].map { |page| page[:orders].first[:order] }).to eql([1, 1])
    end

    it "accepts custom header and order keys" do
      group = described_class.t(
        :group, :details, [:grade],
        provenance: true, header_key: :common, order_key: :order_no
      )

      output = group[input.first(1)]

      expect(output.first[:orders].first).to eql(
        {order_no: 1, common: {grade: 3}, details: [{grade: 1}, {grade: 2}]}
      )
    end
  end

  describe ".ungroup with provenance" do
    subject(:ungroup) do
      described_class.t(:ungroup, :details, [:grade], provenance: true)
    end

    let(:input) do
      [
        {supplier: "S", sku: "K", details: [{grade: 1}, {grade: 2}], grade: 3},
        {supplier: "S", sku: "K", details: []},
        {supplier: "S", sku: "K"}
      ]
    end

    let(:page) { described_class.t(:group, :details, [:grade], provenance: true)[input] }

    it "restores each order to its original columns and shape" do
      expect(ungroup[page]).to eql(input)
    end

    it "restores edited header and detail values independently" do
      edited = Marshal.load(Marshal.dump(page))
      edited[0][:orders][0][:header][:grade] = 4
      edited[0][:orders][0][:details][1][:grade] = 5

      output = [
        {supplier: "S", sku: "K", details: [{grade: 1}, {grade: 5}], grade: 4},
        {supplier: "S", sku: "K", details: []},
        {supplier: "S", sku: "K"}
      ]

      expect(ungroup[edited]).to eql(output)
    end

    it "keeps the empty array and absent column distinction" do
      restored = ungroup[page]

      expect(restored[1]).to have_key(:details)
      expect(restored[1][:details]).to eql([])
      expect(restored[2]).not_to have_key(:details)
    end

    it "applies header and line corrections without touching other lines" do
      corrections = [
        {order: 1, header: {grade: 4}},
        {order: 1, line: 2, changes: {grade: 5}}
      ]

      output = [
        {supplier: "S", sku: "K", details: [{grade: 1}, {grade: 5}], grade: 4},
        {supplier: "S", sku: "K", details: []},
        {supplier: "S", sku: "K"}
      ]

      ungroup = described_class.t(
        :ungroup, :details, [:grade], provenance: true, adjustments: corrections
      )

      expect(ungroup[page]).to eql(output)
    end

    it "keeps unattributable adjustments aside and restores the rest" do
      corrections = [
        {order: 1, header: {grade: 4}},
        {order: 99, header: {grade: 9}}
      ]

      ungroup = described_class.t(
        :ungroup, :details, [:grade], provenance: true, adjustments: corrections
      )

      output = [
        {supplier: "S", sku: "K", details: [{grade: 1}, {grade: 2}], grade: 4},
        {supplier: "S", sku: "K", details: []},
        {supplier: "S", sku: "K"},
        {supplier: "S", sku: "K", needs_review: [{order: 99, header: {grade: 9}}]}
      ]

      expect(ungroup[page]).to eql(output)
    end

    it "marks a line correction that points past the end of a detail list" do
      corrections = [{order: 1, line: 9, changes: {grade: 5}}]

      ungroup = described_class.t(
        :ungroup, :details, [:grade], provenance: true, adjustments: corrections
      )

      output = [
        {supplier: "S", sku: "K", details: [{grade: 1}, {grade: 2}], grade: 3},
        {supplier: "S", sku: "K", details: []},
        {supplier: "S", sku: "K"},
        {supplier: "S", sku: "K", needs_review: corrections}
      ]

      expect(ungroup[page]).to eql(output)
    end

    it "can raise on unattributable adjustments" do
      ungroup = described_class.t(
        :ungroup, :details, [:grade], provenance: true, on_unmatched: :raise
      )
      page = described_class.t(:group, :details, [:grade], provenance: true)[input]
      page[0][:adjustments] = [{order: 99, changes: {grade: 9}}]

      expect { ungroup[page] }.to raise_error(
        Dry::Transformer::ArrayTransformations::Provenance::UnmatchedAdjustmentError
      )
    end

    it "round-trips string-keyed pages" do
      string_input = [
        {"supplier" => "S", "sku" => "K", "details" => [{"grade" => 1}], "grade" => 3}
      ]
      group = described_class.t(:group, "details", ["grade"], provenance: true)
      ungroup = described_class.t(:ungroup, "details", ["grade"], provenance: true)

      expect(ungroup[group[string_input]]).to eql(string_input)
    end
  end

  describe ".ungroup" do
    subject(:ungroup) { described_class.t(:ungroup, :tasks, [:title]) }

    it "returns a new array with ungrouped hashes" do
      input = [{name: "Jane", tasks: [{title: "One"}, {title: "Two"}]}]
      output = [{name: "Jane", title: "One"}, {name: "Jane", title: "Two"}]

      expect(ungroup[input]).to eql(output)
    end

    it "returns an input with empty array removed" do
      input = [{name: "Jane", tasks: []}]
      output = [{name: "Jane"}]

      expect(ungroup[input]).to eql(output)
    end

    it "returns an input when a key is absent" do
      input = [{name: "Jane"}]
      output = [{name: "Jane"}]

      expect(ungroup[input]).to eql(output)
    end

    it "ungroups array partially" do
      input = [
        {
          name: "Jane",
          tasks: [
            {title: "One", type: "one"},
            {title: "One", type: "two"},
            {title: "Two", type: "one"},
            {title: "Two", type: "two"}
          ]
        }
      ]
      output = [
        {
          name: "Jane",
          title: "One",
          tasks: [{type: "one"}, {type: "two"}]
        },
        {
          name: "Jane",
          title: "Two",
          tasks: [{type: "one"}, {type: "two"}]
        }
      ]

      expect(ungroup[input]).to eql(output)
    end
  end
end
