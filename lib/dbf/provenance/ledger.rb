# frozen_string_literal: true

module DBF
  module Provenance
    # Collects the evidence about one batch of ledgers — the observed
    # volumes of each database, the pack vouchers, and the receipts — and
    # reconstructs every history (经过) that could have produced them.
    #
    # Solving is incremental: transition results are memoized, so a
    # supplementary receipt only re-examines the row segments that actually
    # share a pack voucher with it (and whatever flows downstream of
    # those); unchanged segments of a long archive are reused as they are.
    class Ledger
      # Raised inside the solver when a history cannot have happened.
      class Infeasible < StandardError; end

      Slot = Data.define(:identity, :signature, :deleted)

      # Internal op: a ModifyRef already resolved to the identity it names.
      ModifyIdentity = Data.define(:identity, :to)

      attr_reader :databases, :pack_vouchers, :receipts, :stats

      def initialize
        @databases = {}
        @pack_vouchers = []
        @receipts = []
        @transition_memo = {}
        @stats = { simulated: [], memo_hits: 0 }
        @solution = nil
      end

      # Register one database as its ordered volumes (卷): the first volume
      # is the oldest snapshot, the last one the current archive.
      def add_database(name, volumes)
        @databases[name.to_s] = volumes
        invalidate!
      end

      # Register a pack order (清档单); see PackVoucher for the arguments.
      def add_pack_voucher(voucher = nil, **kwargs)
        @pack_vouchers << (voucher || PackVoucher.new(**kwargs))
        invalidate!
      end

      # Sugar for the common single-database pack voucher.
      def pack(database, transition, alternatives: [[]])
        add_pack_voucher(
          transitions: { database => transition },
          alternatives: alternatives.map { |ops| { database => ops } }
        )
      end

      # Record a supplementary receipt. Only the row segments that actually
      # share a pack voucher with this receipt are re-examined on the next
      # solve; every other segment keeps its established result.
      def add_receipt(database:, transition:, ops:)
        @receipts << Receipt.new(database.to_s, transition, ops)
        invalidate!
      end

      # Every feasible history, wrapped in a Solution.
      def solve
        @solution ||= build_solution
      end

      private

      def invalidate!
        @solution = nil
      end

      def build_solution
        @stats = { simulated: [], memo_hits: 0 }
        vouchers = effective_vouchers
        validate_coverage!(vouchers)
        choices = vouchers.map { |voucher| (0...voucher.alternative_count).to_a }
        combos = choices.empty? ? [[]] : choices.first.product(*choices.drop(1))
        courses = combos.filter_map do |combo|
          course_if_feasible(vouchers, combo)
        end
        Solution.new(self, courses)
      end

      def course_if_feasible(vouchers, combo)
        maps = {}
        @databases.each_key do |name|
          maps[name] = simulate(name, vouchers, combo)
        end
        Course.new(vouchers, combo, maps)
      rescue Infeasible
        nil
      end

      # Explicit vouchers plus a plain pack (no edits, one alternative) for
      # any transition no voucher covers.
      def effective_vouchers
        vouchers = @pack_vouchers.dup
        each_transition do |name, transition|
          next if vouchers.any? { |voucher| voucher.covers?(name, transition) }

          vouchers << PackVoucher.new(transitions: { name => transition }, alternatives: [{ name => [] }])
        end
        vouchers
      end

      def each_transition
        @databases.each do |name, volumes|
          (volumes.size - 1).times { |transition| yield name, transition }
        end
      end

      def validate_coverage!(vouchers)
        seen = {}
        vouchers.each do |voucher|
          voucher.transitions.each do |database, transition|
            validate_transition!(database, transition)
            key = [database, transition]
            raise ArgumentError, "transition #{key.inspect} is covered by two pack vouchers" if seen[key]

            seen[key] = true
          end
        end
        @receipts.each { |receipt| validate_transition!(receipt.database, receipt.transition) }
      end

      def validate_transition!(database, transition)
        volumes = @databases[database]
        raise ArgumentError, "unknown database #{database.inspect}" unless volumes
        return if transition >= 0 && transition < volumes.size - 1

        raise ArgumentError, "database #{database.inspect} has no transition #{transition}"
      end

      # Simulates one database under one combination of voucher choices and
      # returns, per volume, the identity occupying each physical row.
      def simulate(name, vouchers, combo)
        volumes = @databases.fetch(name)
        state = volumes.first.rows.map.with_index do |row, index|
          Slot.new(Identity.original(name, index), row.signature, row.deleted)
        end
        maps = [state.map(&:identity)]
        appended = 0
        (volumes.size - 1).times do |transition|
          ops = transition_ops(name, transition, vouchers, combo, maps)
          state, appended = run_memoized(name, transition, state, ops, appended, volumes.fetch(transition + 1))
          maps << state.map(&:identity)
        end
        maps
      end

      # Memo marker for a transition computation that cannot succeed; the
      # key fully determines the outcome, so the failure is cached too.
      Failure = Data.define(:message)

      def run_memoized(name, transition, state, ops, appended, observed)
        key = [name, transition, ops, state, appended]
        if @transition_memo.key?(key)
          @stats[:memo_hits] += 1
          cached = @transition_memo[key]
          raise Infeasible, cached.message if cached.is_a?(Failure)

          return cached
        end

        @stats[:simulated] << [name, transition]
        @transition_memo[key] =
          begin
            run_transition(name, state, ops, appended, observed)
          rescue Infeasible => e
            Failure.new(e.message)
          end
        cached = @transition_memo[key]
        raise Infeasible, cached.message if cached.is_a?(Failure)

        cached
      end

      def transition_ops(name, transition, vouchers, combo, maps)
        voucher, index = vouchers.each_with_index.find { |candidate, _| candidate.covers?(name, transition) }
        ops = voucher.ops_for(name, combo[index])
        receipt_ops = @receipts.select { |receipt| receipt.database == name && receipt.transition == transition }
                               .flat_map(&:ops)
        (ops + receipt_ops).map { |op| resolve_op(name, op, maps) }
      end

      def resolve_op(name, op, maps)
        return op unless op.is_a?(Ops::ModifyRef)

        volume = volume_index_for(name, op.volume)
        identities = maps[volume]
        raise Infeasible, "volume #{op.volume.inspect} is not observable yet" unless identities

        identity = op.row >= 0 ? identities[op.row] : nil
        raise Infeasible, "no row #{op.row} in volume #{op.volume.inspect}" unless identity

        ModifyIdentity.new(identity, op.to)
      end

      def volume_index_for(name, ref)
        return ref if ref.is_a?(Integer)

        index = @databases.fetch(name).index { |volume| volume.name == ref.to_s }
        raise ArgumentError, "unknown volume #{ref.inspect} for database #{name.inspect}" unless index

        index
      end

      def run_transition(name, state, ops, appended, observed)
        state = state.dup
        ops.each do |op|
          case op
          when Ops::Recall
            state[op.at] = slot_at(state, op.at).with(deleted: false)
          when Ops::Delete
            state[op.at] = slot_at(state, op.at).with(deleted: true)
          when Ops::Modify
            state[op.at] = slot_at(state, op.at).with(signature: op.to)
          when ModifyIdentity
            index = state.index { |slot| slot.identity == op.identity }
            raise Infeasible, "#{op.identity} was already purged and cannot be rewritten" unless index

            state[index] = state[index].with(signature: op.to)
          when Ops::Append
            appended += 1
            state << Slot.new(Identity.appended(name, appended), op.signature, false)
          else
            raise ArgumentError, "unknown operation: #{op.inspect}"
          end
        end
        packed = state.reject(&:deleted)
        observe!(packed, observed)
        [packed, appended]
      end

      def slot_at(state, index)
        raise Infeasible, "no physical row #{index}" if index.negative? || index >= state.size

        state[index]
      end

      # A packed volume holds no deletion flags: the pack has just removed
      # every flagged row, in order.
      def observe!(packed, volume)
        raise Infeasible, "packed row count #{packed.size} != observed #{volume.row_count}" if packed.size != volume.row_count

        packed.zip(volume.rows).each_with_index do |(slot, row), index|
          raise Infeasible, "row #{index} of a packed volume still carries a deletion flag" if row.deleted
          raise Infeasible, "row #{index} reads #{row.signature.inspect}, expected #{slot.signature.inspect}" if slot.signature != row.signature
        end
      end
    end

    # One complete history (经过) that reads back every observed volume of
    # every database.
    class Course
      attr_reader :choices

      def initialize(vouchers, choices, maps)
        @vouchers = vouchers
        @choices = choices
        @maps = maps
      end

      # The identity occupying physical +row+ of +volume+ of +database+
      # under this history.
      def identity_at(database, volume, row)
        @maps.fetch(database.to_s).fetch(volume).fetch(row)
      end

      # The identities of every physical row of one volume.
      def volume_map(database, volume)
        @maps.fetch(database.to_s).fetch(volume)
      end

      # Human-readable summary of the chosen alternatives.
      def description
        @vouchers.each_with_index.map do |voucher, index|
          "#{voucher.transitions.inspect} => alternative #{@choices[index]}"
        end
      end
    end

    # The candidate identities for one physical row of one volume. A single
    # candidate means the correspondence is established (已确定的物理行对应).
    RowReport = Data.define(:row, :candidates) do
      def determined?
        candidates.size == 1
      end

      def identity
        candidates.first if determined?
      end
    end

    # A run of consecutive rows of one volume that share one provenance
    # state: either all established and mapping to consecutive original
    # records (未变的连续原行可成段保留), or all pending with the same
    # candidate set.
    class Segment
      attr_reader :database, :volume, :reports

      def initialize(database, volume, report)
        @database = database
        @volume = volume
        @reports = [report]
      end

      def <<(report)
        @reports << report
      end

      def start_row
        @reports.first.row
      end

      def end_row
        @reports.last.row
      end

      def determined?
        @reports.all?(&:determined?)
      end

      # The shared candidate set of a pending segment.
      def candidates
        @reports.first.candidates
      end

      # The established identities of the segment, row by row.
      def identities
        @reports.map(&:identity)
      end

      def mergeable?(report)
        if determined? && report.determined?
          consecutive_originals?(@reports.last.identity, report.identity)
        else
          !report.determined? && report.candidates == candidates
        end
      end

      private

      def consecutive_originals?(left, right)
        return false unless left.original? && right.original?

        ldb, lrow = left.ref[5..].rpartition(':').then { |db, _, row| [db, row.to_i] }
        rdb, rrow = right.ref[5..].rpartition(':').then { |db, _, row| [db, row.to_i] }
        ldb == rdb && lrow + 1 == rrow
      end
    end

    # The answer to a 待核 query: the candidates for one old row plus up to
    # the requested number of complete histories that read back every
    # volume (共同经过).
    Verification = Data.define(:database, :volume, :row, :candidates, :courses)

    # The outcome of a solve: every feasible history plus the derived
    # provenance reports.
    class Solution
      attr_reader :courses

      def initialize(ledger, courses)
        @ledger = ledger
        @courses = courses
      end

      def feasible?
        @courses.any?
      end

      # Per physical row of one volume, the candidate identities.
      def correspondence(database, volume)
        maps = @courses.map { |course| course.volume_map(database, volume) }
        return [] if maps.empty?

        (0...maps.first.size).map do |row|
          RowReport.new(row, maps.map { |map| map[row] }.uniq.sort)
        end
      end

      # Original records purged in every feasible history (已确定去掉的原单).
      def removed_originals(database)
        return [] unless feasible?

        originals = @courses.first.volume_map(database, 0)
        survivors = @courses.flat_map { |course| course.volume_map(database, -1) }.uniq
        originals - survivors
      end

      # The ranges still pending verification (待核范围): segments of rows
      # whose original record is not established, across every volume.
      def pending(database)
        volumes = @ledger.databases.fetch(database.to_s)
        volumes.each_index.flat_map do |volume|
          segments(database, volume).reject(&:determined?)
        end
      end

      # Rows of one volume collapsed into segments; unchanged runs of
      # consecutive original rows stay one segment.
      def segments(database, volume)
        correspondence(database, volume).each_with_object([]) do |report, result|
          last = result.last
          if last&.mergeable?(report)
            last << report
          else
            result << Segment.new(database.to_s, volume, report)
          end
        end
      end

      # 待核 query for one old row: its candidates plus up to +witnesses+
      # complete histories that read back every volume.
      def verify(database, volume:, row:, witnesses: 2)
        report = correspondence(database, volume)[row]
        raise ArgumentError, "no row #{row} in volume #{volume}" unless report

        Verification.new(database.to_s, volume, row, report.candidates, @courses.first(witnesses))
      end
    end
  end
end
