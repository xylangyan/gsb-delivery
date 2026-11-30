# frozen_string_literal: true

require 'json'
require 'fileutils'

module InfluxDB2
  module Replay
    # Renders the replay manifest and the checkpoint/receipt reconciliation.
    class Report
      def initialize(archive:, plan:, execution: nil)
        @archive = archive
        @plan = plan
        @execution = execution
      end

      def write(output_dir)
        FileUtils.mkdir_p(File.join(output_dir, 'bodies'))
        write_bodies(output_dir)
        File.write(File.join(output_dir, 'replay.json'), JSON.pretty_generate(manifest) + "\n")
        File.write(File.join(output_dir, 'reconciliation.json'),
                   JSON.pretty_generate(reconciliation) + "\n")
        File.write(File.join(output_dir, 'reconciliation.txt'), text_summary)
        File.join(output_dir, 'replay.json')
      end

      def manifest
        {
          feasible: @plan.feasible && @plan.within_budget?,
          infeasible_reason: @plan.infeasible_reason,
          byte_budget: @archive.byte_budget,
          total_bytes: @plan.total_bytes,
          within_budget: @plan.within_budget?,
          kept_batch_count: @plan.kept_batches.length,
          dropped_batch_count: @plan.dropped_batches.length,
          batches: @plan.kept_batches.map do |batch|
            {
              order: @archive.batches.index(batch),
              id: batch.id,
              bucket: batch.bucket,
              org: batch.org,
              precision: batch.precision,
              bytes: batch.bytes,
              body_file: "bodies/#{batch.id}.lp"
            }
          end,
          dropped_batch_ids: @plan.dropped_batches.map(&:id),
          affected_positions: @plan.affected
        }
      end

      def reconciliation
        {
          checkpoints: @plan.checkpoint_reports.map do |report|
            {
              label: report.checkpoint.label,
              field: report.checkpoint.field,
              status: report.status,
              expected: @plan.feasible ? report.checkpoint.normalized_value : nil,
              actual: report.actual&.dig(:value),
              supplier: report.supplier,
              live_status: live_checkpoint_status(report.checkpoint)
            }
          end,
          receipts: @plan.receipt_reports.map do |report|
            {
              label: report.receipt.label,
              batch_id: report.receipt.batch_id,
              line_no: report.receipt.line_no,
              expect: report.receipt.expect,
              status: report.status,
              accepted_fields: report.accepted_fields,
              rejected_fields: report.rejected_fields,
              live_status: live_receipt_status(report.receipt)
            }
          end,
          write_errors: @execution ? @execution.write_errors.map(&:to_h) : []
        }
      end

      def text_summary
        lines = []
        feasible = @plan.feasible && @plan.within_budget?
        lines << "feasible=#{feasible}"
        lines << "kept_batches=#{@plan.kept_batches.length} dropped_batches=#{@plan.dropped_batches.length}"
        lines << "total_bytes=#{@plan.total_bytes} budget=#{@archive.byte_budget.inspect}"
        lines << ''
        lines << 'checkpoints'
        @plan.checkpoint_reports.each do |report|
          lines << "  [#{report.status}] #{report.checkpoint.label} " \
                   "actual=#{report.actual&.dig(:value).inspect} supplier=#{report.supplier.inspect} " \
                   "live=#{live_checkpoint_status(report.checkpoint).inspect}"
        end
        lines << ''
        lines << 'receipts'
        @plan.receipt_reports.each do |report|
          lines << "  [#{report.status}] #{report.receipt.label} " \
                   "accepted=#{report.accepted_fields.inspect} rejected=#{report.rejected_fields.inspect} " \
                   "live=#{live_receipt_status(report.receipt).inspect}"
        end
        unless @plan.affected.empty?
          lines << ''
          lines << 'affected_positions'
          @plan.affected.each { |position| lines << "  - #{position[:kind]}: #{position[:label]} #{position[:detail]}" }
        end
        lines.join("\n") + "\n"
      end

      private

      def write_bodies(output_dir)
        @plan.kept_batches.each do |batch|
          File.write(File.join(output_dir, 'bodies', "#{batch.id}.lp"), batch.body)
        end
      end

      def live_checkpoint_status(checkpoint)
        return nil unless @execution

        result = @execution.checkpoint_results.find { |item| item.checkpoint.equal?(checkpoint) }
        result&.status
      end

      def live_receipt_status(receipt)
        return nil unless @execution

        result = @execution.receipt_results.find { |item| item.receipt.equal?(receipt) }
        result&.status
      end
    end
  end
end
