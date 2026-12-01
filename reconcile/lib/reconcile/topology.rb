require_relative "loader"

module Reconcile
  class TopologyResolver
    OUTCOME_A = "A"
    OUTCOME_B = "B"
    OUTCOME_NONE = "N"

    def initialize(bundle)
      @bundle = bundle
      @topology = bundle.topology
      raise InputError, "交接包缺少 topology.json" if @topology.nil?

      @routes = @topology["routes"] || []
      @steps = @topology["steps"] || []
      @constraints = @topology["ordering_constraints"] || []
      @queues = (@topology["queues"] || []).each_with_object({}) do |queue, memo|
        memo[queue["id"]] = queue
      end
      @coverage_windows = bundle.windows.select { |window| bundle.publisher_coverage_windows.include?(window["id"]) }
      @domain_start_ms = @coverage_windows.map { |window| TimeParse.iso8601_ms(window["start"]) }.compact.min
      @domain_end_ms = @coverage_windows.map { |window| TimeParse.iso8601_ms(window["end"]) }.compact.max
      @attempts = bundle.attempts
      @attempt_points = @attempts.map { |attempt| { "attempt_id" => attempt["attempt_id"], "ms" => TimeParse.iso8601_ms(attempt["published_at"]), "iso" => attempt["published_at"] } }
      build_grid
    end

    def resolve
      uncertain_steps = @steps.select { |step| step["receipt"].nil? || step["receipt"]["at"].nil? }
      anchored_steps = @steps.reject { |step| step["receipt"].nil? || step["receipt"]["at"].nil? }
      validate_anchored_constraints!(anchored_steps)

      assignments = enumerate_assignments(uncertain_steps)
      worlds = assignments.filter_map { |assignment| build_world(assignment) }
      worlds.each_with_index { |world, index| world["world_id"] = "TW-%03d" % (index + 1) }

      {
        "domain_window_ids" => @coverage_windows.map { |window| window["id"] },
        "grid_boundaries" => @points.map { |point| { "ms" => point[:ms], "iso" => point[:iso] } },
        "slots" => @slots.map { |slot| slot_without_internal(slot) },
        "uncertain_step_ids" => uncertain_steps.map { |step| step["step_id"] },
        "anchored_step_ids" => anchored_steps.map { |step| step["step_id"] },
        "worlds_total" => worlds.size,
        "worlds" => worlds
      }
    end

    def route_by_id
      @routes.each_with_object({}) { |route, memo| memo[route["id"]] = route }
    end

    def queue_for_route(route)
      @queues[route["queue_id"]]
    end

    private

    def build_grid
      raw_points = []
      raw_points << { ms: @domain_start_ms, iso: @coverage_windows.first&.[]("start") } if @domain_start_ms
      raw_points << { ms: @domain_end_ms, iso: @coverage_windows.last&.[]("end") } if @domain_end_ms
      @attempt_points.each { |point| raw_points << { ms: point["ms"], iso: point["iso"] } }
      @steps.each do |step|
        raw_points << { ms: TimeParse.iso8601_ms(step["declared_at"]), iso: step["declared_at"] } if step["declared_at"]
        receipt_at = step.dig("receipt", "at")
        raw_points << { ms: TimeParse.iso8601_ms(receipt_at), iso: receipt_at } if receipt_at
      end

      @points = raw_points.compact.sort_by { |point| point[:ms] }.uniq { |point| point[:ms] }

      @slots = []
      @slots << { id: "slot-before-first", order: 0, kind: "before", rep_ms: @points.first[:ms] - 1000,
                  interval_iso: [nil, @points.first[:iso]] }
      (@points.size - 1).times do |index|
        lower = @points[index]
        upper = @points[index + 1]
        @slots << {
          id: "slot-gap-%02d" % index,
          order: index + 1,
          kind: "gap",
          lower_ms: lower[:ms],
          upper_ms: upper[:ms],
          rep_ms: (lower[:ms] + upper[:ms]) / 2,
          interval_iso: [lower[:iso], upper[:iso]]
        }
      end
      @slots << { id: "slot-after-last", order: @points.size, kind: "after", rep_ms: @points.last[:ms] + 1000,
                  interval_iso: [@points.last[:iso], nil], outside_domain: true }
    end

    def slot_for_time_lower_bound(declared_ms)
      declared_point_index = @points.find_index { |point| point[:ms] == declared_ms }
      @slots.select do |slot|
        case slot[:kind].to_s
        when "gap"
          gap_index = slot[:order] - 1
          declared_point_index.nil? || gap_index >= declared_point_index
        when "after"
          true
        else
          false
        end
      end
    end

    def enumerate_assignments(uncertain_steps)
      choices = uncertain_steps.to_h do |step|
        declared_ms = TimeParse.iso8601_ms(step["declared_at"])
        [step["step_id"], slot_for_time_lower_bound(declared_ms)]
      end

      ids = uncertain_steps.map { |step| step["step_id"] }
      return [{}] if ids.empty?

      product = [{}]
      ids.each do |step_id|
        next_product = []
        product.each do |assignment|
          choices[step_id].each do |slot|
            next_product << assignment.merge(step_id => slot)
          end
        end
        product = next_product
      end
      product.select { |assignment| constraints_satisfied?(assignment) }
    end

    def event_order_key(step, assignment)
      if step["receipt"] && step["receipt"]["at"]
        return { kind: :point, ms: TimeParse.iso8601_ms(step["receipt"]["at"]), slot_order: nil }
      end

      slot = assignment[step["step_id"]]
      { kind: :slot, ms: slot[:rep_ms], slot_order: slot[:order], slot: slot }
    end

    def constraints_satisfied?(assignment)
      @constraints.all? do |constraint|
        earlier_step = @steps.find { |step| step["step_id"] == constraint["earlier_step"] }
        later_step = @steps.find { |step| step["step_id"] == constraint["later_step"] }
        next false unless earlier_step && later_step

        earlier_key = event_order_key(earlier_step, assignment)
        later_key = event_order_key(later_step, assignment)
        return true if same_slot_variable_pair?(earlier_key, later_key)

        earlier_key[:ms] < later_key[:ms]
      end
    end

    def same_slot_variable_pair?(left, right)
      left[:kind] == :slot && right[:kind] == :slot && left[:slot_order] == right[:slot_order]
    end

    def validate_anchored_constraints!(anchored_steps)
      @constraints.each do |constraint|
        earlier_step = anchored_steps.find { |step| step["step_id"] == constraint["earlier_step"] }
        later_step = anchored_steps.find { |step| step["step_id"] == constraint["later_step"] }
        next unless earlier_step && later_step

        earlier_ms = TimeParse.iso8601_ms(earlier_step["receipt"]["at"])
        later_ms = TimeParse.iso8601_ms(later_step["receipt"]["at"])
        raise EvidenceConflict, "先后约束与回执时间矛盾: #{constraint["constraint_id"]}" if earlier_ms >= later_ms
      end
    end

    def build_world(assignment)
      placements = {}
      assignment.each do |step_id, slot|
        step = @steps.find { |item| item["step_id"] == step_id }
        placements[step_id] = {
          "slot_id" => slot[:id],
          "slot_kind" => slot[:kind].to_s,
          "representative_at_ms" => slot[:rep_ms],
          "interval_from" => slot[:interval_iso][0],
          "interval_to" => slot[:interval_iso][1],
          "outside_domain" => !!slot[:outside_domain],
          "anchored" => false,
          "note" => "回执缺失：生效时刻只能定位到该相容槽位区间，槽位内具体时刻不可锚定"
        }
      end
      @steps.each do |step|
        next unless step["receipt"] && step["receipt"]["at"]

        placements[step["step_id"]] = {
          "slot_id" => "receipt-anchored",
          "slot_kind" => "receipt",
          "representative_at_ms" => TimeParse.iso8601_ms(step["receipt"]["at"]),
          "interval_from" => step["declared_at"],
          "interval_to" => step["receipt"]["at"],
          "outside_domain" => false,
          "anchored" => true,
          "receipt_evidence_id" => step["receipt"]["evidence_id"],
          "note" => "以连接回执 *-ok 时刻锚定生效"
        }
      end

      attempt_states = @attempt_points.map do |point|
        attempt = @attempts.find { |item| item["attempt_id"] == point["attempt_id"] }
        route_effective = effective_routes_at(point["ms"], placements)
        outcome = outcome_for(attempt, route_effective)
        {
          "attempt_id" => attempt["attempt_id"],
          "work_order_id" => attempt["work_order_id"],
          "work_order_label" => attempt["work_order_label"],
          "attempt_label" => attempt["attempt_label"],
          "published_at" => attempt["published_at"],
          "at_ms" => point["ms"],
          "route_effective" => route_effective,
          "outcome_code" => outcome["code"],
          "warehouse" => outcome["warehouse"],
          "queue_id" => outcome["queue_id"],
          "via_routes" => outcome["via_routes"],
          "routing_reason" => outcome["reason"]
        }
      end

      signature = attempt_states.map { |state| state["outcome_code"] }.join("-")
      {
        "placements" => placements,
        "attempt_states" => attempt_states,
        "signature" => signature
      }
    end

    def effective_routes_at(at_ms, placements)
      state = @routes.each_with_object({}) { |route, memo| memo[route["id"]] = false }
      events = @steps.map do |step|
        placement = placements[step["step_id"]]
        { step: step, effect_ms: placement["representative_at_ms"] }
      end.sort_by { |event| event[:effect_ms] }

      events.each do |event|
        next if event[:effect_ms] > at_ms

        route_id = event[:step]["route_id"]
        state[route_id] = event[:step]["op"] == "bind"
      end
      state
    end

    def outcome_for(attempt, route_effective)
      policy = @bundle.routing_policy
      main_group = policy["main_group"] || "main_a"
      backup_group = policy["backup_group"] || "backup_b"

      effective_routes = @routes.select { |route| route_effective[route["id"]] }
      main_routes = effective_routes.select { |route| route["group"] == main_group }
      backup_routes = effective_routes.select { |route| route["group"] == backup_group }

      if main_routes.any?
        queue = queue_for_route(main_routes.first)
        {
          "code" => OUTCOME_A,
          "warehouse" => queue&.[]("warehouse") || "A",
          "queue_id" => main_routes.first["queue_id"],
          "via_routes" => main_routes.map { |route| route["id"] },
          "reason" => "主路组 #{main_routes.map { |route| route["id"] }.join("、")} 有效；按冗余主路同一 A 队列只计一份"
        }
      elsif backup_routes.any?
        queue = queue_for_route(backup_routes.first)
        {
          "code" => OUTCOME_B,
          "warehouse" => queue&.[]("warehouse") || "B",
          "queue_id" => backup_routes.first["queue_id"],
          "via_routes" => backup_routes.map { |route| route["id"] },
          "reason" => "两条主路均失效，备用组 #{backup_routes.map { |route| route["id"] }.join("、")} 有效，投递到 B 仓"
        }
      else
        {
          "code" => OUTCOME_NONE,
          "warehouse" => nil,
          "queue_id" => nil,
          "via_routes" => [],
          "reason" => "主路全断且备用绑定在该时刻未生效，无任何队列可路由；mandatory 发件应产生 basic.return"
        }
      end
    end

    def slot_without_internal(slot)
      slot.reject { |key, _| key == :rep_ms }.merge("representative_at_ms" => slot[:rep_ms])
    end
  end
end
