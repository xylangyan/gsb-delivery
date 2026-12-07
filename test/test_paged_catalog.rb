# frozen_string_literal: true

require 'tsort'
require 'tsort/paged_catalog'
require 'test/unit'

# A purely local stand-in for the paged dependency catalog.
#
# It serves fixed pages through cursors, keeps a fetch log, reclaims
# acknowledged pages on demand and can be scripted with empty middle
# pages or a missing tail marker.
class LocalPagedCatalog
  TAIL = :tail

  attr_reader :version, :fetch_log

  def initialize(version:, roots:, deps:, page_size: 2, empty_pages: [],
                 missing_tail: false)
    @version = version
    @roots = roots
    @deps = deps
    @page_size = page_size
    @empty_positions = Hash.new { |hash, key| hash[key] = [] }
    empty_pages.each do |cursor|
      family, index = split_cursor(cursor)
      @empty_positions[family] << index
    end
    @missing_tail = missing_tail
    @fetch_log = []
    @reclaimed = {}
  end

  def root_cursor
    [:root, 0]
  end

  def dependency_cursor(job)
    [:dep, job, 0]
  end

  def tail?(cursor)
    cursor == TAIL
  end

  # The supplier reclaims a page once the consumer signed for it.
  def reclaim(cursor)
    @reclaimed[cursor] = true
  end

  def reclaimed?(cursor)
    @reclaimed.key?(cursor)
  end

  def fetch_page(cursor)
    raise TSort::PagedCatalog::ReclaimedPage,
          "page at #{cursor.inspect} was reclaimed" if @reclaimed.key?(cursor)

    @fetch_log << cursor
    family, index, entries = locate(cursor)
    pages = pages_for(family, entries)
    slice = pages.fetch(index)
    page_number = page_label(family) + "##{index + 1}"

    next_cursor =
      if index + 1 >= pages.size
        @missing_tail ? nil : TAIL
      else
        build_cursor(family, index + 1)
      end
    [page_number, slice, next_cursor]
  end

  private

  def pages_for(family, entries)
    pages = entries.empty? ? [[]] : entries.each_slice(@page_size).to_a
    @empty_positions.fetch(family, []).sort.reverse.each do |position|
      pages.insert(position, [])
    end
    pages
  end

  def split_cursor(cursor)
    if cursor.first == :root
      [:root, cursor.last]
    else
      [[:dep, cursor[1]], cursor[2]]
    end
  end

  def locate(cursor)
    if cursor.first == :root
      [:root, cursor[1], @roots]
    else
      job = cursor[1]
      [[:dep, job], cursor[2], @deps.fetch(job)]
    end
  end

  def build_cursor(family, index)
    if family == :root
      [:root, index]
    else
      [:dep, family.last, index]
    end
  end

  def page_label(family)
    family == :root ? 'root' : "dep:#{family.last}"
  end
end

# Runner which can crash after a given number of processed edges, while
# the enclosing transaction rolls everything back.
class CrashingRunner < TSort::PagedCatalog
  attr_accessor :crash_after_edges

  def initialize(catalog, stub)
    super
    @edges_seen = 0
  end

  def process_edge(frame, edge)
    super
    @edges_seen += 1
    raise RuntimeError, 'simulated crash before page acknowledgement' if
      @crash_after_edges && @edges_seen == @crash_after_edges
  end
end

class PagedCatalogTest < Test::Unit::TestCase
  # Roots D, A, B, C.  D has no dependency, A depends on B.  B's single
  # dependency page lists A then C; C has no dependency.
  def example_catalog(**options)
    deps = {D: [], A: [:B], B: [:A, :C], C: []}
    LocalPagedCatalog.new(version: 'v1', roots: [:D, :A, :B, :C],
                          deps: deps, **options)
  end

  def expected_groups(catalog)
    each_node = ->(&b) { catalog.instance_variable_get(:@roots).each(&b) }
    deps = catalog.instance_variable_get(:@deps)
    each_child = ->(node, &b) { deps.fetch(node).each(&b) }
    TSort.strongly_connected_components(each_node, each_child)
  end

  def release_members(stub)
    stub.release_table.map { |group| group[:members] }
  end

  def test_full_run_matches_native_tsort
    catalog = example_catalog
    runner = TSort::PagedCatalog.new(catalog, TSort::PagedCatalog::Stub.new('v1'))
    stub = runner.run

    assert_equal([[:D], [:C], [:A, :B]], release_members(stub))
    assert_equal(expected_groups(catalog), release_members(stub))
    assert_equal(true, stub.completed)
  end

  def test_stop_after_edge_before_page_acknowledgement_publishes_nothing_early
    catalog = example_catalog
    stub = TSort::PagedCatalog::Stub.new('v1')
    runner = CrashingRunner.new(catalog, stub)

    # Edges: root D, root A, A->B, B->A.  The crash happens right after
    # B's page yielded the edge to A, before that page is signed for.
    runner.crash_after_edges = 4
    assert_raise(RuntimeError) { runner.run }

    assert_equal([[:D]], release_members(stub))
    refute(stub.release_table.flat_map { |g| g[:members] }.include?(:A))
    refute(stub.release_table.flat_map { |g| g[:members] }.include?(:B))

    # Reopen on the same local stub: the unacknowledged pages are pulled
    # again, the finished table is identical and has no duplicate group.
    resumed = TSort::PagedCatalog.new(catalog, stub)
    resumed.run
    assert_equal([[:D], [:C], [:A, :B]], release_members(stub))
    assert_equal([[:D], [:C], [:A, :B]],
                 stub.release_table.map { |g| g[:members] })
  end

  def test_restart_with_group_committed_but_page_unacknowledged
    catalog = example_catalog
    stub = TSort::PagedCatalog::Stub.new('v1')
    runner = TSort::PagedCatalog.new(catalog, stub)

    # First transaction publishes D; the second one publishes C while B's
    # dependency page is still in flight and unacknowledged.
    refute(runner.run_once)
    refute(runner.run_once)
    assert_equal([[:D], [:C]], release_members(stub))

    b_cursor = [:dep, :B, 0]
    b_page = stub.page_for(b_cursor)
    assert_not_nil(b_page)
    assert_equal(false, b_page.acknowledged)

    # Simulate a process reopen, including stub serialization, and let the
    # supplier reclaim every page already signed for.
    persisted = TSort::PagedCatalog::Stub.from_h(stub.to_h)
    persisted.pages.each_value do |page|
      catalog.reclaim(page.cursor) if page.acknowledged
    end
    TSort::PagedCatalog.new(catalog, persisted).run

    table = persisted.release_table
    assert_equal([[:D], [:C], [:A, :B]], table.map { |g| g[:members] })
    assert_equal(1, table.count { |g| g[:members] == [:C] })
    assert_equal(1, table.count { |g| g[:members] == [:D] })
  end

  def test_acknowledged_pages_are_never_requested_again
    catalog = example_catalog
    stub = TSort::PagedCatalog::Stub.new('v1')
    runner = TSort::PagedCatalog.new(catalog, stub)

    runner.run_once
    acknowledged = stub.pages.select { |_, p| p.acknowledged }.keys
    acknowledged.each { |cursor| catalog.reclaim(cursor) }

    # Reopen with the in-flight page still cached locally: the cached
    # tail is used, so the root page is not requested again either.
    TSort::PagedCatalog.new(catalog, stub).run
    acknowledged.each do |cursor|
      assert_equal(1, catalog.fetch_log.count(cursor),
                   "#{cursor.inspect} was re-requested")
    end
  end

  def test_unacknowledged_page_may_be_returned_again_unchanged
    catalog = example_catalog
    stub = TSort::PagedCatalog::Stub.new('v1')
    runner = CrashingRunner.new(catalog, stub)
    runner.crash_after_edges = 4
    assert_raise(RuntimeError) { runner.run }

    a_cursor = [:dep, :A, 0]
    first_fetches = catalog.fetch_log.count(a_cursor)
    assert_operator(first_fetches, :>=, 1)

    TSort::PagedCatalog.new(catalog, stub).run
    assert_operator(catalog.fetch_log.count(a_cursor), :>, first_fetches)

    # The duplicate return produces no duplicate release group.
    members = release_members(stub)
    assert_equal(members.uniq, members)
    assert_equal([[:D], [:C], [:A, :B]], members)
  end

  def test_unacknowledged_page_may_be_returned_many_times
    catalog = example_catalog
    stub = TSort::PagedCatalog::Stub.new('v1')
    root_cursor = [:root, 0]
    runner = CrashingRunner.new(catalog, stub)
    runner.crash_after_edges = 4
    assert_raise(RuntimeError) { runner.run }

    # The crash rolled back the second transaction, leaving the root frame
    # parked at entry 1 with its root page still unacknowledged.  If the
    # local copy of that in-flight page is lost on each reopen, the same
    # unacknowledged page is re-pulled, unchanged, any number of times;
    # the saved frame position prevents reprocessing entry 0.
    2.times do
      stub.pages.delete(root_cursor)
      crashed = CrashingRunner.new(catalog, stub)
      crashed.crash_after_edges = 1
      assert_raise(RuntimeError) { crashed.run }
    end
    assert_equal(3, catalog.fetch_log.count(root_cursor))

    stub.pages.delete(root_cursor)
    TSort::PagedCatalog.new(catalog, stub).run
    assert_equal(4, catalog.fetch_log.count(root_cursor))

    members = release_members(stub)
    assert_equal(members.uniq, members)
    assert_equal([[:D], [:C], [:A, :B]], members)
  end

  def test_self_waiting_group_is_tagged
    deps = {E: [:E], D: []}
    catalog = LocalPagedCatalog.new(version: 'v1', roots: [:E, :D],
                                    deps: deps)
    stub = TSort::PagedCatalog.new(
      catalog, TSort::PagedCatalog::Stub.new('v1')
    ).run

    table = stub.release_table
    e_group = table.find { |g| g[:members] == [:E] }
    d_group = table.find { |g| g[:members] == [:D] }
    assert_equal(true, e_group[:self_waiting])
    assert_equal(false, d_group[:self_waiting])
  end

  def test_self_edge_variant_publishes_ab_before_c
    # B's second edge now points at B itself; independent root C stays
    # behind A and B in the root listing.
    deps = {D: [], A: [:B], B: [:A, :B], C: []}
    catalog = LocalPagedCatalog.new(version: 'v1',
                                    roots: [:D, :A, :B, :C], deps: deps)
    stub = TSort::PagedCatalog.new(
      catalog, TSort::PagedCatalog::Stub.new('v1')
    ).run

    assert_equal([[:D], [:A, :B], [:C]], release_members(stub))
    ab_group = stub.release_table.find { |g| g[:members] == [:A, :B] }
    assert_equal(false, ab_group[:self_waiting])
  end

  def test_empty_page_is_not_treated_as_end
    deps = {M: [:X, :Y], X: [], Y: []}
    empty_cursor = [:dep, :M, 0]
    catalog = LocalPagedCatalog.new(version: 'v1', roots: [:M],
                                    deps: deps, page_size: 1,
                                    empty_pages: [empty_cursor])
    stub = TSort::PagedCatalog.new(
      catalog, TSort::PagedCatalog::Stub.new('v1')
    ).run

    assert_equal([[:X], [:Y], [:M]], release_members(stub))
    empty_page = stub.page_for(empty_cursor)
    assert_equal(true, empty_page.acknowledged)
    assert_equal([], empty_page.entries)
  end

  def test_missing_tail_marker_raises
    catalog = example_catalog(missing_tail: true)
    runner = TSort::PagedCatalog.new(catalog, TSort::PagedCatalog::Stub.new('v1'))
    assert_raise(TSort::PagedCatalog::UnexpectedEnd) { runner.run }
  end

  def test_reclaimed_page_request_raises
    catalog = example_catalog
    stub = TSort::PagedCatalog::Stub.new('v1')
    cursor = catalog.root_cursor

    # A handoff which lost its unconsumed tail and points back at a page
    # already signed for and reclaimed must fail loudly rather than
    # requesting the reclaimed root page again.
    stub.remember_page('root#1', cursor, [:D], LocalPagedCatalog::TAIL)
    stub.acknowledge(cursor)
    catalog.reclaim(cursor)
    stub.root_cursor = cursor
    stub.work_stack << TSort::PagedCatalog::Frame.new(:root)

    assert_raise(TSort::PagedCatalog::ReclaimedPage) do
      TSort::PagedCatalog.new(catalog, stub).run
    end
  end

  def test_transaction_rollback_keeps_committed_and_uncommitted_distinct
    catalog = example_catalog
    stub = TSort::PagedCatalog::Stub.new('v1')
    runner = CrashingRunner.new(catalog, stub)
    runner.crash_after_edges = 4
    assert_raise(RuntimeError) { runner.run }

    committed_groups = stub.groups.map(&:dup)
    persisted = TSort::PagedCatalog::Stub.from_h(stub.to_h)
    assert_equal(committed_groups, persisted.groups)

    # B's page never committed, so its body is absent after the rollback.
    assert_nil(persisted.page_for([:dep, :B, 0]))
    assert_nil(persisted.page_for([:dep, :A, 0]))

    TSort::PagedCatalog.new(catalog, persisted).run
    assert_equal([[:D], [:C], [:A, :B]], release_members(persisted))
  end

  def test_acknowledged_page_drops_its_body
    catalog = example_catalog
    stub = TSort::PagedCatalog::Stub.new('v1')
    TSort::PagedCatalog.new(catalog, stub).run_once

    _, page = stub.pages.find { |_, p| p.acknowledged }
    assert_equal([], page.entries)
    assert_nil(page.next_cursor)
    assert_not_nil(page.page_number)
    assert_not_nil(page.cursor)
  end

  def test_version_mismatch_is_rejected
    catalog = example_catalog
    assert_raise(ArgumentError) do
      TSort::PagedCatalog.new(catalog, TSort::PagedCatalog::Stub.new('other'))
    end
  end

  def test_deep_chain_with_restarts_at_every_commit_point
    roots = [:R, :M1, :M2, :M3]
    deps = {
      R: [:M1],
      M1: [:M2, :M3],
      M2: [:M3],
      M3: []
    }
    catalog = LocalPagedCatalog.new(version: 'v9', roots: roots,
                                    deps: deps, page_size: 1)
    stub = TSort::PagedCatalog::Stub.new('v9')

    until stub.completed
      finished = TSort::PagedCatalog.new(catalog, stub).run_once
      # Reopen through serialization and reclaim signed-off pages after
      # every commit.
      stub.pages.each_value { |p| catalog.reclaim(p.cursor) if p.acknowledged }
      reopened = TSort::PagedCatalog::Stub.from_h(stub.to_h)
      assert_equal(finished, reopened.completed)
      stub = reopened
    end

    assert_equal(expected_groups(catalog), release_members(stub))
    # Every reclaimed cursor was fetched exactly once.
    catalog.fetch_log.group_by(&:itself).each do |cursor, fetches|
      next unless catalog.reclaimed?(cursor)
      assert_equal(1, fetches.size, "#{cursor.inspect} fetched after reclaim")
    end
  end

  def test_same_edge_at_different_positions_is_traversed_once_per_listing
    # Edge A appears at root position 1 and again on B's dependency page
    # at position 0; both positions are stable but distinct, and the two
    # pages keep distinct stable page numbers.
    catalog = example_catalog
    stub = TSort::PagedCatalog.new(
      catalog, TSort::PagedCatalog::Stub.new('v1')
    ).run

    b_group = stub.groups.find { |g| g[:members] == [:A, :B] }
    assert_equal([:A, :B], b_group[:members])
    assert_equal(false, b_group[:self_waiting])
    root_page = stub.pages[[:root, 0]]
    dep_page = stub.pages[[:dep, :B, 0]]
    assert_equal('root#1', root_page.page_number)
    assert_equal('dep:B#1', dep_page.page_number)
    assert_equal(true, root_page.acknowledged)
    assert_equal(true, dep_page.acknowledged)
    assert_equal([], dep_page.entries)
  end
end
