# frozen_string_literal: true

module Zip
  module Package
    # Deterministic topological ordering that keeps local order where the
    # constraints allow it. Used for the central directory.
    module CentralOrder
      module_function

      def order(assignments, edges, priority: nil)
        by_key = assignments.to_h { |assignment| [assignment.key, assignment] }
        priority ||= assignments.each_with_index.to_h do |assignment, index|
          [assignment.key, index]
        end
        indegree = assignments.to_h { |assignment| [assignment.key, 0] }
        outgoing = Hash.new { |hash, key| hash[key] = [] }

        edges.each do |from, to|
          next unless indegree.key?(from) && indegree.key?(to)

          outgoing[from] << to
          indegree[to] += 1
        end

        ready = assignments.map(&:key).select { |key| indegree[key].zero? }
        ready.sort_by! { |key| priority.fetch(key, 0) }
        result = []
        until ready.empty?
          key = ready.shift
          result << by_key[key]
          outgoing[key].each do |target|
            indegree[target] -= 1
            if indegree[target].zero?
              ready << target
              ready.sort_by! { |candidate| priority.fetch(candidate, 0) }
            end
          end
        end
        return nil unless result.size == assignments.size

        result
      end
    end
  end
end
