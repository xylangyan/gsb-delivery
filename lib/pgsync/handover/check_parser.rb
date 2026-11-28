module PgSync
  module Handover
    # Extracts the NULL-related facts the planner needs from CHECK constraint
    # definitions. It understands the common forms used to express staging
    # rules; anything unparsed is left to the database when the plan runs.
    class CheckParser
      # Returns [hard_groups, max_null_checks] for one constraint definition,
      # e.g. "CHECK (num_nulls(a, b) <= 1)".
      def self.parse(definition, columns)
        new(definition, columns).parse
      end

      def initialize(definition, columns)
        @body = normalize(definition)
        @columns = columns
      end

      def parse
        hard = hard_groups
        max_null = max_null_checks
        [hard, max_null]
      end

      private

      def normalize(definition)
        text = definition.sub(/\ACHECK\s*/i, "").strip
        text = text[1..-2] if text.start_with?("(") && text.end_with?(")")
        text.downcase.gsub(/\s+/, " ")
      end

      def hard_groups
        groups = []

        is_not_null = @body.scan(/([\w"]+)\s+is\s+not\s+null/).flatten
        groups << is_not_null.uniq if is_not_null.any? && @body.gsub(/\s+/, " ").include?(" and ")

        null_or = @body.scan(/([\w"]+)\s+is\s+null/).flatten
        if @body.include?(" or ") && @body.include?("not") && null_or.any?
          groups << null_or.uniq
        end

        if (match = @body.match(/num_nonnulls\s*\(([^)]*)\)\s*(?:=|>=)\s*(\d+)/))
          cols = split_columns(match[1])
          count = match[2].to_i
          groups << cols if count >= cols.size
        end

        groups.select { |group| (group - @columns).empty? }.uniq
      end

      def max_null_checks
        checks = []

        if (match = @body.match(/num_nulls\s*\(([^)]*)\)\s*<=\s*(\d+)/))
          cols = split_columns(match[1])
          checks << {columns: cols, max: match[2].to_i} if known?(cols)
        end

        if (match = @body.match(/num_nonnulls\s*\(([^)]*)\)\s*>=\s*(\d+)/))
          cols = split_columns(match[1])
          checks << {columns: cols, max: cols.size - match[2].to_i} if known?(cols)
        end

        null_cols = @body.scan(/([\w"]+)\s+is\s+null/).flatten.uniq
        if null_cols.size > 1 && (match = @body.match(/<=\s*(\d+)/))
          cols = null_cols
          checks << {columns: cols, max: match[1].to_i} if known?(cols)
        end

        checks.uniq
      end

      def split_columns(text)
        text.split(",").map { |c| c.strip.gsub(/\A"|"\z/, "") }
      end

      def known?(cols)
        (cols - @columns).empty? && cols.any?
      end
    end
  end
end
