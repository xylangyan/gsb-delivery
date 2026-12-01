# frozen: utf-8
#
# Deterministic comparison + root-cause classification for the offline
# regression.  Every failed expectation carries one of the stable codes below,
# so a red run can tell the three inheritance/route defects apart instead of
# collapsing into a generic assertion failure:
#
#   C1  子类丢了父类声明
#       (child declares only the reverse direction; its own merged options
#        hash no longer carries the parent's forward declaration, so
#        `geocode` emits no request at all)
#   C2  声明仍在却共用了路由
#       (both declarations exist in one class / hierarchy but share a single
#        geocoder_options hash; the later declaration overwrites
#        lookup/language/params and the earlier operation is routed wrong)
#   C3  路由正确但反查读了刚写的揽收坐标
#       (the reverse binding's :latitude/:longitude keys were overwritten by
#        the forward declaration's pickup columns; reverse reads the
#        just-written pickup_lat/pickup_lon instead of verify_lat/verify_lon)

require_relative 'plan'

module GsbRegression
  module Classifier
    PASS = 'PASS'.freeze
    C1_CHILD_LOST_PARENT_FORWARD = 'C1_CHILD_LOST_PARENT_FORWARD_DECLARATION'.freeze
    C2_SHARED_ROUTE_OVERWRITE     = 'C2_DECLARATIONS_SHARE_ONE_ROUTE'.freeze
    C3_REVERSE_READS_PICKUP       = 'C3_REVERSE_READS_JUST_WRITTEN_PICKUP_COORDS'.freeze
    TRACE_MISMATCH                = 'TRACE_MISMATCH'.freeze
    WRITE_MISMATCH                = 'WRITE_MISMATCH'.freeze
    INDEPENDENCE_LEAK             = 'INDEPENDENCE_LEAK'.freeze
    TWIN_DIVERGENCE               = 'TWIN_TRACE_DIVERGENCE'.freeze

    module_function

    def numeric_value?(value)
      value.is_a?(Numeric) || (value.is_a?(String) && value =~ /\A-?\d+(\.\d+)?\z/)
    end

    def numeric_equal?(expected, actual, tolerance = 1e-6)
      return false if expected.nil? || actual.nil?
      if numeric_value?(expected) && numeric_value?(actual)
        (expected.to_f - actual.to_f).abs <= tolerance
      else
        expected == actual
      end
    end

    def coordinate_pair_equal?(actual, expected)
      return false unless actual.is_a?(Array) && actual.size >= 2 && expected.is_a?(Array) && expected.size == 2
      numeric_equal?(expected[0], actual[0]) && numeric_equal?(expected[1], actual[1])
    end

    def value_equal?(expected, actual)
      if expected.is_a?(Numeric) || actual.is_a?(Numeric) ||
         (expected.is_a?(String) && numeric_value?(expected)) ||
         (actual.is_a?(String) && numeric_value?(actual))
        numeric_equal?(expected, actual)
      else
        expected == actual
      end
    end

    def coord_numbers(coordinates)
      return nil unless coordinates.is_a?(Array)
      coordinates.map { |c| c.nil? ? nil : c.to_f }
    end

    def route_summary(call)
      {
        provider: call[:provider],
        lookup_name: call[:lookup_name],
        direction: call[:direction],
        url: call[:url],
        params: call[:params],
        query: call[:query],
        coordinates: call[:coordinates],
        script_marker: call[:script_marker]
      }
    end

    def expected_route_summary(exp)
      {
        provider: exp[:provider],
        direction: exp[:direction],
        match_params: exp[:match_params],
        query: exp[:query],
        coords: exp[:coords],
        marker: exp[:marker] || exp[:first_marker]
      }
    end

    # Returns an array of human-readable mismatch strings (empty == route OK).
    def route_mismatches(exp, call)
      problems = []
      if call[:provider] != exp[:provider]
        problems << "provider #{call[:provider].inspect} != expected #{exp[:provider].inspect}"
      end
      if call[:direction] != exp[:direction]
        problems << "direction #{call[:direction].inspect} != expected #{exp[:direction].inspect}"
      end
      (exp[:match_params] || {}).each do |key, expected_value|
        actual_value = call[:params] && call[:params][key]
        unless value_equal?(expected_value, actual_value)
          problems << "param #{key}=#{actual_value.inspect} != expected #{expected_value.inspect}"
        end
      end
      if exp[:direction] == :forward
        unless value_equal?(exp[:query], call[:query])
          problems << "query text #{call[:query].inspect} != expected #{exp[:query].inspect}"
        end
      elsif exp[:direction] == :reverse
        actual_coords = coord_numbers(call[:coordinates])
        unless coordinate_pair_equal?(actual_coords, exp[:coords])
          problems << "reverse coords #{actual_coords.inspect} != expected #{exp[:coords].inspect}"
        end
      end
      problems
    end

    def make_check(id, description, expected, actual, ok, code_on_failure:, evidence: nil)
      {
        id: id,
        description: description,
        expected: expected,
        actual: actual,
        status: ok ? 'pass' : 'fail',
        code: ok ? PASS : code_on_failure,
        evidence: evidence
      }
    end

    # Classify a misrouted call against the declaration it was supposed to
    # satisfy.  `reverse_pickup_snapshot` is the pickup columns' values at the
    # moment the reverse lookup read its coordinates.
    def diagnose_misroute(exp, call, reverse_pickup_snapshot = nil)
      if exp[:direction] == :reverse && reverse_pickup_snapshot
        pickup_coords = [
          reverse_pickup_snapshot[:pickup_lat],
          reverse_pickup_snapshot[:pickup_lon]
        ]
        actual_coords = coord_numbers(call[:coordinates])
        reads_pickup = coordinate_pair_equal?(actual_coords, pickup_coords) &&
                       !coordinate_pair_equal?(actual_coords, exp[:coords])
        return C3_REVERSE_READS_PICKUP if reads_pickup
      end

      # The request carries the route parameters of the *other* declaration in
      # the same class (e.g. a forward step sent to Photon/en, or a reverse
      # step sent to Nominatim/zh/cn).
      if call[:provider] != exp[:provider] ||
         (exp[:match_params] || {}).any? { |k, v| !value_equal?(v, call[:params]&.[](k)) }
        return C2_SHARED_ROUTE_OVERWRITE
      end

      TRACE_MISMATCH
    end

    # ------------------------------------------------------------------
    # Scenario evaluations.  Each returns { checks: [...], findings: [...] }.
    # ------------------------------------------------------------------

    def evaluate_parent(scn)
      checks = []
      findings = []
      step = scn[:steps].find { |s| s[:action] == :geocode }

      route_check = evaluate_route_step('parent.route', '父类正查必须走中文 Nominatim(cn) 并查询“松路 10 号”',
                                        Plan::CN_FORWARD_CALL, step)
      checks << route_check[:check]
      findings.concat(route_check[:findings])

      checks << make_check(
        'parent.marker', '替身标记必须为 N-CN 且回调收到该结果',
        Plan::CN_MARKER, step[:events]&.first&.[](:marker),
        step[:events]&.first&.[](:marker) == Plan::CN_MARKER,
        code_on_failure: TRACE_MISMATCH,
        evidence: "call marker=#{step[:calls]&.first&.[](:script_marker).inspect}"
      )

      checks << snapshot_check('parent.pickup_written',
        '父类回调只写 pickup_lat/pickup_lon=(31,121)',
        { pickup_lat: 31.0, pickup_lon: 121.0 }, scn[:final],
        code: WRITE_MISMATCH, evidence_prefix: '揽收两列')

      checks << make_check(
        'parent.review_untouched', '父类正查不得改动 review_address（保持“旧审核地址”）',
        Plan::REVIEW_INITIAL, scn[:final][:review_address],
        scn[:final][:review_address] == Plan::REVIEW_INITIAL,
        code_on_failure: WRITE_MISMATCH
      )

      checks << callback_scope_check('parent.callback_scope', step[:events], [:pickup_lat, :pickup_lon])
      { checks: checks, findings: findings }
    end

    def evaluate_audit(scn)
      checks = []
      findings = []
      options_context = scn[:options_context] || {}
      child_options = options_context[:self] || {}
      parent_options = options_context[:superclass] || {}

      forward_step = scn[:steps].find { |s| s[:action] == :geocode }
      reverse_steps = scn[:steps].select { |s| s[:action] == :reverse_geocode }

      # --- Step 1: inherited forward -------------------------------------
      forward_call = forward_step[:calls]&.first
      if forward_call.nil?
        child_own_forward = child_options[:geocode] == true || !child_options[:user_address].nil?
        parent_has_forward = parent_options[:geocode] == true && !parent_options[:user_address].nil?
        c1 = !child_own_forward && parent_has_forward
        code = c1 ? C1_CHILD_LOST_PARENT_FORWARD : TRACE_MISMATCH
        checks << make_check(
          'audit.forward_inherited',
          '审核子类先正查：必须继承父类声明，发出中文 Nominatim(cn) 查询并拿到 N-CN',
          expected_route_summary(Plan::CN_FORWARD_CALL), 'NO_REQUEST',
          false, code_on_failure: code,
          evidence: [
            "AuditReviewOrder 实际 options=#{child_options.inspect}",
            "StorePickupOrder options=#{parent_options.inspect}",
            "该步骤调用数=0；子类自有 options 缺少 :geocode/:user_address=#{!child_own_forward}，父类存在=#{parent_has_forward}"
          ].join(' || ')
        )
        findings << finding(code,
          '审核子类只声明反查后，子类自己的 geocoder_options 只剩反查键，父类正查声明在子类层面丢失，audit.geocode 成为空操作。',
          "AuditReviewOrder.geocoder_options 不含 :geocode/:user_address；正查步骤 0 次请求。") if c1
      else
        mismatches = route_mismatches(Plan::CN_FORWARD_CALL, forward_call)
        ok = mismatches.empty?
        code = ok ? PASS : diagnose_misroute(Plan::CN_FORWARD_CALL, forward_call)
        checks << make_check(
          'audit.forward_inherited',
          '审核子类先正查：必须走中文 Nominatim(cn) 查询“松路 10 号”并拿到 N-CN',
          expected_route_summary(Plan::CN_FORWARD_CALL), route_summary(forward_call),
          ok, code_on_failure: code, evidence: [forward_call[:url], mismatches.join('; ')].join(' | ')
        )
        add_finding_from_check(findings, checks.last, '审核订单的继承正查路由异常。')
      end

      # --- Steps 2 & 3: reverse with verify coords -----------------------
      reverse_steps.each_with_index do |step, index|
        hit_number = index + 1
        call = step[:calls]&.first
        event = step[:events]&.first
        expected_marker = hit_number == 1 ? Plan::EN_MARKER : Plan::EMPTY_MARKER

        if call.nil?
          checks << make_check(
            "audit.reverse_route_#{hit_number}",
            "第 #{hit_number} 次反查必须向英文 Photon 发送 verify 坐标 (30,120)",
            expected_route_summary(Plan::EN_REVERSE_CALL), 'NO_REQUEST',
            false, code_on_failure: TRACE_MISMATCH,
            evidence: "step=#{step[:label]}"
          )
          next
        end

        mismatches = route_mismatches(Plan::EN_REVERSE_CALL, call)
        ok = mismatches.empty?
        code = ok ? PASS : diagnose_misroute(Plan::EN_REVERSE_CALL, call, step[:snapshot_before])
        checks << make_check(
          "audit.reverse_route_#{hit_number}",
          "第 #{hit_number} 次反查必须向英文 Photon 发送 (30,120)（不得使用揽收列坐标）",
          expected_route_summary(Plan::EN_REVERSE_CALL), route_summary(call),
          ok, code_on_failure: code,
          evidence: [call[:url], mismatches.join('; '),
                      "反查前揽收快照=#{step[:snapshot_before].slice(:pickup_lat, :pickup_lon).inspect}"].join(' | ')
        )
        add_finding_from_check(findings, checks.last, "审核第 #{hit_number} 次反查路由/坐标异常。")

        checks << make_check(
          "audit.reverse_marker_#{hit_number}",
          "第 #{hit_number} 次反查替身标记应为 #{expected_marker}",
          expected_marker, call[:script_marker],
          call[:script_marker] == expected_marker,
          code_on_failure: TRACE_MISMATCH,
          evidence: "callback event=#{event.inspect}"
        )
      end

      # --- Write behavior -------------------------------------------------
      first_reverse_step = reverse_steps[0]
      second_reverse_step = reverse_steps[1]
      first_reverse_event = first_reverse_step&.[](:events)&.first
      second_reverse_event = second_reverse_step&.[](:events)&.first
      first_review_after = first_reverse_step&.[](:snapshot_after)&.[](:review_address)

      checks << make_check(
        'audit.first_reverse_writes_r_en',
        '首次反查回调只写 review_address=R-EN',
        { review_address: Plan::EN_MARKER },
        { review_address: first_review_after, event_marker: first_reverse_event&.[](:marker) },
        first_reverse_event && first_reverse_event[:marker] == Plan::EN_MARKER &&
          first_review_after == Plan::EN_MARKER,
        code_on_failure: WRITE_MISMATCH,
        evidence: "first event=#{first_reverse_event.inspect}"
      )

      checks << make_check(
        'audit.empty_second_keeps_r_en',
        '第二次反查替身回空时，回调不得清空 review_address，必须保留 R-EN',
        Plan::EN_MARKER, scn[:final][:review_address],
        scn[:final][:review_address] == Plan::EN_MARKER &&
          second_reverse_event && second_reverse_event[:result_count] == 0,
        code_on_failure: WRITE_MISMATCH,
        evidence: "second event=#{second_reverse_event.inspect}"
      )

      # Final pickup columns must be the forward result (31,121) and survive.
      forward_lost = checks.find { |c| c[:id] == 'audit.forward_inherited' && c[:status] == 'fail' }
      pickup_code = forward_lost ? C1_CHILD_LOST_PARENT_FORWARD : WRITE_MISMATCH
      checks << snapshot_check(
        'audit.pickup_columns_final',
        '揽收两列全程保留正查结果 (31,121)，反查不得改写',
        { pickup_lat: 31.0, pickup_lon: 121.0 }, scn[:final],
        code: pickup_code, evidence_prefix: '揽收两列最终值'
      )

      checks << snapshot_check(
        'audit.verify_columns_untouched',
        '人工确认坐标 verify_lat/verify_lon 保持 (30,120)',
        { verify_lat: 30, verify_lon: 120 }, scn[:final],
        code: WRITE_MISMATCH, evidence_prefix: 'verify 列'
      )

      checks << callback_scope_check('audit.reverse_callback_scope',
        reverse_steps.flat_map { |s| s[:events] }, [:review_address])

      { checks: checks, findings: findings }
    end

    def evaluate_sibling(scn, parent_options = nil)
      checks = []
      findings = []
      step = scn[:steps].find { |s| s[:action] == :geocode }

      route_check = evaluate_route_step('sibling.jp_route',
        '兄弟子类重声明的正查必须走日文 Nominatim(countrycodes=jp) 查询同一文本',
        Plan::JP_FORWARD_CALL, step)
      checks << route_check[:check]
      findings.concat(route_check[:findings])

      checks << make_check(
        'sibling.marker', '兄弟子类替身标记必须为 N-JP',
        Plan::JP_MARKER, step[:events]&.first&.[](:marker),
        step[:events]&.first&.[](:marker) == Plan::JP_MARKER,
        code_on_failure: TRACE_MISMATCH
      )

      checks << snapshot_check('sibling.pickup_written',
        '兄弟子类回调写 pickup_lat/pickup_lon=(35,139)',
        { pickup_lat: 35.0, pickup_lon: 139.0 }, scn[:final],
        code: WRITE_MISMATCH)

      checks << make_check(
        'sibling.review_untouched', '兄弟子类正查不得改动 review_address',
        Plan::REVIEW_INITIAL, scn[:final][:review_address],
        scn[:final][:review_address] == Plan::REVIEW_INITIAL,
        code_on_failure: WRITE_MISMATCH
      )

      if parent_options
        parent_still_cn = parent_options[:lookup] == :nominatim &&
                          parent_options[:language].to_s == 'zh' &&
                          parent_options[:params].is_a?(Hash) &&
                          parent_options[:params][:countrycodes] == 'cn'
        checks << make_check(
          'sibling.parent_declaration_independent',
          '跑完兄弟子类后，父类声明仍是 Nominatim/zh/cn + pickup 列（未被 JP 声明改写）',
          { lookup: :nominatim, language: 'zh', countrycodes: 'cn', latitude: :pickup_lat },
          parent_options.slice(:lookup, :language, :latitude, :longitude)
            .merge(countrycodes: parent_options[:params] && parent_options[:params][:countrycodes]),
          parent_still_cn, code_on_failure: INDEPENDENCE_LEAK,
          evidence: "StorePickupOrder options=#{parent_options.inspect}"
        )
      end

      checks << callback_scope_check('sibling.callback_scope', step[:events], [:pickup_lat, :pickup_lon])
      { checks: checks, findings: findings }
    end

    def evaluate_twins(forward_first, reverse_first)
      checks = []
      findings = []

      [
        ['twin_forward_first', forward_first, :forward_first],
        ['twin_reverse_first', reverse_first, :reverse_first]
      ].each do |prefix, scn, order|
        scn[:steps].each_with_index do |step, index|
          expected = if step[:action] == :geocode
                      Plan::CN_FORWARD_CALL
                    else
                      Plan::EN_REVERSE_CALL
                    end
          step_number = index + 1
          route_check = evaluate_route_step(
            "#{prefix}.step#{step_number}_route",
            "#{scn[:title]} 第 #{step_number} 步（#{step[:action]}）应符合规范轨迹",
            expected, step
          )
          checks << route_check[:check]
          findings.concat(route_check[:findings])
        end

        checks << snapshot_check("#{prefix}.final_snapshot",
          "#{scn[:title]} 最终列状态必须等于规范审核轨迹",
          Plan::TWIN_FINAL_SNAPSHOT, scn[:final],
          code: order == :reverse_first ? C3_REVERSE_READS_PICKUP : C2_SHARED_ROUTE_OVERWRITE)
      end

      # The two declaration orders must produce the same trace.
      sig_bf = trace_signature(forward_first)
      sig_br = trace_signature(reverse_first)
      equivalent = sig_bf == sig_br
      checks << make_check(
        'twin.declaration_order_equivalent',
        '先正查/先反查两份同类双向声明必须给出相同查询轨迹（供应方、方向、参数、查询/坐标）',
        sig_bf, sig_br, equivalent,
        code_on_failure: TWIN_DIVERGENCE,
        evidence: "forward_first=#{sig_bf.inspect} ; reverse_first=#{sig_br.inspect}"
      )
      unless equivalent
        findings << finding(TWIN_DIVERGENCE,
          '两份双向声明因声明顺序不同而产生不同轨迹：冻结版本的共享 options 哈希让后声明方向覆盖先声明方向。',
          "BF=#{sig_bf.inspect} BR=#{sig_br.inspect}")
      end

      # Explicitly label the two characteristic contaminations when present.
      bf_forward = forward_first[:steps].find { |s| s[:action] == :geocode }&.[](:calls)&.first
      if bf_forward && !route_mismatches(Plan::CN_FORWARD_CALL, bf_forward).empty?
        findings << finding(C2_SHARED_ROUTE_OVERWRITE,
          '先正查的双向类：正查步骤被后声明的反查路由覆盖（实际走 Photon/en），两份声明仍在同一 options 哈希中共用路由。',
          "BF 正查实际 URL=#{bf_forward[:url]}；options=#{forward_first[:options].inspect}")
      end

      br_reverse_calls = reverse_first[:steps].select { |s| s[:action] == :reverse_geocode }.map { |s| s[:calls]&.first }.compact
      br_reverse_calls.each_with_index do |call, index|
        rev_step = reverse_first[:steps].select { |s| s[:action] == :reverse_geocode }[index]
        mismatches = route_mismatches(Plan::EN_REVERSE_CALL, call)
        next if mismatches.empty?
        code = diagnose_misroute(Plan::EN_REVERSE_CALL, call, rev_step[:snapshot_before])
        findings << finding(code,
          '先反查的双向类：后声明的正查覆盖了共享 options 的坐标列绑定与路由，反查读到了正查回调刚写入的 pickup 坐标。',
          "BR 反查#{index + 1} 实际 URL=#{call[:url]}；反查前 pickup=#{rev_step[:snapshot_before].slice(:pickup_lat, :pickup_lon).inspect}；verify=(30,120)；options=#{reverse_first[:options].inspect}")
      end

      { checks: checks, findings: findings.uniq { |f| f[:code] + f[:detail].to_s } }
    end

    def trace_signature(scn)
      scn[:steps].flat_map { |step| step[:calls] || [] }.map do |call|
        [
          call[:provider],
          call[:direction],
          (call[:params] || {}).slice('lang', 'accept-language', 'countrycodes'),
          call[:direction] == :forward ? call[:query] : coord_numbers(call[:coordinates])
        ]
      end
    end

    # ------------------------------------------------------------------
    # Classifier self-discrimination probes: hand-built traces, one per defect,
    # proving the classifier assigns the correct distinct code.
    # ------------------------------------------------------------------

    def self_probes
      probes = []

      # Probe C1: child reverse-only; the inherited forward step never fires.
      c1_scn = {
        id: 'probe-c1',
        steps: [
          { label: 'geocode', action: :geocode, calls: [], events: [],
            snapshot_before: { pickup_lat: 22, pickup_lon: 113 }, snapshot_after: { pickup_lat: 22, pickup_lon: 113 } },
          { label: 'reverse_geocode.1', action: :reverse_geocode,
            calls: [synth_call(provider: :photon, direction: :reverse,
                               params: { 'lang' => 'en' }, coordinates: ['30', '120'],
                               url: 'https://photon.komoot.io/reverse?lang=en&lat=30&lon=120')],
            events: [{ marker: 'R-EN', result_count: 1 }],
            snapshot_before: { pickup_lat: 22, pickup_lon: 113, verify_lat: 30, verify_lon: 120 },
            snapshot_after: { review_address: 'R-EN' } },
          { label: 'reverse_geocode.2', action: :reverse_geocode,
            calls: [synth_call(provider: :photon, direction: :reverse,
                               params: { 'lang' => 'en' }, coordinates: ['30', '120'],
                               url: 'https://photon.komoot.io/reverse?lang=en&lat=30&lon=120')],
            events: [{ marker: 'EMPTY-AFTER-R-EN', result_count: 0 }],
            snapshot_before: { review_address: 'R-EN' }, snapshot_after: { review_address: 'R-EN' } }
        ],
        final: { pickup_lat: 22, pickup_lon: 113, review_address: 'R-EN', verify_lat: 30, verify_lon: 120 },
        options_context: {
          self: { geocode: nil, reverse_geocode: true, user_address: nil, latitude: :verify_lat, longitude: :verify_lon, lookup: :photon, language: 'en' },
          superclass: { geocode: true, user_address: :input_address, latitude: :pickup_lat, longitude: :pickup_lon, lookup: :nominatim, language: 'zh', params: { countrycodes: 'cn' } }
        }
      }
      c1_result = evaluate_audit(c1_scn)
      c1_codes = c1_result[:findings].map { |f| f[:code] }.uniq
      probes << probe_record('C1 子类丢失父类声明', C1_CHILD_LOST_PARENT_FORWARD, c1_codes)

      # Probe C2: forward-first twin whose forward is hijacked to Photon/en.
      c2_call = synth_call(provider: :photon, direction: :forward,
                           params: { 'lang' => 'en' }, query: '松路 10 号',
                           url: 'https://photon.komoot.io/api?lang=en&q=%E6%9D%BE%E8%B7%AF+10+%E5%8F%B7')
      c2_code = diagnose_misroute(Plan::CN_FORWARD_CALL, c2_call)
      probes << probe_record('C2 声明共用路由（正查被反查参数覆盖）', C2_SHARED_ROUTE_OVERWRITE, [c2_code])

      # Probe C3: reverse-first twin whose reverse reads pickup coords (31,121)
      # and is routed to Nominatim/zh/cn.
      c3_call = synth_call(provider: :nominatim, direction: :reverse,
                           params: { 'accept-language' => 'zh', 'countrycodes' => 'cn', 'format' => 'json' },
                           coordinates: ['31.0', '121.0'],
                           url: 'https://nominatim.openstreetmap.org/reverse?accept-language=zh&countrycodes=cn&lat=31.0&lon=121.0')
      c3_code = diagnose_misroute(Plan::EN_REVERSE_CALL, c3_call,
                                  { pickup_lat: 31.0, pickup_lon: 121.0 })
      probes << probe_record('C3 反查误读刚写入的揽收坐标', C3_REVERSE_READS_PICKUP, [c3_code])

      probes
    end

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def evaluate_route_step(check_id, description, expected, step)
      step ||= { calls: [], events: [] }
      call = step[:calls]&.first
      if call.nil?
        check = make_check(check_id, description, expected_route_summary(expected), 'NO_REQUEST',
          false, code_on_failure: TRACE_MISMATCH,
          evidence: "step=#{step[:label]} 没有发出定位请求")
        return { check: check, findings: [finding(TRACE_MISMATCH, description, check[:evidence])] }
      end

      mismatches = route_mismatches(expected, call)
      if mismatches.empty?
        check = make_check(check_id, description, expected_route_summary(expected),
          route_summary(call), true, code_on_failure: PASS, evidence: call[:url])
        { check: check, findings: [] }
      else
        code = diagnose_misroute(expected, call, step[:snapshot_before])
        check = make_check(check_id, description, expected_route_summary(expected),
          route_summary(call), false, code_on_failure: code,
          evidence: [call[:url], mismatches.join('; ')].join(' | '))
        { check: check, findings: [finding(code, description, check[:evidence])] }
      end
    end

    def snapshot_check(id, description, expected_snapshot, actual_snapshot, code:, evidence_prefix: nil)
      actual_snapshot ||= {}
      diffs = []
      expected_snapshot.each do |key, expected_value|
        actual_value = actual_snapshot[key]
        unless value_equal?(expected_value, actual_value)
          label = evidence_prefix ? "#{evidence_prefix} " : ''
          diffs << "#{label}#{key}: expected #{expected_value.inspect}, actual #{actual_value.inspect}"
        end
      end
      ok = diffs.empty?
      make_check(id, description, expected_snapshot, slice_snapshot(actual_snapshot, expected_snapshot.keys),
        ok, code_on_failure: code, evidence: diffs.join('; '))
    end

    def callback_scope_check(id, events, allowed_written_keys)
      events = Array(events).compact
      offending = []
      events.each do |event|
        writes = event[:writes] || {}
        extra = writes.keys.map(&:to_sym) - allowed_written_keys.map(&:to_sym)
        offending << { direction: event[:direction], writes: writes, extra_keys: extra } unless extra.empty?
      end
      make_check(id, '回调写列范围：每个回调只允许写其声明拥有的列',
        { allowed: allowed_written_keys }, { events: events.map { |e| { direction: e[:direction], writes: e[:writes] } }, offending: offending },
        offending.empty?, code_on_failure: WRITE_MISMATCH,
        evidence: offending.map(&:inspect).join('; '))
    end

    def slice_snapshot(snapshot, keys)
      keys.each_with_object({}) { |key, hash| hash[key] = snapshot[key] }
    end

    def finding(code, title, detail)
      { code: code, title: title, detail: detail }
    end

    def add_finding_from_check(findings, check, title)
      return if check[:status] == 'pass'
      findings << finding(check[:code], title, check[:evidence])
    end

    def synth_call(attributes)
      {
        index: 0, scenario: 'probe', step: 'probe',
        provider: attributes.fetch(:provider),
        lookup_name: attributes[:provider].to_s.capitalize,
        direction: attributes.fetch(:direction),
        url: attributes[:url],
        params: attributes[:params] || {},
        query: attributes[:query],
        coordinates: attributes[:coordinates],
        script_marker: nil, script_matched: false, script_result_count: 0
      }
    end

    def probe_record(name, expected_code, actual_codes)
      {
        probe: name,
        expected_code: expected_code,
        actual_codes: actual_codes,
        ok: actual_codes.include?(expected_code)
      }
    end
  end
end
