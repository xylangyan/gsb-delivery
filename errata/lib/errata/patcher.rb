# frozen_string_literal: true

module Errata
  # A single correction target: one subfield occurrence inside one field
  # occurrence of one record.
  class Target
    attr_reader :record_index, :erratum_id, :field_tag, :field_occurrence,
      :subfield_code, :subfield_occurrence, :location

    def initialize(record_index, erratum_id, field_tag, field_occurrence,
      subfield_code, subfield_occurrence, location)
      @record_index = record_index
      @erratum_id = erratum_id
      @field_tag = field_tag
      @field_occurrence = field_occurrence
      @subfield_code = subfield_code
      @subfield_occurrence = subfield_occurrence
      @location = location
    end
  end

  # Picks one variant per erratum id (shared across every occurrence, in every
  # record) and rebuilds the affected records. Combinations are tried in
  # hand-off sheet order, highest-priority variant first, so the first feasible
  # combination is the deterministic winner.
  class Patcher
    Outcome = Struct.new(:choices, :built, :errors, keyword_init: true)

    # sheet:    PatchSheet
    # records:  Array of RawRecord (the whole tape, with tape_offset assigned)
    # targets:  Array of Target
    # anchors:  Hash record_index -> { starts: Set[int], ends: Set[int] }
    def initialize(sheet, records, targets, anchors)
      @sheet = sheet
      @records = records
      @targets = targets
      @anchors = anchors
    end

    # Returns the winning Outcome or raises NoFeasibleChoice carrying every
    # combination's rejection reasons.
    def run
      used_ids = @targets.map(&:erratum_id).uniq.sort_by { |id| @sheet.ids.index(id) }
      failures = []

      each_combination(used_ids) do |choices|
        outcome = evaluate(used_ids, choices)
        return outcome if outcome.errors.empty?

        failures << outcome
      end

      raise NoFeasibleChoice.new(used_ids, failures)
    end

    private

    # Index arrays vary the last (lowest-priority-order) id fastest, so the
    # earliest sheet id decides precedence first -- "逐项比较批准次序".
    def each_combination(ids)
      indices = Array.new(ids.length, 0)
      limits = ids.map { |id| @sheet[id].variants.length }

      loop do
        choices = ids.each_with_index.to_h { |id, i| [id, indices[i]] }
        yield choices
        break if indices.zip(limits).all? { |idx, limit| idx == limit - 1 }

        i = ids.length - 1
        while i >= 0
          indices[i] += 1
          break if indices[i] < limits[i]

          indices[i] = 0
          i -= 1
        end
      end
    end

    def evaluate(ids, choices)
      errors = []
      built = {}

      record_groups = @targets.group_by(&:record_index)
      record_groups.each do |record_index, group|
        record = @records.fetch(record_index)
        replacements = group.to_h { |target|
          [target.location, @sheet[target.erratum_id].pick(choices.fetch(target.erratum_id))]
        }
        anchor = @anchors.fetch(record_index, {starts: Set.new, ends: Set.new})
        begin
          rebuilt = record.rebuild(replacements, anchor.fetch(:starts, Set.new), anchor.fetch(:ends, Set.new))
          built[record_index] = rebuilt
        rescue Errata::Error => e
          errors << {"record_index" => record_index, "error_class" => e.class.name, "message" => e.message}
        end
      end

      Outcome.new(choices: ids.to_h { |id| [id, choices[id]] }, built: built, errors: errors)
    end
  end

  # Raised when no variant combination satisfies every signed-off requirement.
  # The aggregated reasons distinguish real slot overflows (which must never be
  # papered over with 0000) from layout/anchor violations.
  class NoFeasibleChoice < Error
    attr_reader :failures

    def initialize(ids, failures)
      @failures = failures
      lines = failures.map do |outcome|
        picked = outcome.choices.map { |id, idx| "#{id}=variant##{idx}" }.join(", ")
        reasons = outcome.errors.map { |e| "[record #{e["record_index"]}] #{e["error_class"]}: #{e["message"]}" }
        "  (#{picked}) -> #{reasons.join('; ')}"
      end
      super("no approved variant combination for #{ids.join(', ')} satisfies the signed layout:\n#{lines.join("\n")}")
    end
  end
end
