require_relative "topology"

module Reconcile
  class Engine
    HARD_CHECK_KINDS = %w[queue_account return_count matched_return].freeze

    def self.run(bundle, now: Time.now)
      new(bundle).build_result(now)
    end

    def initialize(bundle)
      @bundle = bundle
      @resolution = TopologyResolver.new(bundle).resolve
    end

    def build_result(now)
      result = {
        "schema" => "gsb-reconcile/result-v1",
        "case_id" => @bundle.case_id,
        "title" => @bundle.title,
        "generated_at" => now.iso8601,
        "inputs" => @bundle.canonical_inputs,
        "publisher_attempts" => @bundle.attempts,
        "publisher_returns" => @bundle.returns,
        "overview" => build_overview,
        "windows" => @bundle.windows,
        "exchanges" => topology_data["exchanges"],
        "queues" => topology_data["queues"],
        "routes" => topology_data["routes"],
        "topology_steps" => topology_data["steps"],
        "ordering_constraints" => topology_data["ordering_constraints"],
        "topology_resolution" => summarize_resolution,
        "accounts" => classify_accounts,
        "processes" => processes,
        "attribution" => attribution,
        "warehouse_reconciliation" => build_warehouse_reconciliation,
        "gaps" => build_gaps,
        "coverage_notes" => build_coverage_notes,
        "incremental" => nil
      }
      result["headline"] = build_headline(result)
      result
    end

    private

    def processes
      @processes ||= build_processes
    end

    def attribution
      @attribution ||= build_attribution
    end

    def topology_data
      @bundle.topology || { "exchanges" => [], "queues" => [], "routes" => [], "steps" => [], "ordering_constraints" => [] }
    end

    def build_overview
      attempts = @bundle.attempts
      returns = @bundle.returns
      acks = attempts.count { |attempt| attempt.dig("confirm", "status") == "ack" }
      bodies = attempts.map { |attempt| attempt["body_sha256"] }.uniq
      {
        "attempt_count" => attempts.size,
        "work_order_count" => attempts.map { |attempt| attempt["work_order_id"] }.uniq.size,
        "confirm_ack_count" => acks,
        "confirm_non_ack" => attempts.reject { |attempt| attempt.dig("confirm", "status") == "ack" }.map { |attempt| attempt["attempt_id"] },
        "returns_total" => returns.size,
        "returns_matched_attempt" => returns.count { |item| !item["matched_attempt_id"].nil? },
        "returns_unmatched_attempt" => returns.count { |item| item["matched_attempt_id"].nil? },
        "identical_body_sha256" => bodies.size == 1 ? bodies.first : nil,
        "body_distinct_count" => bodies.size,
        "note" => "确认成功只表示 Broker 受理发布；mandatory 消息不可路由时仍会先 ack 再回 basic.return，因此确认不能证明入队"
      }
    end

    def summarize_resolution
      {
        "domain_window_ids" => @resolution["domain_window_ids"],
        "uncertain_step_ids" => @resolution["uncertain_step_ids"],
        "anchored_step_ids" => @resolution["anchored_step_ids"],
        "worlds_total" => @resolution["worlds_total"],
        "worlds" => @resolution["worlds"].map do |world|
          {
            "world_id" => world["world_id"],
            "signature" => world["signature"],
            "placements" => world["placements"],
            "attempt_states" => world["attempt_states"]
          }
        end
      }
    end

    def classify_accounts
      coverage = @bundle.publisher_coverage_windows
      adopted = []
      excluded = []
      aggregate_only = []

      @bundle.accounts.each do |account|
        record = account.merge("handoff_id" => account["handoff_id"])
        if account["verified"] == true && coverage.include?(account["window_id"])
          adopted << record
        elsif account["verified"] == true
          aggregate_only << record
        else
          excluded << record
        end
      end

      {
        "adopted_constraints" => adopted,
        "excluded_unverified" => excluded,
        "aggregate_only_no_publisher_coverage" => aggregate_only,
        "rule" => "队列账只对实际覆盖且独立验过、且发件摘录覆盖该窗的窗口作为逐件归属约束；未验账不生效；已验但无发件摘录的区间只登记仓级总量"
      }
    end

    def adopted_accounts
      classify_accounts["adopted_constraints"]
    end

    def window_id_for_ms(ms)
      window = @bundle.windows.find do |item|
        start_ms = TimeParse.iso8601_ms(item["start"])
        end_ms = TimeParse.iso8601_ms(item["end"])
        start_ms && end_ms && ms >= start_ms && ms <= end_ms
      end
      window&.[]("id")
    end

    def build_processes
      evaluations = @resolution["worlds"].map { |world| evaluate_world(world) }
      feasible = evaluations.select { |evaluation| evaluation[:ok] }
      groups = feasible.group_by { |evaluation| evaluation[:signature] }

      groups.values.each_with_index.map do |evaluations, index|
        representative = evaluations.first
        world = representative[:world]
        process_id = "P%d" % (index + 1)
        deliveries = world["attempt_states"].map { |state| delivery_record(state, process_id) }
        return_assignments = build_return_assignments(world["attempt_states"])
        window_totals = build_window_totals(world["attempt_states"])
        {
          "process_id" => process_id,
          "title" => process_title(world["signature"], deliveries),
          "signature" => world["signature"],
          "world_ids" => evaluations.map { |evaluation| evaluation[:world]["world_id"] },
          "topology_world_count" => evaluations.size,
          "deliveries" => deliveries,
          "return_assignments" => return_assignments,
          "window_totals" => window_totals,
          "observation_checks" => representative[:checks],
          "timeline" => build_timeline(world, return_assignments)
        }
      end
    end

    def evaluate_world(world)
      checks = []
      states = world["attempt_states"]

      adopted_accounts.each do |account|
        window_attempts = states.select { |state| window_id_for_ms(state["at_ms"]) == account["window_id"] }
        actual = window_attempts.count { |state| state["outcome_code"] == account["warehouse"] }
        checks << {
          "check_id" => "ACCT-#{account["account_id"]}",
          "kind" => "queue_account",
          "severity" => "hard",
          "description" => "已验队列账 #{account["account_id"]}（窗口 #{account["window_id"]}，#{account["warehouse"]} 仓归档 #{account["archived_count"]} 件）",
          "expected" => account["archived_count"],
          "actual" => actual,
          "ok" => actual == account["archived_count"]
        }
      end

      returns = @bundle.returns
      matched_returns = returns.select { |item| !item["matched_attempt_id"].nil? }
      unmatched_returns = returns.select { |item| item["matched_attempt_id"].nil? }
      none_states = states.select { |state| state["outcome_code"] == "N" }

      matched_returns.each do |return_record|
        state = states.find { |item| item["attempt_id"] == return_record["matched_attempt_id"] }
        ok = !state.nil? && state["outcome_code"] == "N"
        checks << {
          "check_id" => "MATCHED-RET-#{return_record["return_id"]}",
          "kind" => "matched_return",
          "severity" => "hard",
          "description" => "有尝试号关联的返回 #{return_record["return_id"]} 对应 #{return_record["matched_attempt_id"]} 必须未入队",
          "expected" => "N",
          "actual" => state&.[]("outcome_code"),
          "ok" => ok
        }
      end

      expected_none = matched_returns.size + unmatched_returns.size
      checks << {
        "check_id" => "RETURN-COUNT",
        "kind" => "return_count",
        "severity" => "hard",
        "description" => "mandatory 发件的不可路由次数必须等于返回记录数（含无尝试号关联的 #{unmatched_returns.size} 条）",
        "expected" => expected_none,
        "actual" => none_states.size,
        "ok" => none_states.size == expected_none
      }

      attempts = @bundle.attempts
      ack_count = attempts.count { |attempt| attempt.dig("confirm", "status") == "ack" }
      checks << {
        "check_id" => "CONFIRM-ACK",
        "kind" => "confirm",
        "severity" => "info",
        "description" => "当班发布确认全部为 ack（确认≠入队）",
        "expected" => attempts.size,
        "actual" => ack_count,
        "ok" => ack_count == attempts.size
      }

      body_hashes = attempts.map { |attempt| attempt["body_sha256"] }.uniq
      checks << {
        "check_id" => "BODY-IDENTITY",
        "kind" => "body",
        "severity" => "info",
        "description" => "三份尝试正文哈希完全相同，不能按正文把归档件区分到工单",
        "expected" => 1,
        "actual" => body_hashes.size,
        "ok" => body_hashes.size == 1
      }

      hard_ok = checks.select { |check| HARD_CHECK_KINDS.include?(check["kind"]) }.all? { |check| check["ok"] }
      return { world: world, checks: checks, signature: world["signature"], ok: hard_ok }
    end

    def delivery_record(state, process_id)
      {
        "process_id" => process_id,
        "attempt_id" => state["attempt_id"],
        "work_order_id" => state["work_order_id"],
        "work_order_label" => state["work_order_label"],
        "attempt_label" => state["attempt_label"],
        "published_at" => state["published_at"],
        "outcome_code" => state["outcome_code"],
        "warehouse" => state["warehouse"],
        "queue_id" => state["queue_id"],
        "via_routes" => state["via_routes"],
        "routing_reason" => state["routing_reason"]
      }
    end

    def build_return_assignments(states)
      assignments = []
      linked_attempt_ids = []

      @bundle.returns.each do |return_record|
        matched_id = return_record["matched_attempt_id"]
        if matched_id
          state = states.find { |item| item["attempt_id"] == matched_id }
          assignments << {
            "return_id" => return_record["return_id"],
            "occurred_at" => return_record["occurred_at"],
            "reply_text" => return_record["reply_text"],
            "attempt_id" => matched_id,
            "correlation" => "publisher_record_linked",
            "routing_outcome" => state&.[]("outcome_code")
          }
          linked_attempt_ids << matched_id
        end
      end

      free_none = states.select { |state| state["outcome_code"] == "N" && !linked_attempt_ids.include?(state["attempt_id"]) }
      unmatched_returns = @bundle.returns.select { |item| item["matched_attempt_id"].nil? }
      unmatched_returns.each_with_index do |return_record, index|
        state = free_none[index]
        assignments << {
          "return_id" => return_record["return_id"],
          "occurred_at" => return_record["occurred_at"],
          "reply_text" => return_record["reply_text"],
          "attempt_id" => state&.[]("attempt_id"),
          "correlation" => "constraint_assigned_by_elimination",
          "caveat" => "原始返回帧无尝试号关联；此处是在本投递过程内由账量与返回计数约束消歧得到，不能当作发件端直接关联",
          "routing_outcome" => "N"
        }
      end
      assignments
    end

    def build_window_totals(states)
      adopted_accounts.map do |account|
        count = states.count do |state|
          window_id_for_ms(state["at_ms"]) == account["window_id"] && state["outcome_code"] == account["warehouse"]
        end
        {
          "window_id" => account["window_id"],
          "warehouse" => account["warehouse"],
          "queue_id" => account["queue_id"],
          "account_count" => account["archived_count"],
          "process_delivery_count" => count,
          "matches_account" => count == account["archived_count"]
        }
      end
    end

    def process_title(signature, deliveries)
      jia = deliveries.select { |item| item["work_order_id"] == "WO-JIA" }
      yi = deliveries.find { |item| item["work_order_id"] == "WO-YI" }
      jia_summary = jia.map { |item| "#{item["attempt_label"]}→#{item["warehouse"] || "无队列"}" }.join("、")
      yi_summary = "#{yi["attempt_label"]}→#{yi["warehouse"] || "无队列"}"
      "甲（#{jia_summary}）；乙（#{yi_summary}）"
    end

    def build_timeline(world, return_assignments)
      entries = []

      @bundle.topology["steps"].each do |step|
        placement = world["placements"][step["step_id"]]
        op_label = step["op"] == "bind" ? "绑定" : "解绑"
        route = topology_data["routes"].find { |route| route["id"] == step["route_id"] }
        route_label = route ? "#{route["id"]}→#{route["queue_id"]}（#{queue_warehouse(route["queue_id"])}仓）" : step["route_id"]
        if placement["anchored"]
          entries << {
            "order_ms" => placement["representative_at_ms"],
            "time_label" => placement["interval_to"],
            "category" => "topology",
            "text" => "#{op_label} #{route_label}：声明 #{step["declared_at"]}，连接回执 #{placement["receipt_evidence_id"]} 于 #{placement["interval_to"]} 锚定生效"
          }
        else
          interval = [placement["interval_from"], placement["interval_to"]].compact.join(" ~ ")
          entries << {
            "order_ms" => placement["representative_at_ms"],
            "time_label" => interval,
            "category" => "topology_gap",
            "text" => "#{op_label} #{route_label}：广播声明于 #{step["declared_at"]} 在档；#{step["evidence_gap"]}；相容生效区间 #{interval}，代表落位 #{format_ms(placement["representative_at_ms"])}"
          }
        end
      end

      world["attempt_states"].each do |state|
        outcome_text = if state["outcome_code"] == "N"
                         "未进入任何队列（不可路由，应产生返回）"
                       else
                         "进入 #{state["warehouse"]} 仓 #{state["queue_id"]}（经 #{state["via_routes"].join("、")}；#{state["routing_reason"]}）"
                       end
        entries << {
          "order_ms" => state["at_ms"] + 1,
          "time_label" => state["published_at"],
          "category" => "attempt",
          "text" => "#{state["work_order_label"]}工单 #{state["attempt_label"]}（#{state["attempt_id"]}）发布：#{outcome_text}"
        }
      end

      return_assignments.each do |assignment|
        return_record = @bundle.returns.find { |item| item["return_id"] == assignment["return_id"] }
        assigned_state = world["attempt_states"].find { |state| state["attempt_id"] == assignment["attempt_id"] }
        order_ms = assigned_state ? assigned_state["at_ms"] + 2 : TimeParse.iso8601_ms(return_record["occurred_at"])
        entries << {
          "order_ms" => order_ms,
          "time_label" => "#{return_record["occurred_at"]}（返回帧记录时间）",
          "category" => "return",
          "text" => "返回 #{assignment["return_id"]}（#{return_record["reply_code"]} #{return_record["reply_text"]}）" \
                    + (assignment["correlation"] == "publisher_record_linked" ? "直接关联 #{assignment["attempt_id"]}" : "在本过程中由约束消歧对应 #{assignment["attempt_id"]}（原始返回帧无尝试号，帧时间不用于指派）")
        }
      end

      entries.sort_by { |entry| entry["order_ms"] }
    end

    def queue_warehouse(queue_id)
      queue = topology_data["queues"].find { |item| item["id"] == queue_id }
      queue&.[]("warehouse")
    end

    def build_attribution
      work_order_ids = @bundle.attempts.map { |attempt| [attempt["work_order_id"], attempt["work_order_label"]] }.uniq

      work_orders = work_order_ids.map do |work_order_id, label|
        attempt_ids = @bundle.attempts.select { |attempt| attempt["work_order_id"] == work_order_id }.map { |attempt| attempt["attempt_id"] }
        per_attempt = attempt_ids.map do |attempt_id|
          outcomes = processes.map do |process|
            delivery = process["deliveries"].find { |item| item["attempt_id"] == attempt_id }
            {
              "process_id" => process["process_id"],
              "outcome_code" => delivery["outcome_code"],
              "warehouse" => delivery["warehouse"],
              "via_routes" => delivery["via_routes"]
            }
          end
          codes = outcomes.map { |item| item["outcome_code"] }.uniq
          {
            "attempt_id" => attempt_id,
            "attempt_label" => @bundle.attempts.find { |attempt| attempt["attempt_id"] == attempt_id }["attempt_label"],
            "fixed" => codes.size == 1,
            "outcome_codes" => codes,
            "outcomes_by_process" => outcomes
          }
        end

        warehouse_sets = processes.map do |process|
          process["deliveries"].select { |delivery| delivery["work_order_id"] == work_order_id && delivery["warehouse"] }
                               .map { |delivery| delivery["warehouse"] }.uniq.sort
        end
        confirmed = warehouse_sets.reduce(:&) || []
        possible = warehouse_sets.flatten.uniq.sort
        all_no_delivery = per_attempt.all? { |attempt| attempt["fixed"] && attempt["outcome_codes"] == ["N"] }

        verdict = work_order_verdict(label, per_attempt, confirmed, possible, all_no_delivery)
        {
          "work_order_id" => work_order_id,
          "work_order_label" => label,
          "attempt_ids" => attempt_ids,
          "per_attempt" => per_attempt,
          "confirmed_warehouses" => confirmed,
          "possible_warehouses" => possible,
          "confirmed_no_delivery" => all_no_delivery,
          "verdict" => verdict
        }
      end

      { "work_orders" => work_orders, "process_count" => processes.size }
    end

    def work_order_verdict(label, per_attempt, confirmed, possible, all_no_delivery)
      if all_no_delivery
        "全部尝试在所有相容过程中均未进入任何队列（返回归属由约束锁定）"
      elsif confirmed == %w[A B]
        "可肯定在 A、B 两仓各收到一件（两次尝试分别由主路与备用承接，拓扑回执完整锁定）"
      elsif confirmed == ["A"] && possible.include?("B")
        fixed_a = per_attempt.find { |attempt| attempt["outcome_codes"] == ["A"] }
        variable = per_attempt.find { |attempt| !attempt["fixed"] }
        "可肯定 A 仓收到 1 件（#{fixed_a&.[]("attempt_label")}，主路有效）；B 仓的 1 件存在歧义：" \
          "在过程 P1 归本单 #{variable&.[]("attempt_label")}（备用），在过程 P2 归另一工单，本单该次为重试未入队"
      elsif confirmed.empty? && possible.include?("B")
        "没有可肯定的仓归属：在 P1 中其尝试未入队（对应无主返回），在 P2 中经备用进 B 仓"
      else
        confirmed_text = confirmed.any? ? confirmed.join("、") : "无"
        possible_text = possible.any? ? possible.join("、") : "无"
        "归属需结合缺口清单继续核查（confirmed=#{confirmed_text}，possible=#{possible_text}）"
      end
    end

    def build_warehouse_reconciliation
      adopted_accounts.map do |account|
        process_counts = processes.map do |process|
          total = process["window_totals"].find { |total| total["window_id"] == account["window_id"] && total["warehouse"] == account["warehouse"] }
          { "process_id" => process["process_id"], "delivery_count" => total&.[]("process_delivery_count") }
        end
        confirmed_owners = attribution["work_orders"].select do |wo|
          wo["confirmed_warehouses"].include?(account["warehouse"])
        end.map { |wo| wo["work_order_label"] }
        candidate_owners = attribution["work_orders"].select do |wo|
          !wo["confirmed_warehouses"].include?(account["warehouse"]) && wo["possible_warehouses"].include?(account["warehouse"])
        end.map { |wo| wo["work_order_label"] }
        {
          "window_id" => account["window_id"],
          "warehouse" => account["warehouse"],
          "queue_id" => account["queue_id"],
          "account_count" => account["archived_count"],
          "per_process_counts" => process_counts,
          "confirmed_owner_labels" => confirmed_owners,
          "ambiguous_owner_labels" => candidate_owners,
          "attribution_state" => if confirmed_owners.any? && candidate_owners.empty?
                                   "fully_attributed"
                                 elsif confirmed_owners.any?
                                   "partially_attributed"
                                 else
                                   "aggregate_only_or_ambiguous"
                                 end
        }
      end
    end

    def build_gaps
      gaps = []
      varying_attempt_ids = processes.flat_map do |process|
        process["deliveries"].select { |delivery| delivery["outcome_code"] != process_dominant_code(delivery["attempt_id"], processes) }
                             .map { |delivery| delivery["attempt_id"] }
      end.uniq

      missing_steps = @bundle.topology["steps"].select { |step| step["receipt"].nil? || step["receipt"]["at"].nil? }
      if missing_steps.any?
        window_ids = missing_steps.map { |step| window_id_for_ms(TimeParse.iso8601_ms(step["declared_at"])) }.uniq.compact
        affected = @bundle.attempts.select { |attempt| varying_attempt_ids.include?(attempt["attempt_id"]) }
        gaps << {
          "gap_id" => "GAP-TOPO-RECEIPT-01",
          "type" => "topology_receipt_missing",
          "severity" => "blocking_attribution",
          "window_ids" => window_ids,
          "missing_evidence" => missing_steps.map { |step| "#{step["step_id"]} 的 #{step.dig("evidence_gap") || "连接回执缺失"}" },
          "missing_step_ids" => missing_steps.map { |step| step["step_id"] },
          "affected_attempt_ids" => affected.map { |attempt| attempt["attempt_id"] },
          "affected_retry_labels" => affected.map { |attempt| attempt["attempt_label"] },
          "explanation" => "广播声明在档但连接回执段未交接，备用绑定/解绑的生效时刻无法锚定；同一窗口的拓扑版本只能整体枚举，不能按件挑选。受影响重试的路由在两个相容过程间互换"
        }
      end

      @bundle.returns.select { |item| item["matched_attempt_id"].nil? }.each do |return_record|
        candidate_ids = processes.flat_map do |process|
          process["return_assignments"].select { |assignment| assignment["return_id"] == return_record["return_id"] }
                                     .map { |assignment| assignment["attempt_id"] }
        end.compact.uniq
        candidate_attempts = @bundle.attempts.select { |attempt| candidate_ids.include?(attempt["attempt_id"]) }
        unique_forced = candidate_ids.size == 1 && processes.all? do |process|
          process["return_assignments"].any? do |assignment|
            assignment["return_id"] == return_record["return_id"] && assignment["attempt_id"] == candidate_ids.first
          end
        end
        explanation = if unique_forced
                        "该返回原始帧没有尝试号关联；但在当前拓扑与账量证据下只有一个可行过程，返回归属被约束唯一消歧到 #{candidate_ids.first}（发件端记录本身仍不含关联号）"
                      else
                        "该返回没有尝试号关联，只能证明三次发件中恰有一次未进任何队列；它与哪次重试对应在相容过程间不唯一"
                      end
        gaps << {
          "gap_id" => "GAP-RETURN-CORR-#{return_record["return_id"]}",
          "type" => "return_without_attempt_correlation",
          "severity" => "blocking_attempt_mapping",
          "window_ids" => [window_id_for_ms(TimeParse.iso8601_ms(return_record["occurred_at"]))].compact.uniq,
          "return_id" => return_record["return_id"],
          "candidate_attempt_ids" => candidate_attempts.map { |attempt| attempt["attempt_id"] },
          "candidate_retry_labels" => candidate_attempts.map { |attempt| attempt["attempt_label"] },
          "constraint_forced_unique" => unique_forced,
          "explanation" => explanation
        }
      end

      classify_accounts["excluded_unverified"].group_by { |account| account["window_id"] }.each do |window_id, accounts|
        gaps << {
          "gap_id" => "GAP-ACCOUNT-UNVERIFIED-#{window_id}",
          "type" => "queue_account_not_independently_verified",
          "severity" => "account_excluded",
          "window_ids" => [window_id],
          "account_ids" => accounts.map { |account| account["account_id"] },
          "affected_attempt_ids" => [],
          "affected_retry_labels" => [],
          "explanation" => "该窗归档账未通过独立验证（#{accounts.first["exclusion_reason"]}），按规则不生效、不参与归属；已交接发件摘录中没有落在该窗的重试"
        }
      end

      gaps
    end

    def process_dominant_code(attempt_id, processes)
      codes = processes.map do |process|
        process["deliveries"].find { |delivery| delivery["attempt_id"] == attempt_id }&.[]("outcome_code")
      end
      codes.group_by { |code| code }.max_by { |_, values| values.size }&.first
    end

    def build_coverage_notes
      notes = []
      classify_accounts["aggregate_only_no_publisher_coverage"].group_by { |account| account["window_id"] }.each do |window_id, accounts|
        notes << {
          "note_id" => "COVERAGE-#{window_id}",
          "type" => "aggregate_account_without_publisher_ledger",
          "window_id" => window_id,
          "warehouses" => accounts.map { |account| { "warehouse" => account["warehouse"], "queue_id" => account["queue_id"], "count" => account["archived_count"], "verified" => account["verified"] } },
          "explanation" => "该区间队列账已独立验过，但未交接对应发件端逐次尝试记录；只能登记仓级归档总量，不能归到任何原工单或重试"
        }
      end
      @bundle.handoffs.each do |handoff|
        (handoff.manifest["not_handed"] || []).each do |item|
          notes << { "note_id" => "NOT-HANDED-#{handoff.id}-#{Digest::SHA256.hexdigest(item)[0, 8]}", "type" => "scope_boundary", "handoff_id" => handoff.id, "explanation" => item }
        end
      end
      notes
    end

    def build_headline(result)
      attribution = result["attribution"]["work_orders"]
      parts = []
      attribution.each do |wo|
        if wo["confirmed_warehouses"].any?
          parts << "#{wo["work_order_label"]}工单可肯定归 #{wo["confirmed_warehouses"].join("/")} 仓"
        elsif wo["confirmed_no_delivery"]
          parts << "#{wo["work_order_label"]}工单可肯定未入队"
        else
          parts << "#{wo["work_order_label"]}工单归属有歧义"
        end
      end
      feasible = result["processes"].size
      "共枚举 #{result["topology_resolution"]["worlds_total"]} 个拓扑相容世界，#{feasible} 个投递过程满足全部观测；" + parts.join("；") + "。"
    end

    def format_ms(ms)
      reference = @bundle.windows.first ? TimeParse.iso8601(@bundle.windows.first["start"]) : nil
      offset_seconds = reference ? reference.utc_offset : 8 * 3600
      sign = offset_seconds >= 0 ? "+" : "-"
      offset_abs = offset_seconds.abs
      zone = "%s%02d:%02d" % [sign, offset_abs / 3600, (offset_abs % 3600) / 60]
      Time.at(ms / 1000.0, in: offset_seconds).strftime("%Y-%m-%dT%H:%M:%S") + zone
    end
  end
end
