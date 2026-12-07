# frozen_string_literal: true

require 'tsort'

module TSort
  # TSort::PagedCatalog drives a Tarjan strongly-connected-component run
  # against a dependency catalog which can only be read through paged,
  # cursor-based entries.
  #
  # The catalog lists job roots in a fixed order and, for every job, its
  # dependencies in catalog order.  Pages have stable page numbers and
  # ordered entry positions; the same edge may appear at different
  # positions in two different pages.  The whole run is bound to one
  # immutable catalog version, so jobs and dependencies never change.
  #
  # A catalog only exposes:
  #
  #   version                      # the fixed catalog version
  #   root_cursor                  # first cursor of the root listing
  #   fetch_page(cursor)           # => [page_number, entries, next_cursor]
  #   dependency_cursor(job)       # first cursor of a job's dependency list
  #   tail?(next_cursor)           # explicit end-of-listing marker
  #
  # +fetch_page+ returns +[page_number, entries, next_cursor]+ where
  # +next_cursor+ is the cursor to ask for next.  An empty page is a
  # legitimate page, not the end: the listing only ends when +tail?+
  # accepts the returned cursor.  A page which has not been acknowledged
  # may be re-fetched, unchanged, any number of times; acknowledged pages
  # are reclaimed by the supplier and must never be requested again.
  #
  # All resumable state lives in a local stub (TSort::PagedCatalog::Stub),
  # which commits cursor movement, traversal state and freshly published
  # groups in a single local transaction.  The final release table is read
  # back from that stub; no real downstream system is notified.
  class PagedCatalog
    # Raised when a restart would have to request a page whose cursor was
    # already acknowledged and reclaimed by the supplier.
    class ReclaimedPage < StandardError; end

    # Raised when the catalog ends without the explicit tail marker.
    class UnexpectedEnd < StandardError; end

    # A single fetched page kept on the local machine.
    #
    # Acknowledged pages keep neither their entries nor their next cursor:
    # only the stable page number and the cursor which fetched them remain,
    # as a guard against ever requesting them again.
    class PageRecord
      attr_reader :page_number, :cursor, :entries, :next_cursor
      attr_accessor :acknowledged

      def initialize(page_number, cursor, entries, next_cursor)
        @page_number = page_number
        @cursor = cursor
        @entries = entries
        @next_cursor = next_cursor
        @acknowledged = false
      end

      def entry_at(position)
        @entries.fetch(position)
      end

      def drop_body
        @entries = []
        @next_cursor = nil
        @acknowledged = true
      end

      def to_h
        if @acknowledged
          {page_number: @page_number, cursor: @cursor, acknowledged: true}
        else
          {
            page_number: @page_number,
            cursor: @cursor,
            entries: @entries,
            next_cursor: @next_cursor,
            acknowledged: false
          }
        end
      end

      def self.from_h(hash)
        record = allocate
        record.instance_variable_set(:@page_number, hash[:page_number])
        record.instance_variable_set(:@cursor, hash[:cursor])
        record.instance_variable_set(:@acknowledged, hash[:acknowledged])
        if hash[:acknowledged]
          record.instance_variable_set(:@entries, [])
          record.instance_variable_set(:@next_cursor, nil)
        else
          record.instance_variable_set(:@entries, hash[:entries])
          record.instance_variable_set(:@next_cursor, hash[:next_cursor])
        end
        record
      end
    end

    # A frame on the explicit DFS work stack.
    #
    # A frame remembers which listing it walks (+:root+ or a job's
    # dependency list) and the position of the next entry on the current
    # page; the page cursor itself lives in the root cursor or the job's
    # node record.  A dependency frame also remembers the job whose
    # dependencies it walks and the edges of that job in catalog order,
    # so a finished group can detect a self dependency without keeping
    # the page body.
    class Frame
      attr_accessor :kind, :job, :position, :deps

      def initialize(kind, job: nil, deps: [])
        @kind = kind
        @job = job
        @position = 0
        @deps = deps
      end

      def to_h
        hash = {
          kind: @kind,
          position: @position,
          deps: @deps
        }
        hash[:job] = @job unless @kind == :root
        hash
      end

      def self.from_h(hash)
        new(hash[:kind], job: hash[:job], deps: hash[:deps]).tap do |frame|
          frame.position = hash[:position]
        end
      end
    end

    # The local, transactional stub.
    #
    # It retains the catalog version, every job number together with its
    # component state, pages still in flight (with their full bodies),
    # acknowledged pages reduced to their page number and request cursor,
    # the published release groups, the two listing cursors and the
    # in-memory Tarjan stacks.  Bodies of fully consumed pages are dropped
    # as soon as the page is acknowledged.
    class Stub
      attr_reader :version, :nodes, :pages, :groups, :tarjan_stack,
                  :work_stack, :next_id
      attr_accessor :root_cursor, :completed

      def initialize(version)
        @version = version
        @nodes = {}
        @pages = {}
        @groups = []
        @root_cursor = nil
        @completed = false
        @next_id = 0
        @tarjan_stack = []
        @work_stack = []
      end

      # Runs the block as one local transaction.  An exception rolls every
      # mutation made by the block back so that a reopen can still tell
      # committed state from state that never committed.
      def transaction
        snapshot = Marshal.load(Marshal.dump(self))
        begin
          yield
        rescue StandardError
          restore_from(snapshot)
          raise
        end
      end

      def restore_from(other)
        instance_variables.each do |name|
          instance_variable_set(name, other.instance_variable_get(name))
        end
      end

      def node(job)
        @nodes.fetch(job)
      end

      def known?(job)
        @nodes.key?(job)
      end

      def register(job)
        @nodes[job] ||= {
          id: @next_id,
          low: @next_id,
          on_stack: true,
          dep_cursor: nil
        }.tap { @next_id += 1 }
      end

      def page_for(cursor)
        @pages[cursor]
      end

      def remember_page(page_number, cursor, entries, next_cursor)
        @pages[cursor] =
          PageRecord.new(page_number, cursor, entries, next_cursor)
      end

      def acknowledge(cursor)
        @pages.fetch(cursor).drop_body
      end

      def publish(group)
        @groups << group
      end

      # Release table read straight from the stub.  Each group is tagged
      # +self_waiting+ when it is a one-job group whose own dependency
      # list points back at itself.
      def release_table
        @groups
      end

      def to_h
        {
          version: @version,
          nodes: @nodes,
          pages: @pages.transform_values(&:to_h),
          groups: @groups,
          root_cursor: @root_cursor,
          completed: @completed,
          next_id: @next_id,
          tarjan_stack: @tarjan_stack,
          work_stack: @work_stack.map(&:to_h)
        }
      end

      def self.from_h(hash)
        stub = new(hash[:version])
        stub.instance_variable_set(:@nodes, hash[:nodes])
        stub.instance_variable_set(
          :@pages,
          hash[:pages].transform_values { |page| PageRecord.from_h(page) }
        )
        stub.instance_variable_set(:@groups, hash[:groups])
        stub.instance_variable_set(:@root_cursor, hash[:root_cursor])
        stub.instance_variable_set(:@completed, hash[:completed])
        stub.instance_variable_set(:@next_id, hash[:next_id])
        stub.instance_variable_set(:@tarjan_stack, hash[:tarjan_stack])
        stub.instance_variable_set(
          :@work_stack,
          hash[:work_stack].map { |frame| Frame.from_h(frame) }
        )
        stub
      end
    end

    def initialize(catalog, stub)
      @catalog = catalog
      @stub = stub
      if @stub.version != catalog.version
        raise ArgumentError,
              "stub version #{@stub.version.inspect} does not match " \
              "catalog version #{catalog.version.inspect}"
      end
    end

    attr_reader :stub

    # Runs until the whole catalog has been read and every release group
    # has been published into the stub.  Safe to call again after a
    # restart: it continues from the committed local state.
    #
    # One transaction covers exactly the work up to the next page
    # acknowledgement (or the final tail marker): cursor movement, page
    # acknowledgement and any group published while closing a frame commit
    # atomically.
    def run
      run_once until @stub.completed
      @stub
    end

    # Performs exactly one local transaction and returns whether the run is
    # finished afterwards.  A crash inside the transaction rolls it back,
    # so calling #run_once again on the reopened stub simply retries that
    # transaction.
    def run_once
      return true if @stub.completed

      @stub.transaction do
        bootstrap_root_frame if @stub.work_stack.empty?
        drive_until_commit_point
      end
      @stub.completed
    end

    private

    def bootstrap_root_frame
      @stub.root_cursor = @catalog.root_cursor if @stub.root_cursor.nil?
      @stub.work_stack << Frame.new(:root)
    end

    def drive_until_commit_point
      loop do
        event = step
        return if event == :committed
      end
    end

    # Performs one elementary move.  Returns +:committed+ when a page has
    # just been acknowledged (the transaction may commit) or when the root
    # listing reached its tail marker.
    def step
      frame = @stub.work_stack.last
      page = current_page(frame)

      if frame.position < page.entries.size
        edge = page.entry_at(frame.position)
        frame.position += 1
        process_edge(frame, edge)
        :advanced
      else
        advance_page(frame, page)
      end
    end

    def current_page(frame)
      cursor = listing_cursor(frame)
      record = @stub.page_for(cursor)
      if record.nil?
        page_number, entries, next_cursor = @catalog.fetch_page(cursor)
        raise UnexpectedEnd, "page at #{cursor.inspect} ended without a tail marker" if
          next_cursor.nil?
        @stub.remember_page(page_number, cursor, entries, next_cursor)
        record = @stub.page_for(cursor)
      elsif record.acknowledged
        raise ReclaimedPage,
              "page #{record.page_number} at cursor #{cursor.inspect} " \
              "was already acknowledged and reclaimed"
      end
      record
    end

    def listing_cursor(frame)
      if frame.kind == :root
        @stub.root_cursor
      else
        @stub.node(frame.job)[:dep_cursor]
      end
    end

    def advance_page(frame, page)
      next_cursor = page.next_cursor
      consume_cursor(frame, next_cursor)
      @stub.acknowledge(page.cursor)

      if @catalog.tail?(next_cursor)
        finish_frame(frame)
        @stub.completed = true if frame.kind == :root
      else
        frame.position = 0
      end
      :committed
    end

    def consume_cursor(frame, next_cursor)
      if frame.kind == :root
        @stub.root_cursor = next_cursor
      else
        @stub.node(frame.job)[:dep_cursor] = next_cursor
      end
    end

    def finish_frame(frame)
      @stub.work_stack.pop
      close_dependency_frame(frame) if frame.kind == :dependency
    end

    def process_edge(frame, edge)
      if frame.kind == :root
        register_root(edge)
      else
        frame.deps << edge
        visit_child(frame, edge)
      end
    end

    def register_root(job)
      push_dependency_frame(job) unless @stub.known?(job)
    end

    def visit_child(frame, child)
      if @stub.known?(child)
        child_node = @stub.node(child)
        if child_node[:on_stack]
          parent = @stub.node(frame.job)
          parent[:low] = child_node[:id] if child_node[:id] < parent[:low]
        end
      else
        push_dependency_frame(child)
      end
    end

    def push_dependency_frame(job)
      node = @stub.register(job)
      node[:dep_cursor] = @catalog.dependency_cursor(job)
      @stub.tarjan_stack << job
      @stub.work_stack << Frame.new(:dependency, job: job)
    end

    # Tarjan closure for a job whose whole dependency listing is read.
    def close_dependency_frame(frame)
      job = frame.job
      node = @stub.node(job)
      parent_frame = @stub.work_stack.reverse.find do |candidate|
        candidate.kind == :dependency
      end

      if node[:low] == node[:id]
        members = pop_component(job)
        self_waiting =
          members.size == 1 && frame.deps.include?(members.first)
        @stub.publish(members: members, self_waiting: self_waiting)
      end

      if parent_frame
        parent_node = @stub.node(parent_frame.job)
        parent_node[:low] = node[:low] if node[:low] < parent_node[:low]
      end
    end

    def pop_component(root_job)
      members = []
      loop do
        job = @stub.tarjan_stack.pop
        @stub.node(job)[:on_stack] = false
        members.unshift(job)
        break if job == root_job
      end
      members
    end
  end
end
