# frozen_string_literal: true

require "marcel"
require "marcel/loan_manifest/card_types"
require "marcel/loan_manifest/planner"

module Marcel
  module LoanManifest
    module Report
      module_function

      def render(result)
        if result.found?
          lines = ["Delivery list (#{result.assignments.size} item(s), total fee #{result.total_cost}):"]
          result.assignments.each do |assignment|
            item = assignment.item
            candidate = assignment.candidate
            receipt = assignment.receipt
            lines << "  #{item.id} (#{item.display_name}) -> #{candidate.path} [fee #{candidate.cost}]"
            lines << "    archive port actually read: #{receipt.declared_call_type}"
            lines << "    loan port actually read:    #{receipt.name_only_call_type}"
          end
          lines.join("\n")
        else
          lines = ["No complete delivery list is possible:"]
          result.diagnostics.each do |item_id, detail|
            item = detail[:item]
            lines << "  #{item_id} (#{item.display_name})"

            if detail[:passing].empty?
              lines << "    no permitted path earns an acceptable label at both ports"
            else
              unless detail[:occupied_passing].empty?
                lines << "    passable paths already occupied: #{detail[:occupied_passing].join(", ")}"
              end
              unless detail[:contention].empty?
                lines << "    passable paths shared with another original: #{detail[:contention].join(", ")}"
              end
            end

            detail[:rejected].each do |rejection|
              receipt = rejection[:receipt]
              lines << "    rejected #{rejection[:path]} (fee #{rejection[:cost]}): " \
                "archive read #{receipt.declared_call_type}, loan read #{receipt.name_only_call_type}"
              rejection[:port_failures].each do |failure|
                lines << "      port #{failure[:port]} needs #{failure[:required_type]} " \
                  "(#{failure[:mode]}), actually read #{failure[:actual_type]}"
              end
            end
          end
          lines.join("\n")
        end
      end
    end
  end
end
