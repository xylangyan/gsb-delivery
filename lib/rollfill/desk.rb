# frozen_string_literal: true

module Rollfill
  # Quality desk facade: one ledger plus its incremental index, with version
  # snapshots, range diffs, row lineage and Daru single-shot cross checks.
  class Desk
    attr_reader :ledger, :index

    def initialize(column)
      @ledger = Ledger.new(column)
      @index = Index.new(@ledger)
    end

    # Ticket lifecycle ------------------------------------------------------

    def approve(order)
      apply { @ledger.approve(order) }
    end

    def withdraw(order_id)
      apply { @ledger.withdraw(order_id) }
    end

    def reapprove(order)
      apply { @ledger.reapprove(order) }
    end

    # Original observations -------------------------------------------------

    def add_observation(row, value)
      apply { @ledger.add_observation(row, value) }
    end

    def add_missing_range(first_row, last_row)
      apply { @ledger.add_missing_range(first_row, last_row) }
    end

    # Queries ---------------------------------------------------------------

    def value(row)
      @index.value(row)
    end

    def cell(row)
      @index.cell(row)
    end

    def values
      @index.to_a
    end

    def lineage(row)
      @index.lineage(row)
    end

    # Full-replay materialization at any historical prefix (default: head).
    def snapshot(seq = @ledger.events.size)
      Materializer.new(@ledger.prefix(seq))
    end

    # Changed/provenance-switched rows between two versions over a range.
    def diff(row_range, from_seq:, to_seq: @ledger.events.size)
      Diff.between(snapshot(from_seq), snapshot(to_seq), row_range)
    end

    # Cross-check one ticket's execution against a Daru single shot. The
    # check rebuilds the supply visible when the ticket effectively ran.
    def verify_ticket(order_id)
      state = @index.snapshot.order_states.fetch(order_id, nil)
      return false if state.nil?

      DaruVerifier.new(@ledger, state).match?
    end

    def save(path)
      @ledger.save(path)
    end

    def self.load(path)
      ledger = Ledger.load(path)
      desk = allocate
      desk.instance_variable_set(:@ledger, ledger)
      desk.instance_variable_set(:@index, Index.build(ledger))
      desk
    end

    private

    def apply
      event = yield
      @index.append_event(event)
      event
    end
  end
end
