require "digest"
require "json"

module PgSync
  # Parsing helpers for row-count batches. No database state lives here, so
  # the same filter and receipt rules are easy to unit test.
  module WorkOrderPlanner
    DISALLOWED_CLAUSES = /(?:^|\s)(?:order\s+by|limit|offset|group\s+by|having|union|intersect|except|for\s+update)\b/i

    module_function

    # Existing pgsync accepts SQL beginning with WHERE, or a bare expression.
    # Row-count batching adds its own ORDER BY, so a caller-supplied order,
    # limit, or grouping cannot be combined reliably.
    def normalize_filter(sql)
      value = sql.to_s.strip
      return "" if value.empty?
      if DISALLOWED_CLAUSES.match?(value)
        raise Error, "Row batches do not support ORDER BY, LIMIT, GROUP BY, HAVING, set operations, or FOR UPDATE in the filter"
      end
      value.sub(/\Awhere\b/i, "").strip
    end

    def filter_clause(sql)
      value = normalize_filter(sql)
      value.empty? ? "" : " WHERE #{value}"
    end

    def parse_stores(value)
      value.to_s.split(",").map(&:strip).reject(&:empty?)
    end

    # A work order and table together identify one snapshot. Receipts are
    # deterministic so a retry after losing the receipt produces the same id.
    def receipt_id(work_order_id)
      "RCPT-#{Digest::SHA256.hexdigest(work_order_id.to_s)[0, 20]}"
    end

    def digest_lines(lines)
      digest = Digest::SHA256.new
      lines.each do |line|
        digest.update(line)
        digest.update("\n")
      end
      digest.hexdigest
    end
  end
end
