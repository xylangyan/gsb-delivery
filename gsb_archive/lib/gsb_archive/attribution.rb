# frozen_string_literal: true

require "http"

module GSBArchive
  # One report-vs-initiation candidate after replaying the real chain.
  Candidate = Struct.new(:report, :replay, keyword_init: true) do
    def initiation_id
      replay.spec.id
    end

    def url_match?
      AttributionEngine.url_token_matches?(report.registered_url, replay.final_url)
    end

    def digest_match?
      report.claimed_sha256 && replay.terminal_body_sha256 == report.claimed_sha256
    end

    def receipt
      report.receipt_id ? replay.archive.receipt(report.receipt_id) : nil
    end

    def receipt_valid_for_terminal?
      receipt&.matches_terminal?(
        replay.terminal_capture_id,
        replay.final_url,
        replay.terminal_body_sha256
      ) || false
    end
  end

  # Verdict for a single daily report.
  ReportVerdict = Struct.new(
    :report, :candidates, :url_matches, :digest_matches, :chosen,
    :verdict, :reason, keyword_init: true
  )

  class ReportVerdict
    VERDICT_ATTRIBUTED = :attributed
    VERDICT_AMBIGUOUS = :ambiguous_multiple_bodies
    VERDICT_NO_DIGEST_MATCH = :no_digest_match
    VERDICT_RECEIPT_INVALID = :receipt_invalid

    def to_h
      {
        report: report.to_h,
        verdict: verdict,
        reason: reason,
        chosen_initiation: chosen&.initiation_id,
        chosen_capture: chosen&.replay&.terminal_capture_id,
        chosen_final_url: chosen&.replay&.final_url,
        chosen_body_sha256: chosen&.replay&.terminal_body_sha256,
        candidate_initiations: candidates.map(&:initiation_id),
        url_match_initiations: url_matches.map(&:initiation_id),
        digest_match_initiations: digest_matches.map(&:initiation_id),
        receipt_valid: candidates.to_h { |candidate| [candidate.initiation_id, candidate.receipt_valid_for_terminal?] },
        action_sequences: url_matches.map { |candidate| candidate.replay.hops.map(&:action_line) }
      }
    end
  end

  # Reconciles each daily report against the replayed chains using the full
  # evidence package: registered URL token + physical body digest + signed
  # receipt, never URL shape alone.
  class AttributionEngine
    attr_reader :archive, :replays

    # @param replays [Hash<String, ChainReplay>] keyed by initiation id
    def initialize(archive, replays)
      @archive = archive
      @replays = replays
    end

    def attribute(report)
      candidates = report.allowed_initiation_ids.map do |initiation_id|
        replay = @replays.fetch(initiation_id)
        Candidate.new(report: report, replay: replay)
      end

      url_matches = candidates.select(&:url_match?)
      digest_matches = url_matches.select(&:digest_match?)

      if report.signed && report.receipt_id
        receipt_candidates = digest_matches.select(&:receipt_valid_for_terminal?)
        if digest_matches.one? && receipt_candidates.one?
          chosen = digest_matches.first
          return ReportVerdict.new(
            report: report, candidates: candidates, url_matches: url_matches,
            digest_matches: digest_matches, chosen: chosen,
            verdict: ReportVerdict::VERDICT_ATTRIBUTED,
            reason: "完整链路重放终点正文的 SHA-256 与日报已签摘要一致，且签单 " \
                    "#{report.receipt_id} 对 #{chosen.replay.terminal_capture_id}/" \
                    "#{chosen.replay.final_url} 的 HMAC 校验通过"
          )
        end

        if digest_matches.empty?
          return ReportVerdict.new(
            report: report, candidates: candidates, url_matches: url_matches,
            digest_matches: [], chosen: nil,
            verdict: ReportVerdict::VERDICT_NO_DIGEST_MATCH,
            reason: "URL 可匹配 #{url_matches.map(&:initiation_id).join(", ")}，" \
                    "但没有任何完整链路终点正文摘要等于日报登记的实物摘要；拒绝签单"
          )
        end

        ReportVerdict.new(
          report: report, candidates: candidates, url_matches: url_matches,
          digest_matches: digest_matches, chosen: nil,
          verdict: ReportVerdict::VERDICT_RECEIPT_INVALID,
          reason: "摘要命中但签单校验未通过，证据不足，不直接签"
        )
      end

      # Unsigned report with no usable digest: multiple complete matches that
      # land on different bodies must be presented as before/after action
      # sequences; the engine refuses to guess.
      if url_matches.size >= 2
        ReportVerdict.new(
          report: report, candidates: candidates, url_matches: url_matches,
          digest_matches: [], chosen: nil,
          verdict: ReportVerdict::VERDICT_AMBIGUOUS,
          reason: "登记标识 #{report.registered_url.inspect} 在允许归属表内有 " \
                  "#{url_matches.size} 条完整匹配，分别落到不同正文 " \
                  "(#{url_matches.map { |c| "#{c.initiation_id}→#{c.replay.terminal_capture_id}" }.join("；")})；" \
                  "日报无已签摘要可裁决，按要求给出各条前后动作，不直接猜"
        )
      elsif url_matches.one?
        chosen = url_matches.first
        ReportVerdict.new(
          report: report, candidates: candidates, url_matches: url_matches,
          digest_matches: [], chosen: chosen,
          verdict: ReportVerdict::VERDICT_AMBIGUOUS,
          reason: "仅一条 URL 完整匹配，但日报缺少已签摘要，归属仍需签单确认"
        )
      else
        ReportVerdict.new(
          report: report, candidates: candidates, url_matches: [],
          digest_matches: [], chosen: nil,
          verdict: ReportVerdict::VERDICT_NO_DIGEST_MATCH,
          reason: "没有任何允许请求的完整链路与登记 URL 匹配"
        )
      end
    end

    def attribute_all
      @archive.reports.values.map { |report| attribute(report) }
    end

    # URL-index matching rule used by the archive registry at the time:
    #   * an absolute registered URL is compared normalized against the
    #     replayed terminal URL;
    #   * a bare token such as "pack" matches any terminal URL whose last path
    #     segment is that token (this is exactly the over-broad registration
    #     that made the two copies indistinguishable by URL alone).
    def self.url_token_matches?(registered, final_url)
      return false if registered.nil? || final_url.nil?

      if registered.match?(%r{\Ahttps?://})
        return HTTP::URI.parse(registered) == HTTP::URI.parse(final_url)
      end

      final_path = HTTP::URI.parse(final_url).path.to_s
      last_segment = final_path.split("/").reject(&:empty?).last.to_s
      last_segment == registered
    end

    # Enumerate every report→initiation assignment for a group of reports and
    # score each combination against the signed digests. The URL-only
    # "swapped" guess is one of these combinations and is rejected by the
    # different reports' signed summaries.
    def assignment_analysis(report_ids)
      reports = report_ids.map { |id| @archive.report(id) }
      option_sets = reports.map { |report| report.allowed_initiation_ids }
      combinations = option_sets.first.product(*option_sets[1..])

      rows = combinations.map do |assignment_values|
        assignment = reports.zip(assignment_values).to_h { |report, initiation_id| [report.id, initiation_id] }
        checks = reports.map do |report|
          initiation_id = assignment[report.id]
          replay = @replays.fetch(initiation_id)
          digest_ok = report.claimed_sha256 && replay.terminal_body_sha256 == report.claimed_sha256
          receipt = report.receipt_id ? @archive.receipt(report.receipt_id) : nil
          receipt_ok = receipt&.matches_terminal?(
            replay.terminal_capture_id, replay.final_url, replay.terminal_body_sha256
          ) || false
          {
            report_id: report.id,
            assigned_initiation: initiation_id,
            assigned_terminal_capture: replay.terminal_capture_id,
            assigned_final_url: replay.final_url,
            registered_digest: report.claimed_sha256,
            chain_digest: replay.terminal_body_sha256,
            digest_match: digest_ok,
            receipt_valid: receipt_ok
          }
        end
        {
          assignment: assignment,
          all_digests_match: checks.all? { |check| check[:digest_match] },
          all_receipts_valid: checks.all? { |check| check[:receipt_valid] },
          checks: checks
        }
      end

      truth = rows.find { |row| row[:all_receipts_valid] }
      url_only_swapped = rows.find do |row|
        row[:assignment] == { "RIBO-02" => "REQ-ROOT-01", "RIBO-03" => "REQ-COLD-01" }
      end

      {
        reports: report_ids,
        rows: rows,
        truth_assignment: truth&.fetch(:assignment),
        url_only_swapped_row: url_only_swapped
      }
    end
  end
end
