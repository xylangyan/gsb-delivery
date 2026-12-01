# frozen: utf-8
#
# Orchestrates the offline order-model inheritance regression:
#
#   1. parent StorePickupOrder            -> one CN Nominatim forward
#   2. audit AuditReviewOrder             -> inherited CN forward, then EN
#      Photon reverse twice (R-EN, then empty retains R-EN)
#   3. sibling JapanPickupOrder           -> re-declared JP Nominatim forward
#   4. re-check parent + audit after the sibling run (state + fresh routes)
#   5. two same-class bidirectional twins (forward-first / reverse-first)
#   6. classifier self-discrimination probes for C1/C2/C3
#
# All HTTP is served by GsbRegression::Double::ScriptedDouble; no network.

require 'fileutils'

require_relative 'local_double'
require_relative 'plan'
require_relative 'classifier'
require_relative 'order_models'

module GsbRegression
  class Suite
    COLUMN_KEYS = %i[input_address pickup_lat pickup_lon review_address verify_lat verify_lon].freeze

    def initialize
      @instances = {}
    end

    def run
      Double.install_http_hook!

      result = {
        meta: build_meta,
        scenarios: [],
        checks: [],
        findings: [],
        classifier_probes: [],
        summary: {}
      }

      # --- Scenario 1: parent (frozen old order model) -------------------
      parent_record = run_scenario(
        id: 'parent_forward',
        title: '父类 StorePickupOrder：中文 Nominatim(countrycodes=cn) 正查“松路 10 号”',
        model: StorePickupOrder,
        actions: [
          { action: :geocode, label: 'parent.geocode', expect: Plan::CN_FORWARD_CALL }
        ]
      )
      parent_eval = Classifier.evaluate_parent(parent_record)
      merge_evaluation!(result, 'parent_forward', parent_eval)
      result[:scenarios] << strip_instance(parent_record)
      @instances['parent_forward'] = parent_record[:instance]

      # --- Scenario 2: audit child (reverse-only declaration) ------------
      audit_record = run_scenario(
        id: 'audit_inherited',
        title: '审核子类 AuditReviewOrder：先继承父类 CN 正查拿 N-CN，再用 (30,120) 走英文 Photon 反查两次',
        model: AuditReviewOrder,
        actions: [
          { action: :geocode,         label: 'audit.geocode',            expect: Plan::CN_FORWARD_CALL },
          { action: :reverse_geocode, label: 'audit.reverse_geocode.1',  expect: Plan::EN_REVERSE_CALL },
          { action: :reverse_geocode, label: 'audit.reverse_geocode.2',  expect: Plan::EN_REVERSE_CALL }
        ],
        options_context: {
          self: serialize_options(AuditReviewOrder),
          superclass: serialize_options(StorePickupOrder)
        }
      )
      audit_eval = Classifier.evaluate_audit(audit_record)
      merge_evaluation!(result, 'audit_inherited', audit_eval)
      result[:scenarios] << strip_instance(audit_record)
      @instances['audit_inherited'] = audit_record[:instance]

      # Snapshot the held parent/audit instances immediately before the
      # sibling run so we can prove the sibling does not touch them.
      held_parent_before = snapshot(@instances['parent_forward'])
      held_audit_before  = snapshot(@instances['audit_inherited'])

      # --- Scenario 3: sibling with a full re-declaration (JP) ----------
      japan_record = run_scenario(
        id: 'sibling_japan',
        title: '兄弟子类 JapanPickupOrder：重新声明完整正查，日文 Nominatim(countrycodes=jp) 回 (35,139)/N-JP',
        model: JapanPickupOrder,
        actions: [
          { action: :geocode, label: 'sibling.geocode', expect: Plan::JP_FORWARD_CALL }
        ]
      )
      sibling_eval = Classifier.evaluate_sibling(japan_record, serialize_options(StorePickupOrder))
      merge_evaluation!(result, 'sibling_japan', sibling_eval)
      result[:scenarios] << strip_instance(japan_record)

      held_parent_after = snapshot(@instances['parent_forward'])
      held_audit_after  = snapshot(@instances['audit_inherited'])

      # --- Scenario 4: independence re-check of parent + audit -----------
      independence_checks = evaluate_independence(
        held_parent_before: held_parent_before,
        held_parent_after: held_parent_after,
        held_audit_before: held_audit_before,
        held_audit_after: held_audit_after,
        parent_record: parent_record,
        audit_record: audit_record
      )
      result[:checks].concat(independence_checks)

      recheck_parent = run_scenario(
        id: 'recheck_parent_cn',
        title: '复查：新建父类实例再正查一次，供应方/路由仍为 Nominatim zh/cn',
        model: StorePickupOrder,
        actions: [
          { action: :geocode, label: 'recheck_parent.geocode', expect: Plan::CN_FORWARD_CALL }
        ]
      )
      rp_step = recheck_parent[:steps].first
      rp_route = Classifier.evaluate_route_step(
        'independence.recheck_parent_route',
        '复查父类：新实例正查仍走 N-CN 路由并写 (31,121)',
        Plan::CN_FORWARD_CALL, rp_step
      )
      result[:checks] << rp_route[:check]
      result[:findings].concat(tag_findings('recheck_parent_cn', rp_route[:findings]))
      result[:scenarios] << strip_instance(recheck_parent)

      recheck_audit = run_scenario(
        id: 'recheck_audit_reverse',
        title: '复查：新建审核实例只反查一次，仍把 (30,120) 送给英文 Photon 并写 R-EN',
        model: AuditReviewOrder,
        actions: [
          { action: :reverse_geocode, label: 'recheck_audit.reverse_geocode', expect: Plan::EN_REVERSE_CALL }
        ]
      )
      ra_step = recheck_audit[:steps].first
      ra_route = Classifier.evaluate_route_step(
        'independence.recheck_audit_route',
        '复查审核子类：新实例反查仍走 Photon/en (30,120) 且回调写 R-EN',
        Plan::EN_REVERSE_CALL, ra_step
      )
      result[:checks] << ra_route[:check]
      result[:findings].concat(tag_findings('recheck_audit_reverse', ra_route[:findings]))
      result[:checks] << Classifier.make_check(
        'independence.recheck_audit_address',
        '复查审核反查写入 review_address=R-EN',
        Plan::EN_MARKER, recheck_audit[:final][:review_address],
        recheck_audit[:final][:review_address] == Plan::EN_MARKER,
        code_on_failure: Classifier::WRITE_MISMATCH
      )
      result[:scenarios] << strip_instance(recheck_audit)

      # --- Scenarios 5a/5b: bidirectional declaration-order twins -------
      bf_record = run_scenario(
        id: 'twin_forward_first',
        title: '双向声明 A：先 geocoded_by(CN) 后 reverse_geocoded_by(EN)',
        model: BidirectionalForwardFirstOrder,
        actions: [
          { action: :geocode,         label: 'twin_bf.geocode.1',        expect: Plan::CN_FORWARD_CALL },
          { action: :reverse_geocode, label: 'twin_bf.reverse_geocode.2', expect: Plan::EN_REVERSE_CALL },
          { action: :reverse_geocode, label: 'twin_bf.reverse_geocode.3', expect: Plan::EN_REVERSE_CALL }
        ]
      )
      br_record = run_scenario(
        id: 'twin_reverse_first',
        title: '双向声明 B：声明顺序为先反查(EN)后正查(CN)；运行次序与 A 相同（先正查再反查两次）',
        model: BidirectionalReverseFirstOrder,
        actions: [
          { action: :geocode,         label: 'twin_br.geocode.1',         expect: Plan::CN_FORWARD_CALL },
          { action: :reverse_geocode, label: 'twin_br.reverse_geocode.2', expect: Plan::EN_REVERSE_CALL },
          { action: :reverse_geocode, label: 'twin_br.reverse_geocode.3', expect: Plan::EN_REVERSE_CALL }
        ]
      )
      twins_eval = Classifier.evaluate_twins(bf_record, br_record)
      merge_evaluation!(result, 'twins', twins_eval)
      result[:scenarios] << strip_instance(bf_record)
      result[:scenarios] << strip_instance(br_record)

      # --- Classifier self-discrimination probes -------------------------
      result[:classifier_probes] = Classifier.self_probes

      tag_check_scenarios!(result)
      result[:summary] = build_summary(result)
      result
    end

    # Assign each aggregate check to the scenario record its id belongs to,
    # so both console output and the Markdown report can group verdicts.
    def tag_check_scenarios!(result)
      result[:checks].each do |check|
        check[:scenario] = scenario_for_check_id(check[:id])
      end
    end

    def scenario_for_check_id(id)
      case id
      when /\Aparent\./ then 'parent_forward'
      when /\Aaudit\./ then 'audit_inherited'
      when /\Asibling\./ then 'sibling_japan'
      when /\Atwin_forward_first\./ then 'twin_forward_first'
      when /\Atwin_reverse_first\./ then 'twin_reverse_first'
      when /\Atwin\./ then 'twins'
      when 'independence.recheck_parent_route' then 'recheck_parent_cn'
      when 'independence.recheck_audit_route', 'independence.recheck_audit_address'
        'recheck_audit_reverse'
      when /\Aindependence\./ then 'independence'
      else 'other'
      end
    end

    # ------------------------------------------------------------------

    def run_scenario(id:, title:, model:, actions:, options_context: nil)
      double = Double::ScriptedDouble.new(Double.narrative_responder)
      context = Double::RuntimeContext
      context.current_double = double
      context.current_scenario = id

      instance = model.new
      @instances[id] = instance

      step_records = actions.map do |action_spec|
        context.current_step = action_spec[:label]
        before = snapshot(instance)
        event_count = instance.gsb_events.size

        instance.public_send(action_spec[:action])

        after = snapshot(instance)
        new_events = instance.gsb_events[event_count..] || []
        calls = double.calls.select { |call| call.step == action_spec[:label] }.map(&:to_h)

        {
          action: action_spec[:action],
          label: action_spec[:label],
          expect_role: action_spec[:expect]&.[](:role),
          snapshot_before: before,
          snapshot_after: after,
          snapshot: after,
          events: new_events.map(&:to_h),
          calls: calls
        }
      end

      record = {
        id: id,
        title: title,
        model: model.name,
        plan: actions.map { |a| { action: a[:action], label: a[:label], expect: summarize_expect(a[:expect]) } },
        steps: step_records,
        final: snapshot(instance),
        options: serialize_options(model),
        options_context: options_context,
        calls: double.calls.map(&:to_h),
        double_call_count: double.calls.size
      }
      record[:instance] = instance
      record
    ensure
      Double::RuntimeContext.current_step = nil
    end

    def snapshot(instance)
      COLUMN_KEYS.each_with_object({}) do |key, hash|
        hash[key] = instance.send(key)
      rescue NoMethodError
        hash[key] = nil
      end
    end

    def serialize_options(klass)
      options = klass.geocoder_options || {}
      {
        geocode: options[:geocode],
        reverse_geocode: options[:reverse_geocode],
        user_address: options[:user_address],
        fetched_address: options[:fetched_address],
        latitude: options[:latitude],
        longitude: options[:longitude],
        lookup: options[:lookup],
        language: options[:language],
        params: options[:params],
        has_geocode_block: !options[:geocode_block].nil?,
        has_reverse_block: !options[:reverse_block].nil?
      }
    end

    def evaluate_independence(held_parent_before:, held_parent_after:,
                              held_audit_before:, held_audit_after:,
                              parent_record:, audit_record:)
      checks = []

      parent_unchanged = held_parent_before == held_parent_after
      checks << Classifier.make_check(
        'independence.parent_instance_untouched_by_sibling',
        '兄弟子类运行不得改写已完成的父类订单实例（供应方/地址/坐标独立）',
        held_parent_before, held_parent_after, parent_unchanged,
        code_on_failure: Classifier::INDEPENDENCE_LEAK,
        evidence: "before=#{held_parent_before.inspect} after=#{held_parent_after.inspect}"
      )

      audit_unchanged = held_audit_before == held_audit_after
      checks << Classifier.make_check(
        'independence.audit_instance_untouched_by_sibling',
        '兄弟子类运行不得改写已完成的审核订单实例',
        held_audit_before, held_audit_after, audit_unchanged,
        code_on_failure: Classifier::INDEPENDENCE_LEAK,
        evidence: "before=#{held_audit_before.inspect} after=#{held_audit_after.inspect}"
      )

      parent_options_now = serialize_options(StorePickupOrder)
      audit_options_now = serialize_options(AuditReviewOrder)
      japan_options_now = serialize_options(JapanPickupOrder)

      checks << Classifier.make_check(
        'independence.parent_options_stable',
        '父类类级声明在全部场景运行后保持 CN/zh/cn/pickup 列',
        parent_record[:options], parent_options_now,
        parent_record[:options] == parent_options_now &&
          parent_options_now[:lookup] == :nominatim &&
          parent_options_now[:language].to_s == 'zh' &&
          parent_options_now[:params]&.[](:countrycodes) == 'cn',
        code_on_failure: Classifier::INDEPENDENCE_LEAK,
        evidence: "before=#{parent_record[:options].inspect} now=#{parent_options_now.inspect}"
      )

      checks << Classifier.make_check(
        'independence.audit_options_stable',
        '审核子类类级声明在全部场景运行后保持 Photon/en/verify 列',
        audit_record[:options], audit_options_now,
        audit_record[:options] == audit_options_now &&
          audit_options_now[:lookup] == :photon &&
          audit_options_now[:language].to_s == 'en' &&
          audit_options_now[:latitude] == :verify_lat &&
          audit_options_now[:longitude] == :verify_lon,
        code_on_failure: Classifier::INDEPENDENCE_LEAK,
        evidence: "before=#{audit_record[:options].inspect} now=#{audit_options_now.inspect}"
      )

      checks << Classifier.make_check(
        'independence.japan_options_distinct',
        '兄弟子类类级声明与父类相互独立（JP/ja/jp，且不共享选项哈希对象）',
        { lookup: :nominatim, language: 'ja', countrycodes: 'jp' },
        { lookup: japan_options_now[:lookup], language: japan_options_now[:language],
          countrycodes: japan_options_now[:params]&.[](:countrycodes) },
        japan_options_now[:language].to_s == 'ja' &&
          japan_options_now[:params]&.[](:countrycodes) == 'jp',
        code_on_failure: Classifier::INDEPENDENCE_LEAK
      )

      checks
    end

    def merge_evaluation!(result, scenario_id, evaluation)
      evaluation[:checks].each do |check|
        result[:checks] << check.merge(scenario: scenario_id)
      end
      result[:findings].concat(tag_findings(scenario_id, evaluation[:findings]))
    end

    def tag_findings(scenario_id, findings)
      Array(findings).map { |f| f.merge(scenario: scenario_id) }
    end

    def strip_instance(record)
      record.dup.tap { |r| r.delete(:instance) }
    end

    def summarize_expect(expect)
      return nil unless expect
      {
        role: expect[:role],
        provider: expect[:provider],
        direction: expect[:direction],
        match_params: expect[:match_params],
        query: expect[:query],
        coords: expect[:coords],
        marker: expect[:marker] || expect[:first_marker]
      }
    end

    def build_meta
      git_commit = begin
        `git -C #{GsbRegression::REPO_ROOT} rev-parse HEAD 2>/dev/null`.strip
      rescue StandardError
        'unknown'
      end
      {
        task: 'GSB1109-PERSONAL-43888',
        suite: 'store-order-geocoder-inheritance-offline-regression',
        generated_at: Time.now.utc.iso8601,
        ruby_version: RUBY_VERSION,
        ruby_platform: RUBY_PLATFORM,
        geocoder_version: Geocoder::VERSION,
        geocoder_entry: File.join(GsbRegression::REPO_LIB, 'geocoder.rb'),
        repository_root: GsbRegression::REPO_ROOT,
        git_commit: git_commit,
        network_access: 'none (all requests served by ScriptedDouble at Lookup::Base#make_api_request)',
        pinned_bundle: '.gsb/Gemfile + .gems'
      }
    end

    def build_summary(result)
      checks = result[:checks]
      by_code = checks.group_by { |c| c[:code] }.transform_values(&:size)
      real_findings = result[:findings].reject { |f| f[:scenario] == 'classifier_probe' }
      defect_codes_present = real_findings.map { |f| f[:code] }.uniq
      probes_ok = result[:classifier_probes].all? { |p| p[:ok] }
      {
        total_checks: checks.size,
        passed_checks: checks.count { |c| c[:status] == 'pass' },
        failed_checks: checks.count { |c| c[:status] == 'fail' },
        checks_by_code: by_code,
        defect_codes_observed_in_frozen: defect_codes_present,
        classifier_probes_passed: result[:classifier_probes].count { |p| p[:ok] },
        classifier_probes_total: result[:classifier_probes].size,
        classifier_self_discrimination_ok: probes_ok
      }
    end
  end
end
