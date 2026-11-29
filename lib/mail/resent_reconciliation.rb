# encoding: utf-8
# frozen_string_literal: true

require 'mail/constants'
require 'mail/utilities'

module Mail
  # Reconciles the Resent-* trace fields of several gateway exports of the
  # same message against an ordered list of resend registrations.
  #
  # Every gateway export keeps one contiguous block of resent fields, with no
  # Received field or blank line separating individual resends.  A resend is
  # written in the order Resent-Date, Resent-From, Resent-To,
  # Resent-Message-ID, with at most one field of each kind per resend and at
  # least one field kept per resend.  A missing field means the export simply
  # has no evidence for it.
  #
  # Fields kept by different exports for the same resend are compared by their
  # parsed Mail values: dates by their actual instant, addresses by the ordered
  # address list Mail reads, message IDs by the parsed ID.  The same address or
  # ID may occur in different resends and dates may appear out of order.
  #
  # Entry point:
  #
  #   report = Mail.reconcile_resent([mail_a, mail_b, mail_c], %w[R1 R2 R3])
  #
  # See ResentReconciliation::Report for the query methods.
  module ResentReconciliation
    # The four field names that participate in reconciliation, in the order a
    # gateway writes them for one resend.
    FIELD_TYPES = %w[Resent-Date Resent-From Resent-To Resent-Message-ID].freeze

    # Reconciliation status of a single parsed field.
    # :determined - every viable grouping assigns it to one registration
    # :ambiguous  - more than one registration remains possible
    # :unmatched  - no joint grouping can place it (exports incompatible)
    module Status
      DETERMINED = :determined
      AMBIGUOUS  = :ambiguous
      UNMATCHED  = :unmatched
    end

    # One physical Resent-* field found in one export, with its byte range in
    # the original message (folding continuation lines and original line
    # breaks included).
    class FieldRecord
      attr_reader :copy_index, :segment, :field, :field_type, :value,
                  :byte_range, :raw_text, :ordinal

      def initialize(copy_index, segment, ordinal, field, value, byte_range, raw_text)
        @copy_index = copy_index
        @segment = segment
        @ordinal = ordinal
        @field = field
        @field_type = field.name
        @value = value
        @byte_range = byte_range
        @raw_text = raw_text
      end

      # 1-based number of the export, as an archivist would cite it.
      def copy_number
        copy_index + 1
      end

      def inspect
        "#<#{self.class.name} copy=#{copy_number} #{@field_type} segment=#{segment} " \
          "bytes=#{byte_range[0]}...#{byte_range[1]} value=#{value.inspect}>"
      end
    end

    # The possible registrations for one field, plus its reconciliation status.
    class FieldAssignment
      attr_reader :record, :candidates, :status

      def initialize(record, candidates, status)
        @record = record
        @candidates = candidates
        @status = status
      end

      def determined?
        status == Status::DETERMINED
      end

      def ambiguous?
        status == Status::AMBIGUOUS
      end

      def unmatched?
        status == Status::UNMATCHED
      end

      def registration
        candidates.first if determined?
      end
    end

    # One complete way to assign every parsed field to a registration.  Each
    # registration maps to the FieldRecord objects attributed to it across all
    # exports.
    class Grouping
      def initialize(registration_to_records, registrations)
        @registrations = registrations
        @registration_to_records = registration_to_records
      end

      def registration_to_records
        @registration_to_records.transform_values(&:dup)
      end

      def records_for(registration)
        @registration_to_records.fetch(registration, []).dup
      end

      def registration_for(record)
        @registration_to_records.each do |registration, records|
          return registration if records.include?(record)
        end
        nil
      end

      def to_h
        registration_to_records
      end
    end

    # Description of why the exports cannot all be true at once.  +core+ holds
    # the smallest set of conflicting fields the search could isolate; +blocked+
    # names, per core field, the registrations it cannot take and the competing
    # fields that occupy them.
    class Incompatibility
      attr_reader :core, :blocked

      def initialize(core, blocked)
        @core = core
        @blocked = blocked
      end

      def message
        lines = ['Resent evidence across the exports cannot be reconciled simultaneously.']
        @blocked.each do |entry|
          record = entry[:field]
          blockers = entry[:blockers].map do |blocker|
            "copy #{blocker[:field].copy_number} #{blocker[:field].field_type} " \
              "#{blocker[:field].value.inspect} -> #{blocker[:registration].inspect}"
          end
          lines << "copy #{record.copy_number} #{record.field_type} #{record.value.inspect} " \
                   "is blocked from #{entry[:blocked_registrations].inspect} by: " \
                   "#{blockers.join('; ')}"
        end
        lines.join("\n")
      end
    end

    class << self
      # Parses every export and builds a reconciliation against +registrations+,
      # an ordered array of registration identifiers (top of the original
      # message first).  +messages+ may contain Mail::Message objects or raw
      # message strings.
      def build(messages, registrations)
        raise ArgumentError, 'registrations must be a non-empty ordered array' if registrations.nil? || registrations.empty?
        if registrations.uniq.size != registrations.size
          raise ArgumentError, 'registration identifiers must be unique'
        end

        parser = Parser.new(registrations)
        messages.each_with_index do |message, index|
          message = Mail.new(message) unless message.is_a?(Mail::Message)
          parser.add_copy(index, message)
        end
        Solver.new(parser).solve
      end
    end

    # Extracts typed field records and physical byte ranges from one export.
    class Parser
      attr_reader :records, :copies, :registrations, :missing_fields

      def initialize(registrations)
        @registrations = registrations
        @records = []
        @copies = []
        @missing_fields = {}
      end

      def add_copy(copy_index, message)
        raw = message.raw_source.to_s
        header = header_text(raw)
        raw_fields = scan_raw_fields(header)
        typed = typed_fields(raw_fields, header)
        align(copy_index, typed)
        @copies << copy_index
      end

      private

      def header_text(raw)
        separator = raw.match(/\r?\n\r?\n/)
        separator ? raw[0, separator.begin(0)] : raw
      end

      # Walks the physical header lines, keeping folding continuation lines
      # (a line beginning with SPACE or HTAB) attached to their field and
      # recording the byte range of every field including its final line break.
      # Scanning runs on a binary copy so positions are true byte offsets.
      def scan_raw_fields(header)
        entries = []
        binary = header.b
        pattern = /(?:[^\r\n]*(?:\r?\n[ \t][^\r\n]*)*)\r?\n?/
        position = 0
        while position < binary.bytesize
          matched = pattern.match(binary, position)
          break if matched.nil?
          start_pos = position
          finish_pos = matched.end(0)
          if finish_pos == start_pos
            position += 1
            next
          end
          position = finish_pos
          text = binary.byteslice(start_pos, finish_pos - start_pos)
          next if text.start_with?(' ', "\t")
          name = /\A([^\s:][^:]*?):/.match(text)
          next unless name
          entries << {
            'name' => name[1].strip,
            'start' => start_pos,
            'finish' => finish_pos
          }
        end
        entries
      end

      # Keeps only the four resent field kinds (in physical order; Mail's
      # FieldList would collapse repeated singular fields such as Resent-From),
      # parses each one independently and splits them into blocks.  A new block
      # starts whenever the cyclic field order (Date -> From -> To ->
      # Message-ID) moves backwards.
      def typed_fields(raw_fields, header)
        resent = raw_fields.select { |entry| FIELD_TYPES.any? { |name| name.casecmp(entry['name']).zero? } }
        blocks = []
        current = []
        last_rank = -1
        resent.each do |entry|
          rank = FIELD_TYPES.index { |name| name.casecmp(entry['name']).zero? }
          if !current.empty? && rank <= last_rank
            blocks << current
            current = []
          end
          current << [rank, entry]
          last_rank = rank
        end
        blocks << current unless current.empty?

        ordinal_per_type = Hash.new(0)
        blocks.flat_map.with_index do |block, segment|
          block.map do |rank, entry|
            field_type = FIELD_TYPES[rank]
            ordinal = ordinal_per_type[field_type]
            ordinal_per_type[field_type] += 1
            raw_text = header.byteslice(entry['start'], entry['finish'] - entry['start'])
            field = Mail::Field.parse(raw_text)
            [segment, field, extract_value(field), ordinal, entry, raw_text]
          end
        end
      end

      def extract_value(field)
        case field.name
        when 'Resent-Date' then field.date_time
        when 'Resent-From', 'Resent-To' then field.addresses.to_a
        when 'Resent-Message-ID' then field.message_id
        end
      rescue StandardError
        nil
      end

      def align(copy_index, typed)
        typed.each do |segment, field, value, ordinal, entry, raw_text|
          range = [entry['start'], entry['finish']]
          @records << FieldRecord.new(copy_index, segment, ordinal, field,
                                      value, range, raw_text)
        end
        present = typed.map { |_, field, _, _, _, _| field.name }.uniq
        @missing_fields[copy_index] = FIELD_TYPES.reject { |name| present.include?(name) }
      end
    end

    # Union-find over field records joined into one equality component.
    class UnionFind
      def initialize(size)
        @parent = (0...size).to_a
      end

      def union(left, right)
        left_root = find(left)
        right_root = find(right)
        @parent[right_root] = left_root unless left_root == right_root
      end

      def find(node)
        @parent[node] = find(@parent[node]) unless @parent[node] == node
        @parent[node]
      end

      def groups
        grouped = {}
        @parent.each_index do |node|
          (grouped[find(node)] ||= []) << node
        end
        grouped.values
      end
    end

    # Builds the constraint model and answers all reconciliation queries.
    class Solver
      GROUPING_LIMIT = 100

      attr_reader :records, :registrations, :components, :incompatibility

      def initialize(parser)
        @parser = parser
        @records = parser.records
        @registrations = parser.registrations
        @size = registrations.size
      end

      def solve
        build_components
        build_constraints
        @solutions = enumerate_solutions(GROUPING_LIMIT)
        if @solutions.empty?
          explain_incompatibility
          @status = :incompatible
          freeze_unmatched
        else
          @status = :ok
          freeze_assignments
        end
        Report.new(self)
      end

      # Checks a joint claim (FieldRecord => registration id).  When
      # +need_grouping+ is false returns true/false; otherwise returns one
      # satisfying Grouping or nil.
      def query_claim(claim, need_grouping)
        fixed = map_claim_to_components(claim)
        return nil if fixed.nil?
        domains = initial_domains
        fixed.each do |component_index, registration_index|
          return nil unless domains[component_index].include?(registration_index)
          domains[component_index] = [registration_index]
        end
        solution = first_solution({}, domains)
        return nil if solution.nil?
        return true unless need_grouping
        build_grouping(solution)
      end

      def report_data
        {
          status: @status,
          registrations: @registrations,
          records: @records,
          assignments: @assignments,
          groupings: @status == :ok ? build_all_groupings : [],
          incompatibility: @incompatibility,
          missing: @parser.missing_fields
        }
      end

      private

      Component = Struct.new(:records, :domain)

      def build_components
        union = UnionFind.new(@records.size)

        # Fields inside one resent block always describe the same resend, so
        # they are joined unconditionally.
        @records.group_by { |record| [record.copy_index, record.segment] }.each_value do |group|
          first = @records.index(group.first)
          group.drop(1).each { |record| union.union(first, @records.index(record)) }
        end

        # Equal parsed values join same-typed fields across different exports.
        @records.each_with_index do |record, index|
          @records[(index + 1)..].each_with_index do |other, offset|
            other_index = index + 1 + offset
            next unless record.field_type == other.field_type
            next if record.copy_index == other.copy_index
            union.union(index, other_index) if values_equal?(record.value, other.value)
          end
        end

        @components = union.groups.map do |member_indexes|
          members = member_indexes.map { |index| @records[index] }
          domain = members.map { |record| individual_domain(record) }
                         .reduce(registration_indices, &:&)
          Component.new(members, domain)
        end
        @component_of = {}
        @components.each_with_index do |component, index|
          component.records.each { |record| @component_of[record.object_id] = index }
        end
      end

      # Registrations a field could take using only its export's block order,
      # ignoring every other export: earlier blocks need earlier registrations
      # and later blocks need later ones.
      def individual_domain(record)
        block_count = @records.select { |other| other.copy_index == record.copy_index }
                              .map(&:segment).max.to_i + 1
        trailing = block_count - record.segment - 1
        (record.segment...(@size - trailing)).to_a
      end

      def build_constraints
        @neq = Array.new(@components.size) { [] }
        @lt = []

        add_same_type_inequalities
        add_block_ordering
      end

      # Same-typed fields with different parsed values cannot share a
      # registration.  Fields in one block were already merged, so same-block
      # pairs never reach this as separate components.
      def add_same_type_inequalities
        @records.group_by(&:field_type).each_value do |group|
          group.each_with_index do |record, index|
            group[(index + 1)..].each do |other|
              next if record.copy_index != other.copy_index &&
                      values_equal?(record.value, other.value)
              link_inequality(record, other)
            end
          end
        end
      end

      # Every field of an earlier block must sit strictly below every field of
      # a later block within the same export.
      def add_block_ordering
        @records.group_by(&:copy_index).each_value do |group|
          blocks = group.group_by(&:segment).sort_by(&:first)
          blocks.each_cons(2) do |(_, lower), (_, upper)|
            lower_components = lower.map { |record| component_index(record) }.uniq
            upper_components = upper.map { |record| component_index(record) }.uniq
            lower_components.product(upper_components).each do |left, right|
              next if left == right
              @lt << [left, right] unless @lt.include?([left, right])
            end
          end
        end
      end

      def link_inequality(record, other)
        left = component_index(record)
        right = component_index(other)
        return if left == right
        @neq[left] << right unless @neq[left].include?(right)
        @neq[right] << left unless @neq[right].include?(left)
      end

      def component_index(record)
        @component_of.fetch(record.object_id)
      end

      def values_equal?(left, right)
        return false if left.nil? || right.nil?
        left == right
      end

      def registration_indices
        (0...@size).to_a
      end

      def enumerate_solutions(limit)
        found = []
        seen = {}
        backtrack({}, initial_domains, found, seen, limit)
        found
      end

      def initial_domains
        @components.map { |component| component.domain.dup }
      end

      def backtrack(assignment, domains, found, seen, limit)
        return if found.size >= limit
        index = choose_component(assignment, domains)
        if index.nil?
          key = @records.map { |record| assignment[component_index(record)] }
          unless seen.key?(key)
            seen[key] = true
            found << assignment.dup
          end
          return
        end

        domains[index].sort.each do |registration_index|
          next unless viable?(index, registration_index, assignment)
          reduced = forward_check(index, registration_index, assignment, domains)
          next if reduced.nil?
          assignment[index] = registration_index
          backtrack(assignment, reduced, found, seen, limit)
          assignment.delete(index)
        end
      end

      def choose_component(assignment, domains)
        domains.each_index.reject { |index| assignment.key?(index) }
               .min_by do |index|
                 [domains[index].size,
                  -@neq[index].size,
                  @components[index].records.first.segment,
                  index]
               end
      end

      def viable?(index, registration_index, assignment)
        @neq[index].each do |other|
          return false if assignment[other] == registration_index
        end
        @lt.each do |left, right|
          if left == index && assignment.key?(right) && registration_index >= assignment[right]
            return false
          end
          if right == index && assignment.key?(left) && registration_index <= assignment[left]
            return false
          end
        end
        true
      end

      def forward_check(index, registration_index, assignment, domains)
        reduced = domains.map(&:dup)
        reduced[index] = [registration_index]
        @components.each_index do |other|
          next if other == index || assignment.key?(other)
          reduced[other].delete(registration_index) if @neq[index].include?(other)
          @lt.each do |left, right|
            if left == index && other == right
              reduced[other].reject! { |value| value <= registration_index }
            elsif right == index && other == left
              reduced[other].reject! { |value| value >= registration_index }
            end
          end
          return nil if reduced[other].empty?
        end
        reduced
      end

      def freeze_assignments
        @assignments = @records.map do |record|
          index = component_index(record)
          values = @solutions.map { |solution| solution[index] }.uniq
          status = values.size == 1 ? Status::DETERMINED : Status::AMBIGUOUS
          FieldAssignment.new(record, values.map { |registration_index| @registrations[registration_index] }, status)
        end
      end

      def freeze_unmatched
        @assignments = @records.map do |record|
          FieldAssignment.new(record, [], Status::UNMATCHED)
        end
      end

      def explain_incompatibility
        core_components = find_minimal_core
        core = core_components.flat_map(&:records)
        @incompatibility = Incompatibility.new(core, core.map { |record| build_blocked_entry(record) }
                                                          .reject { |entry| entry[:blocked_registrations].empty? })
      end

      # Removes components one at a time while the remaining model stays
      # unsolvable, leaving a small irreducible conflicting core.
      def find_minimal_core
        active = @components.dup
        @components.each do |component|
          trial = active - [component]
          active -= [component] unless solvable_with?(trial)
        end
        active
      end

      def solvable_with?(components)
        mapping = {}
        components.each_with_index { |component, index| mapping[@components.index(component)] = index }
        neq = Array.new(components.size) { [] }
        @neq.each_with_index do |neighbors, index|
          next unless mapping.key?(index)
          neighbors.each do |other|
            next unless mapping.key?(other)
            neq[mapping[index]] << mapping[other]
          end
        end
        lt = @lt.map do |left, right|
          next unless mapping.key?(left) && mapping.key?(right)
          [mapping[left], mapping[right]]
        end.compact.uniq
        domains = components.map { |component| component.domain.dup }
        !first_solution({}, domains, neq, lt).nil?
      end

      def first_solution(assignment, domains, neq = @neq, lt = @lt)
        index = domains.each_index.reject { |candidate| assignment.key?(candidate) }
                            .min_by { |candidate| [domains[candidate].size, candidate] }
        return assignment if index.nil?
        domains[index].sort.each do |registration_index|
          next if neq[index].any? { |other| assignment[other] == registration_index }
          next if ordering_violated?(index, registration_index, assignment, lt)
          reduced = domains.map(&:dup)
          reduced[index] = [registration_index]
          domains.each_index do |other|
            next if other == index || assignment.key?(other)
            reduced[other].delete(registration_index) if neq[index].include?(other)
          end
          next if reduced.any?(&:empty?)
          assignment[index] = registration_index
          result = first_solution(assignment, reduced, neq, lt)
          return result if result
          assignment.delete(index)
        end
        nil
      end

      def ordering_violated?(index, registration_index, assignment, lt)
        lt.any? do |left, right|
          (left == index && assignment.key?(right) && registration_index >= assignment[right]) ||
            (right == index && assignment.key?(left) && registration_index <= assignment[left])
        end
      end

      # For each registration the core record could structurally take, removes
      # its component and solves the remaining evidence: the registration is
      # blocked when every remaining solution forces a competing field onto it.
      # Same-block peers are reported separately.
      def build_blocked_entry(record)
        component = @components[component_index(record)]
        remaining_components = @components - [component]
        return { field: record, blocked_registrations: [], blockers: [] } if remaining_components.empty?

        mapping = {}
        remaining_components.each_with_index { |other, index| mapping[@components.index(other)] = index }
        neq = Array.new(remaining_components.size) { [] }
        @neq.each_with_index do |neighbors, index|
          next unless mapping.key?(index)
          neighbors.each do |other|
            neq[mapping[index]] << mapping[other] if mapping.key?(other)
          end
        end
        lt = @lt.map do |left, right|
          next unless mapping.key?(left) && mapping.key?(right)
          [mapping[left], mapping[right]]
        end.compact.uniq
        domains = remaining_components.map { |other| other.domain.dup }
        remaining_solutions = collect_solutions({}, domains, neq, lt, GROUPING_LIMIT)

        blocked_registrations = []
        blockers = []

        if remaining_solutions.empty?
          component.domain.each do |registration_index|
            blocked_registrations << @registrations[registration_index]
            remaining_components.each do |other|
              other.records.each { |occupant| blockers << { field: occupant, registration: @registrations[registration_index] } }
            end
          end
        else
          component.domain.each do |registration_index|
            occupying_solutions = remaining_solutions.select do |solution|
              solution.value?(registration_index)
            end
            next unless occupying_solutions.size == remaining_solutions.size
            blocked_registrations << @registrations[registration_index]
            occupying_solutions.each do |solution|
              solution.select { |_, value| value == registration_index }.keys.each do |occupant_index|
                remaining_components[occupant_index].records.each do |occupant|
                  blockers << { field: occupant, registration: @registrations[registration_index] }
                end
              end
            end
          end
        end

        @records.each do |other|
          next if other.equal?(record)
          next unless other.copy_index == record.copy_index && other.segment == record.segment
          individual_domain(other).each do |registration_index|
            next if component.domain.include?(registration_index)
            blocked_registrations << @registrations[registration_index]
            blockers << { field: other, registration: @registrations[registration_index] }
          end
        end

        {
          field: record,
          blocked_registrations: blocked_registrations.uniq,
          blockers: blockers.uniq
        }
      end

      # Enumerates solutions of an arbitrary sub-model (used for claim checks
      # and incompatibility analysis).
      def collect_solutions(assignment, domains, neq, lt, limit)
        found = []
        search = lambda do |current|
          return if found.size >= limit
          index = domains.each_index.reject { |candidate| current.key?(candidate) }
                               .min_by { |candidate| [domains[candidate].size, candidate] }
          if index.nil?
            found << current.dup
            return
          end
          domains[index].sort.each do |registration_index|
            next if neq[index].any? { |other| current[other] == registration_index }
            next if ordering_violated?(index, registration_index, current, lt)
            reduced = domains.map(&:dup)
            reduced[index] = [registration_index]
            domains.each_index do |other|
              next if other == index || current.key?(other)
              reduced[other].delete(registration_index) if neq[index].include?(other)
            end
            next if reduced.any?(&:empty?)
            current[index] = registration_index
            search.call(current)
            current.delete(index)
          end
        end
        search.call(assignment)
        found
      end

      def map_claim_to_components(claim)
        fixed = {}
        claim.each do |record, registration|
          registration_index = @registrations.index(registration)
          return nil if registration_index.nil?
          component = component_index(record)
          return nil if fixed.key?(component) && fixed[component] != registration_index
          fixed[component] = registration_index
        end
        fixed
      end

      def build_all_groupings
        @solutions.map { |solution| build_grouping(solution) }
      end

      def build_grouping(solution)
        mapping = Hash.new { |hash, key| hash[key] = [] }
        @records.each do |record|
          registration_index = solution[component_index(record)]
          mapping[@registrations[registration_index]] << record
        end
        Grouping.new(mapping, @registrations)
      end
    end

    # Public answer object returned by Mail.reconcile_resent.
    class Report
      attr_reader :registrations

      def initialize(solver)
        @solver = solver
        data = solver.report_data
        @status = data[:status]
        @registrations = data[:registrations]
        @records = data[:records]
        @assignments = data[:assignments]
        @groupings = data[:groupings]
        @incompatibility = data[:incompatibility]
        @missing = data[:missing]
      end

      # :ok when at least one joint grouping exists, :incompatible otherwise.
      def status
        @status
      end

      def compatible?
        @status == :ok
      end

      def incompatible?
        @status == :incompatible
      end

      def incompatibility
        @incompatibility
      end

      # Every parsed field record across every export, in parse order.
      def field_records
        @records.dup
      end

      # Field records belonging to one export (0-based copy index).
      def field_records_for_copy(copy_index)
        @records.select { |record| record.copy_index == copy_index }
      end

      # Field type names completely absent from an export (0-based copy index).
      def missing_fields(copy_index)
        (@missing[copy_index] || []).dup
      end

      # Assignment details (candidates and status) for one field record.
      def assignment_for(record)
        @assignments.find { |assignment| assignment.record.equal?(record) }
      end

      # Field records whose registration is not uniquely determined, or the
      # conflicting core records when the exports are incompatible.
      def disputed_records
        if incompatible?
          @incompatibility.core.dup
        else
          @assignments.select(&:ambiguous?).map(&:record)
        end
      end

      def determined_records
        return [] if incompatible?
        @assignments.select(&:determined?).map(&:record)
      end

      # All distinct joint groupings covering every parsed copy.  Capped to
      # avoid materializing huge backlogs; use grouping_for for targeted claims.
      def groupings
        @groupings.dup
      end

      # True when the claimed field-to-registration mapping can hold jointly
      # with all copies.  Keys are FieldRecord objects, values registration ids.
      def workable_claim?(claim)
        @solver.query_claim(claim, false) == true
      end

      # Returns one Grouping satisfying the claim, or nil when impossible.
      def grouping_for(claim)
        @solver.query_claim(claim, true)
      end
    end
  end

  class << self
    # Reconciles resent fields of several gateway exports against an ordered
    # list of resend registrations.  See Mail::ResentReconciliation.
    def reconcile_resent(messages, registrations)
      ResentReconciliation.build(messages, registrations)
    end
  end
end
