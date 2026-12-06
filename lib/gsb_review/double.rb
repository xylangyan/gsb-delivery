# frozen_string_literal: true

require_relative 'model'

module GsbReview
  # 离线补查替身：用案件目录 receipts.yml 里存档的回执模拟“补查票号”服务。
  # 替身只回放该票已声明探针的固定粒度结果；回执里出现票单未声明的行/列/粒度时
  # 直接拒绝，杜绝把粗粒度证据拼接成本来没记录的 Ruby 类型。
  class LookupDouble
    Receipt = Struct.new(:ticket, :records, :offline, keyword_init: true) do
      def to_h
        {
          'ticket_id' => ticket.id,
          'price' => ticket.price,
          'offline_double' => true,
          'records' => records.map(&:to_h)
        }
      end
    end

    attr_reader :case_

    def initialize(case_)
      @case_ = case_
    end

    # 取回一张票的离线回执（一票多探针，费用与服务端一样只对应票本身一次）。
    def fetch(ticket_id)
      ticket = case_.ticket(ticket_id)
      raise UnknownTicketError, "目录中没有可补查票号 #{ticket_id.inspect}" if ticket.nil?

      entries = case_.receipt_records(ticket.id)
      if entries.empty?
        raise MissingReceiptError,
              "票 #{ticket.id} 没有离线替身回执（#{case_.dir}/receipts.yml 未存档）"
      end

      entries.each do |record|
        unless ticket.probes.any? { |probe| probe.same_probe?(record.probe) }
          raise UnscheduledProbeError,
                "票 #{ticket.id} 的回执包含未声明探针 第#{record.row}行 #{record.field} [#{record.granularity}]；" \
                "该票固定可见范围为 #{ticket.probe_signatures.inspect}，不允许拼接"
        end
      end

      Receipt.new(ticket: ticket, records: entries, offline: true)
    end

    # 按规划票单顺序取回全部回执（票单升序，便于固定复现）。
    def fetch_plan(plan)
      plan.tickets.sort_by { |t| t.id.to_s }.map { |ticket| fetch(ticket.id) }
    end
  end
end
