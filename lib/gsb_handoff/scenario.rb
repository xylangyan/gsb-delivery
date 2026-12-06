# frozen_string_literal: true

module GsbHandoff
  # The frozen synthetic fixture scenario.  Every host, path and clock
  # is invented; no network address is ever requested.
  #
  # The canonical example from the task lives in group G1:
  #   * A is the parent-domain item, created at logical 100.5s with
  #     Max-Age 3, so its true expiry is 103.5s (cookies.txt stores the
  #     floored integer 103).
  #   * B is the child-domain same-name/same-path item, created at
  #     101.5s; its value is lexicographically earlier than A's, but
  #     the native comparator reaches value only after creation time,
  #     so the native outbound order at 102s is A then B.
  #
  # G2 exercises a mid-shift expiry correction via same-scope
  # re-registration; the bulk chunks supply four thousand ordinary
  # non-conflicting records and permits.
  module Scenario
    CLOCK_ANCHOR_UNIX = 1_893_456_000     # 2030-01-01T00:00:00Z, synthetic clock base

    A_ID = 'A'
    B_ID = 'B'
    A2_ID = 'A2'
    B2_ID = 'B2'
    REVOCATION_PERMIT = 'P-A-EXP'

    G1_CHILD_URL = 'http://child.g1-parent.gsb/'
    G1_PARENT_URL = 'http://g1-parent.gsb/'
    G2_URL = 'http://app.g2-root.gsb/app/'
    BULK_URLS = {
      'a' => 'http://edge.bulk-a.gsb/',
      'b' => 'http://edge.bulk-b.gsb/',
      'c' => 'http://edge.bulk-c.gsb/',
    }.freeze

    extend self

    def clock
      @clock ||= Clock.new(CLOCK_ANCHOR_UNIX)
    end

    # All cookie records in native add order (which determines the
    # physical record order inside the grouped cookies.txt).
    def records
      @records ||= build_records
    end

    def record_by_id(id)
      records.find { |r| r[:id] == id } || raise(KeyError, "unknown scenario record #{id}")
    end

    # Shift definitions as plain hashes consumed by ShiftDefinition.
    # Expectations are filled in by the builder through the production
    # replay engine rather than hand-authored.
    def shift_specs
      [
        {
          'id' => 'S1-main-chain',
          'title' => '主班次：导出后依次访问，回验 A/B 顺序与到期边界',
          'artifact' => 'handoff/cookies.txt',
          'tags' => ['strict-times'],
          'steps' => [
            { 'at' => '102.00', 'url' => G1_CHILD_URL },
            { 'at' => '102.00', 'url' => G1_PARENT_URL },
            { 'at' => '103.25', 'url' => G1_CHILD_URL },
            { 'at' => '103.50', 'url' => G1_CHILD_URL },
          ],
        },
        {
          'id' => 'S2-correction-b',
          'title' => '更正班次：从 102 继续，同一作用域重登 B 后复核排序',
          'artifact' => 'handoff/cookies.txt',
          'tags' => ['strict-times'],
          'steps' => [
            { 'at' => '102.00', 'url' => G1_CHILD_URL },
            {
              'at' => '102.75', 'url' => G1_CHILD_URL,
              'work_orders' => [
                {
                  'id' => 'WO-B-REV2',
                  'register' => {
                    'name' => 'pair',
                    'value' => 'aaa-B-child-rev2',
                    'domain' => 'child.g1-parent.gsb',
                    'for_domain' => false,
                    'path' => '/',
                    'created_at' => '102.75',
                    'expires_at' => '1200.0',
                  },
                },
              ],
            },
            { 'at' => '103.00', 'url' => G1_CHILD_URL },
            { 'at' => '104.00', 'url' => G1_CHILD_URL },
          ],
        },
        {
          'id' => 'S3-fresh-unvisited',
          'title' => '新开班次：从未访问的导出件开班，工单更正 A2 到期时刻',
          'artifact' => 'handoff/cookies.unvisited.txt',
          'tags' => ['strict-times'],
          'steps' => [
            { 'at' => '505.00', 'url' => G2_URL },
            {
              'at' => '508.00', 'url' => G2_URL,
              'work_orders' => [
                {
                  'id' => 'WO-A2-EXP',
                  'register' => {
                    'name' => 'tok',
                    'value' => 'v-A2-root',
                    'domain' => 'g2-root.gsb',
                    'for_domain' => true,
                    'path' => '/app',
                    'created_at' => '508.00',
                    'expires_at' => '600.0',
                  },
                },
              ],
            },
            { 'at' => '512.00', 'url' => G2_URL },
            { 'at' => '601.00', 'url' => G2_URL },
          ],
        },
        {
          'id' => 'S4-bulk-scale',
          'title' => '规模班次：四千条常规不冲突记录的完整顺序与成员',
          'artifact' => 'handoff/cookies.txt',
          'tags' => ['scale'],
          'steps' => [
            { 'at' => '2000.00', 'url' => BULK_URLS['a'] },
            { 'at' => '2000.00', 'url' => BULK_URLS['b'] },
            { 'at' => '2000.00', 'url' => BULK_URLS['c'] },
          ],
        },
      ]
    end

    # Permission specs in registration order.  Entry refs use
    # scenario record ids; the builder resolves them to physical
    # record occurrence numbers after scanning the file.
    def permit_specs
      group_permits + routine_permit_specs
    end

    def group_permits
      [
        {
          id: REVOCATION_PERMIT, kind: 'single', cost: 4,
          entries: [{ ref: A_ID, field: 'expires_at', value: '103.5' }],
          note: 'A 的实际有效到期许可：唯一覆盖 A 真实到期时刻的单条许可',
        },
        {
          id: 'P-A-CRE', kind: 'single', cost: 2,
          entries: [{ ref: A_ID, field: 'created_at', value: '100.5' }],
        },
        {
          id: 'P-B-CRE', kind: 'single', cost: 2,
          entries: [{ ref: B_ID, field: 'created_at', value: '101.5' }],
        },
        {
          id: 'P-B-EXP', kind: 'single', cost: 1,
          entries: [{ ref: B_ID, field: 'expires_at', value: '900.25' }],
          note: '近组诱饵：常规检查时刻不依赖该精度',
        },
        {
          id: 'P-G2-BATCH', kind: 'batch', cost: 2,
          entries: [
            { ref: A2_ID, field: 'created_at', value: '500.25' },
            { ref: A2_ID, field: 'expires_at', value: '510.25' },
            { ref: B2_ID, field: 'created_at', value: '501.75' },
            { ref: B2_ID, field: 'expires_at', value: '900.0' },
          ],
          note: '批许可：G2 整组四个时刻必须整体采用',
        },
        {
          id: 'P-G2A-CRE-CHEAP', kind: 'single', cost: 1,
          entries: [{ ref: A2_ID, field: 'created_at', value: '500.25' }],
          note: '与批许可在 A2.created_at 上重叠且原值相同',
        },
        {
          id: 'P-G2A-CRE-DEAR', kind: 'single', cost: 5,
          entries: [{ ref: A2_ID, field: 'created_at', value: '500.25' }],
          note: '同值重叠的更贵单条许可',
        },
        {
          id: 'P-G2B-CRE', kind: 'single', cost: 2,
          entries: [{ ref: B2_ID, field: 'created_at', value: '501.75' }],
        },
        {
          id: 'P-G2A-CRE-WRONG', kind: 'single', cost: 1,
          entries: [{ ref: A2_ID, field: 'created_at', value: '999.0' }],
          note: '冲突值诱饵：与 500.25 的重叠许可不可同时合法选用',
        },
        {
          id: 'P-G2A-EXP-SOLO', kind: 'single', cost: 3,
          entries: [{ ref: A2_ID, field: 'expires_at', value: '510.25' }],
        },
      ]
    end

    def routine_permit_specs
      routine_records.map.with_index do |record, index|
        {
          id: format('P-R-%04d', index + 1),
          kind: 'single',
          cost: (index % 7) + 1,
          entries: [{ ref: record[:id], field: 'expires_at', value: '100000.0' }],
        }
      end
    end

    def routine_records
      @routine_records ||= build_routine_records
    end

    private

    def build_records
      records = []
      records.concat(bulk_chunk('a', 1000, 0))
      records << canonical_a
      records << canonical_b
      records.concat(bulk_chunk('b', 1000, 1000))
      records << g2_a
      records << g2_b
      records.concat(bulk_chunk('c', 2000, 2000))
      records
    end

    def build_routine_records
      build_records.reject { |r| [A_ID, B_ID, A2_ID, B2_ID].include?(r[:id]) }
    end

    def bulk_chunk(chunk, count, offset)
      count.times.map do |i|
        global = offset + i
        {
          id: format('R-%04d', global + 1),
          kind: 'routine',
          name: format('routine-%s-%04d', chunk, i),
          value: format('rv-%s-%04d', chunk, i),
          domain: "bulk-#{chunk}.gsb",
          for_domain: true,
          path: '/',
          secure: false,
          httponly: false,
          created_at: '1000.0',
          expires_at: '100000.0',
        }
      end
    end

    def canonical_a
      {
        id: A_ID,
        kind: 'same-name-group-g1-parent',
        name: 'pair',
        value: 'zzz-A-parent', # byte-wise later than B's value
        domain: 'g1-parent.gsb',
        for_domain: true,
        path: '/',
        secure: false,
        httponly: false,
        created_at: '100.5',
        max_age: 3, # true expiry = 103.5
      }
    end

    def canonical_b
      {
        id: B_ID,
        kind: 'same-name-group-g1-child',
        name: 'pair',
        value: 'aaa-B-child', # lexicographically earlier than A's value
        domain: 'child.g1-parent.gsb',
        for_domain: false,
        path: '/',
        secure: false,
        httponly: false,
        created_at: '101.5',
        expires_at: '900.25',
      }
    end

    def g2_a
      {
        id: A2_ID,
        kind: 'same-name-group-g2-parent',
        name: 'tok',
        value: 'v-A2-root',
        domain: 'g2-root.gsb',
        for_domain: true,
        path: '/app',
        secure: false,
        httponly: false,
        created_at: '500.25',
        max_age: 10, # true expiry = 510.25
      }
    end

    def g2_b
      {
        id: B2_ID,
        kind: 'same-name-group-g2-child',
        name: 'tok',
        value: 'aaa-B2-app',
        domain: 'app.g2-root.gsb',
        for_domain: false,
        path: '/app',
        secure: false,
        httponly: false,
        created_at: '501.75',
        expires_at: '900.0',
      }
    end
  end
end
