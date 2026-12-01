$LOAD_PATH.unshift File.expand_path("../lib", __dir__)

require "batch_loader"

RSpec.describe BatchLoader::Paged do
  let(:source) { BatchLoader::Paged::ManualSource.new }
  let(:paged) { BatchLoader::Paged.new(source: source) }

  def open_round(proxy, library:, version:)
    expect { proxy.value }.to raise_error(BatchLoader::Paged::NotReady)
    source.last_request(library: library, version: version)
  end

  def deliver_page(request, page_number, rows)
    source.page(
      library: request.library,
      version: request.version,
      read_number: request.read_number,
      page_number: page_number,
      rows: rows
    )
  end

  def seal(request, page_numbers)
    source.seal(
      library: request.library,
      version: request.version,
      read_number: request.read_number,
      page_numbers: page_numbers
    )
  end

  describe "the handover scenario" do
    let(:paged) { BatchLoader::Paged.new(source: source, library: :east, version: 7) }

    it "delivers the west store while the east store fails and retries with fresh pages" do
      east = paged.for("J", library: :east, version: 7)
      west = paged.for("J", library: :west, version: 7)
      west_again = paged.for("J", library: :west, version: 7)

      # East is expanded first: one page with two rows, then the read fails.
      east_first = open_round(east, library: :east, version: 7)
      expect(east_first.tickets).to eq(["J"])
      deliver_page(east_first, 1, [["J", "east-1"], ["J", "east-2"]])
      source.failure(:east_unavailable, library: :east, version: 7, read_number: east_first.read_number)
      expect { east.value }.to raise_error(BatchLoader::Paged::Failed, "east_unavailable")

      # West collects two pages and is sealed.  Its front proxy and a later
      # proxy both see the same complete array.
      west_request = open_round(west, library: :west, version: 7)
      deliver_page(west_request, 2, [["J", "west-2"]])
      deliver_page(west_request, 1, [["J", "west-1"]])
      seal(west_request, [1, 2])

      expected_west = ["west-1", "west-2"]
      expect(west.value).to eq(expected_west)
      expect(west_again.value).to eq(expected_west)
      expect(west.value).to equal(west.value)
      expect(source.requests.map(&:tickets)).to eq([["J"], ["J"]])

      # East gets a fresh read number.  Its seal may arrive before the pages,
      # and a late page from the first read must not count for the second.
      east_second = open_round(east, library: :east, version: 7)
      expect(east_second.read_number).not_to eq(east_first.read_number)
      seal(east_second, [1, 2])
      deliver_page(east_second, 1, [["J", "east-second-1"]])
      deliver_page(east_first, 2, [["J", "east-late-from-old-read"]])
      expect { east.value }.to raise_error(BatchLoader::Paged::NotReady)

      deliver_page(east_second, 2, [["J", "east-second-2"]])
      expect(east.value).to eq(["east-second-1", "east-second-2"])

      # The prefix from the failed first east read is never visible.
      expect(east.value).not_to include("east-1", "east-2")
    end
  end

  describe "page handling" do
    let(:proxy) { paged.for("J", library: :east, version: 1) }

    it "does not deliver until the seal arrives and every listed page is present" do
      request = open_round(proxy, library: :east, version: 1)
      deliver_page(request, 1, [["J", "one"]])

      expect { proxy.value }.to raise_error(BatchLoader::Paged::NotReady)

      seal(request, [1, 2])
      expect { proxy.value }.to raise_error(BatchLoader::Paged::NotReady)

      deliver_page(request, 2, [["J", "two"]])
      expect(proxy.value).to eq(["one", "two"])
    end

    it "counts an identical redelivery once and keeps page order" do
      request = open_round(proxy, library: :east, version: 1)
      deliver_page(request, 2, [["J", "two"]])
      deliver_page(request, 2, [["J", "two"]])
      deliver_page(request, 1, [["J", "one"]])
      seal(request, [2, 1])

      expect(proxy.value).to eq(["one", "two"])
    end

    it "never seals a round when the same page number has different content" do
      request = open_round(proxy, library: :east, version: 1)
      deliver_page(request, 1, [["J", "first"]])
      deliver_page(request, 1, [["J", "different"]])
      seal(request, [1])

      expect { proxy.value }.to raise_error(BatchLoader::Paged::Conflicted)
    end

    it "keeps equal detail contents when their source row numbers differ" do
      request = open_round(proxy, library: :east, version: 1)
      deliver_page(
        request,
        1,
        [
          ["J", {value: "same", source_row: 10}],
          ["J", {value: "same", source_row: 11}]
        ]
      )
      seal(request, [1])

      expect(proxy.value).to eq(
        [
          {value: "same", source_row: 10},
          {value: "same", source_row: 11}
        ]
      )
    end
  end

  describe "library isolation and retry" do
    it "does not let a failed library block another library" do
      east = paged.for("J", library: :east, version: 1)
      west = paged.for("J", library: :west, version: 1)

      east_request = open_round(east, library: :east, version: 1)
      source.failure(:east_down, library: :east, version: 1, read_number: east_request.read_number)

      west_request = open_round(west, library: :west, version: 1)
      deliver_page(west_request, 1, [["J", "west"]])
      seal(west_request, [1])

      expect(west.value).to eq(["west"])
      expect { east.value }.to raise_error(BatchLoader::Paged::Failed)
    end

    it "returns an empty array only after a sealed, complete round has no rows for a ticket" do
      missing = paged.for("MISSING", library: :east, version: 1)
      request = open_round(missing, library: :east, version: 1)
      deliver_page(request, 1, [["OTHER", "value"]])
      seal(request, [1])

      expect(missing.value).to eq([])
    end

    it "does not send a new round when a west proxy is expanded after delivery" do
      proxy = paged.for("J", library: :west, version: 1)
      request = open_round(proxy, library: :west, version: 1)
      deliver_page(request, 1, [["J", "value"]])
      seal(request, [1])

      expect(proxy.value).to eq(["value"])
      expect(paged.for("J", library: :west, version: 1).value).to eq(["value"])
      expect(source.requests.size).to eq(1)
    end
  end

  describe "delivery protection" do
    it "does not let late callbacks rewrite delivered detail arrays" do
      proxy = paged.for("J", library: :east, version: 1)
      request = open_round(proxy, library: :east, version: 1)
      rows = [["J", "original"]]
      deliver_page(request, 1, rows)
      seal(request, [1])

      delivered = proxy.value
      rows.first[1] = "mutated"
      source.page(
        library: :east,
        version: 1,
        read_number: request.read_number,
        page_number: 1,
        rows: [["J", "late"]]
      )

      expect(delivered).to eq(["original"])
      expect(delivered).to be_frozen
    end
  end

  describe "optional BatchLoader#batch integration" do
    it "still supports loader-style registration and expansion" do
      lazy_direct = BatchLoader.for(1).batch(paged: paged, library: :east, version: 1)
      lazy_memo = BatchLoader.for(2).batch(paged: paged, library: :east, version: 1)

      expect { lazy_direct.value }.to raise_error(BatchLoader::Paged::NotReady)
      request = source.last_request(library: :east, version: 1)
      expect(request.tickets).to contain_exactly(1, 2)

      source.page(page_number: 1, rows: [[1, "one"], [2, "two-a"]], library: :east, version: 1, read_number: request.read_number)
      source.page(page_number: 2, rows: [[2, "two-b"]], library: :east, version: 1, read_number: request.read_number)
      source.seal(page_numbers: [1, 2], library: :east, version: 1, read_number: request.read_number)

      expect(lazy_direct.__sync).to eq(["one"])
      expect(lazy_memo.__sync).to eq(["two-a", "two-b"])
    end

    it "leaves normal loader calls unchanged" do
      lazy = BatchLoader.for(1).batch(default_value: []) do |items, loader|
        items.each { |item| loader.call(item) { |memo| memo << item } }
      end

      expect(lazy.__sync).to eq([1])
    end
  end

  describe "manual source" do
    it "records which tickets were sent together and can be advanced by hand" do
      a = paged.for("A", library: :east, version: 1)
      b = paged.for("B", library: :east, version: 1)

      expect { a.value }.to raise_error(BatchLoader::Paged::NotReady)
      expect(source.batches).to eq([["A", "B"]])

      source.enqueue_page(1, [["A", "a"], ["B", "b"]])
      source.enqueue_seal([1])
      expect(a.pending?).to eq(true)
      source.advance

      expect(a.value).to eq(["a"])
      expect(b.value).to eq(["b"])
      expect(source.queued).to be_empty
    end
  end
end
