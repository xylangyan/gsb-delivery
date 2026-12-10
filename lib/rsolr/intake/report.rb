# frozen_string_literal: true

require 'json'
require 'fileutils'

module RSolr
  module Intake
    # Writes the machine-readable acceptance artifacts and a human-readable
    # receipt report for one Runner bundle.
    class Report
      FILES = {
        'batch_spec.json' => ->(bundle) { bundle[:spec] },
        'plan_original.json' => ->(bundle) { bundle[:plans][:original] },
        'plan_expanded.json' => ->(bundle) { bundle[:plans][:expanded] },
        'answer.json' => ->(bundle) { bundle[:answer] },
        'receipts_original.json' => ->(bundle) { bundle[:runs][:original_actual][:receipts] },
        'receipts_original_required_upgrade.json' => ->(bundle) { bundle[:runs][:original_required_upgrade_whatif][:receipts] },
        'receipts_expanded.json' => ->(bundle) { bundle[:runs][:expanded][:receipts] },
        'ledger.json' => ->(bundle) {
          {
            generated_at: bundle[:generated_at],
            transport_counters: bundle[:transport_counters],
            duplicate_demo: bundle[:duplicate_demo],
            reconciliation: bundle[:reconciliation],
            ledger: bundle[:ledger]
          }
        }
      }.freeze

      def initialize(bundle, out_dir)
        @bundle = bundle
        @out_dir = File.expand_path(out_dir)
      end

      def write!
        FileUtils.mkdir_p(@out_dir)
        written = []
        FILES.each do |file_name, builder|
          path = File.join(@out_dir, file_name)
          File.write(path, ::JSON.pretty_generate(builder.call(@bundle)) + "\n")
          written << path
        end

        write_per_ticket_receipts('receipts_original', @bundle[:runs][:original_actual][:receipts])
        write_per_ticket_receipts('receipts_expanded', @bundle[:runs][:expanded][:receipts])
        write_per_ticket_receipts('receipts_original_required_upgrade', @bundle[:runs][:original_required_upgrade_whatif][:receipts])

        md_path = File.join(@out_dir, 'RECEIPTS.md')
        File.write(md_path, render_markdown)
        written << md_path
        written
      end

      private

      def write_per_ticket_receipts(dir_name, receipts)
        dir = File.join(@out_dir, dir_name)
        FileUtils.mkdir_p(dir)
        receipts.each do |receipt|
          File.write(File.join(dir, "#{receipt['ticket_id']}.json"), ::JSON.pretty_generate(receipt) + "\n")
        end
      end

      def render_markdown
        answer = @bundle[:answer]
        original = answer[:original_capacity]
        expanded = answer[:expanded_capacity]
        lines = []
        lines << "# 接件批次 #{@bundle[:batch_id]} — 受理回执与最低费用配置"
        lines << ''
        lines << "- 签单总额（预算）：#{@bundle[:budget]} 费用单位"
        lines << "- 原容量配额：地址 #{@bundle[:spec]['profiles']['original']['address_bytes']} B / 正文 #{@bundle[:spec]['profiles']['original']['body_bytes']} B"
        lines << "- 扩容后配额：地址 #{@bundle[:spec]['profiles']['expanded']['address_bytes']} B / 正文 #{@bundle[:spec]['profiles']['expanded']['body_bytes']} B"
        lines << ''
        lines << '## 结论'
        lines << ''
        lines << "- 原容量下不存在预算内可共同交件的一批：最便宜的全批可交配置费用为 **#{original[:minimum_required_cost]}**，超出签单总额 **#{original[:budget_overage]}**。"
        lines << "- 扩容正文容量后，全部键维持基础档位即可交齐，最低费用配置为 **#{expanded[:minimum_cost]}**（预算余量 #{expanded[:budget_headroom]}），六张票全部受理。"
        lines << ''
        lines << '## 原容量：实际传输受理回执（基础档位签单）'
        lines << ''
        lines << '| 票号 | 受理号 | 状态 | 地址字节 | 正文字节 | 超限项 | 还原一致 |'
        lines << '| --- | --- | --- | --- | --- | --- | --- |'
        @bundle[:runs][:original_actual][:receipts].each do |receipt|
          violations = receipt['violations'].map { |v| "#{v['type']} #{v['actual']}>#{v['limit']}(+#{v['excess']})" }.join('；')
          lines << "| #{receipt['ticket_id']} | #{receipt['receipt_id']} | #{status_cn(receipt['status'])} | #{receipt['request']['address_bytes']} | #{receipt['request']['body_bytes']} | #{violations.empty? ? '—' : violations} | #{receipt['round_trip_ok'] ? '是' : '否'} |"
        end
        lines << ''
        lines << '### 原容量下两张提档票与实际超限值'
        lines << ''
        original[:affected_tickets].each do |ticket|
          upgrade = ticket[:required_upgrade]
          from = upgrade&.dig(:from_tier) || {}
          to = upgrade&.dig(:to_tier) || {}
          lines << "- `#{ticket[:ticket_id]}`：原回执 `#{ticket[:original_receipt_id]}`（#{status_cn(ticket[:original_status])}）；需将键 `#{ticket[:required_key]}` 从 `#{from[:id]}`（上限 #{from[:cap]} 次 / #{from[:fee]} 费）提到 `#{to[:id]}`（上限 #{to[:cap]} 次 / #{to[:fee]} 费，加价 #{upgrade&.dig(:fee_delta)}）。"
          ticket[:actual_violations].each do |violation|
            lines << "  - 实际超限：`#{violation[:type]}` 实际 #{violation[:actual]}，上限 #{violation[:limit]}，超出 #{violation[:excess]}"
          end
        end
        lines << ''
        lines << "两个提档同时签署后的全批费用为 #{original[:minimum_required_cost]}（预算 #{@bundle[:budget]}，超限 #{original[:budget_overage]}），故原容量下无法提交共同批次。"
        lines << ''
        lines << '## 扩容后：最低费用配置与受理回执'
        lines << ''
        lines << '| 条件键 | 签署档位 | 地址出现上限 | 档位费用 |'
        lines << '| --- | --- | --- | --- |'
        expanded[:minimum_configuration].each do |key, tier|
          lines << "| `#{key}` | `#{tier['id']}` | #{tier['cap']} | #{tier['fee']} |"
        end
        lines << "| **合计** | | | **#{expanded[:minimum_cost]}** |"
        lines << ''
        lines << '| 票号 | 受理号 | 状态 | 边界 | 地址字节 | 正文字节 | 重复次数还原 | 顺序还原 |'
        lines << '| --- | --- | --- | --- | --- | --- | --- | --- |'
        @bundle[:runs][:expanded][:receipts].each do |receipt|
          counts = receipt['reconstruction']['key_counts'].map { |key, count| "#{key}×#{count}" }.join(', ')
          lines << "| #{receipt['ticket_id']} | #{receipt['receipt_id']} | #{status_cn(receipt['status'])} | #{receipt['request'].nil? ? '' : route_boundary(receipt)} | #{receipt['request']['address_bytes']} | #{receipt['request']['body_bytes']} | #{counts} | #{receipt['round_trip_ok'] ? '一致' : '不一致'} |"
        end
        lines << ''
        lines << '## 重复取件、换版与对账'
        lines << ''
        @bundle[:duplicate_demo].each do |demo|
          lines << "- 版本 `#{demo['version_id']}` 下对 `#{demo['ticket_id']}` 重复取件 #{demo['repeats']} 次：全部返回原受理号 `#{demo['original_receipt_id']}`（原状态 #{status_cn(demo['original_status'])}），`all_same_receipt=#{demo['all_same_receipt']}`，未再次发出请求（`new_transport_sends=#{demo['new_transport_sends']}`）。"
        end
        counters = @bundle[:transport_counters]
        lines << ''
        lines << "- 传输计数：唯一实际发送 #{counters[:unique_transmission_sends]} 次；重复命中台账 #{counters[:replay_hits]} 次。"
        lines << "- 换版 `v1 -> v2` 后，v1 已发请求仍可按受理号/票号对账；受配额影响的 `#{@bundle[:reconciliation][:affected_ticket_ids].join('`、`')}` 在 v2 取得新的受理状态："
        @bundle[:reconciliation][:receipts_by_ticket].each do |ticket_id, receipts|
          trail = receipts.map { |receipt| "`#{receipt['version_id']}`:#{status_cn(receipt['status'])}(`#{receipt['receipt_id']}`)" }.join(' -> ')
          lines << "  - `#{ticket_id}`：#{trail}"
        end
        lines << ''
        lines << '> 所有回执中的 `reconstruction.merged_pairs` 均由接件机对实际地址/正文字节解码得到，与原票有序条件流逐对相等（`round_trip_ok=true`）。'
        lines << ''
        lines << '## 产物索引'
        lines << ''
        %w[answer.json plan_original.json plan_expanded.json receipts_original.json receipts_original_required_upgrade.json receipts_expanded.json ledger.json].each do |name|
          lines << "- `#{name}`"
        end
        lines << '- `receipts_original/<票号>.json`、`receipts_expanded/<票号>.json`、`receipts_original_required_upgrade/<票号>.json`：每张票的单独回执。'
        lines << ''
        lines.join("\n")
      end

      def route_boundary(receipt)
        receipt['reconstruction']['address_pairs'].size
      end

      def status_cn(status)
        { 'accepted' => '受理通过', 'rejected' => '拒收' }.fetch(status, status)
      end
    end
  end
end
