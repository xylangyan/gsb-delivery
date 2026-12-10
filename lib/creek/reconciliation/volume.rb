# frozen_string_literal: true

require 'json'
require 'fileutils'

module Creek
  module Reconciliation
    class RoundResult
      attr_reader :number, :label, :findings, :scope, :signoff_records

      def initialize(number:, label:, findings:, scope:, signoff_records: [])
        @number = number
        @label = label
        @findings = findings
        @scope = scope
        @signoff_records = signoff_records
      end

      def findings_by_id
        @findings.each_with_object({}) { |finding, acc| acc[finding.record_id] = finding }
      end

      def to_h
        {
          number: @number,
          label: @label,
          signoff_records: @signoff_records.map(&:to_h),
          findings: @findings.map(&:to_h),
          scope: @scope
        }
      end
    end

    # The reopenable reconciliation volume: immutable first-issue snapshot plus
    # the revision round that only touches records affected by sign-offs or
    # supplementary evidence.
    class Volume
      TOOL_NAME = 'creek-reconciliation'
      TOOL_VERSION = Creek::VERSION

      attr_reader :job, :case_id, :title, :created_at, :rounds, :revision_diff

      def initialize(job)
        @job = job
        @case_id = job.case_id
        @title = job.title || '库存盘点两版差异核对卷'
        @created_at = Time.now
        @rounds = []
        @revision_diff = []
      end

      def add_round(round)
        @rounds << round
      end

      def first_round
        @rounds.first
      end

      def latest_round
        @rounds.last
      end

      def mark_revision_diff!
        return if @rounds.size < 2

        first_by_id = @rounds[0].findings_by_id
        @rounds[1].findings.each do |finding|
          previous = first_by_id[finding.record_id]
          next unless previous

          status_changed = previous.status != finding.status
          evidence_changed = evidence_signature(previous) != evidence_signature(finding)
          touched = status_changed || evidence_changed || !finding.revision_actions.empty?
          finding.changed_vs_first = status_changed
          finding.revision_touched = touched
          next unless touched

          @revision_diff << {
            record_id: finding.record_id,
            order_no: finding.item.order_no,
            field: finding.item.field,
            first_status: previous.status,
            first_status_label: Dictionary.status_label(previous.status),
            revision_status: finding.status,
            revision_status_label: Dictionary.status_label(finding.status),
            status_changed: status_changed,
            evidence_changed: evidence_changed,
            actions: finding.revision_actions,
            first_summary: previous.summary,
            revision_summary: finding.summary
          }
        end
      end

      def status_counts(round = latest_round)
        round.findings.group_by(&:status).transform_values(&:size)
      end

      def to_h
        {
          tool: TOOL_NAME,
          tool_version: TOOL_VERSION,
          case_id: @case_id,
          title: @title,
          generated_at: @created_at.iso8601,
          semantics: {
            date_systems: '甲=1900(epoch 1899-12-30); 乙=1904(epoch 1904-01-01); 同日历日序号差 1462',
            zero_rule: '显式 0 始终作为数值/日期序号保留，不得重开为空白',
            identity_rule: '以发件登记的工作表永久编号(sheetId)归属，表可重排改名；其他永久编号下同号不合并'
          },
          job: @job.to_h,
          summary: {
            rounds: @rounds.size,
            latest_status_counts: status_counts,
            revision_changed_records: @revision_diff.size
          },
          revision_diff: @revision_diff,
          rounds: @rounds.map(&:to_h)
        }
      end

      def write_json(path)
        FileUtils.mkdir_p(File.dirname(File.expand_path(path)))
        File.write(path, JSON.pretty_generate(to_h), encoding: 'UTF-8')
        path
      end

      def write_xlsx(path)
        VolumeWriter.new(self).write(path)
      end

      private

      def evidence_signature(finding)
        [
          finding.status,
          finding.jia_location&.evidence&.to_h&.slice(:permanent_id, :cell, :raw_value, :value_kind, :num_fmt_id),
          finding.yi_locations.map do |location|
            [
              location.evidence&.permanent_id,
              location.evidence&.cell,
              location.evidence&.raw_value,
              location.evidence&.value_kind,
              location.revoked ? 1 : 0
            ]
          end
        ]
      end
    end
  end
end
