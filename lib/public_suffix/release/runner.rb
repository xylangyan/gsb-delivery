# frozen_string_literal: true

module PublicSuffix
  module Release

    # Orchestrates one release round: minimum-cost planning, single-file
    # rendering, dual-mouth reopening and line-by-line reconciliation, then
    # writes the reopenable artifacts and failure diagnostics.
    class Runner

      Result = Struct.new(:success, :plan, :report, :book_path, :artifact_paths, :elapsed, keyword_init: true)

      def self.call(rules:, signoff:, batch: nil, out_dir: nil, book_name: "rulebook.txt",
                    compare_suffix: true, write_artifacts: true)
        new(rules: rules, signoff: signoff, batch: batch, out_dir: out_dir,
            book_name: book_name, compare_suffix: compare_suffix,
            write_artifacts: write_artifacts).call
      end

      def initialize(rules:, signoff:, batch: nil, out_dir: nil, book_name: "rulebook.txt",
                     compare_suffix: true, write_artifacts: true)
        @rules = rules
        @signoff = signoff
        @batch = Array(batch)
        @out_dir = out_dir
        @book_name = book_name
        @compare_suffix = compare_suffix
        @write_artifacts = write_artifacts
        @started_at = Process.clock_gettime(Process::CLOCK_MONOTONIC)
      end

      def call
        plan = Planner.new(rules: @rules, signoff: @signoff, compare_suffix: @compare_suffix).call

        artifact_paths = {}
        report = nil
        book_path = nil

        if plan.feasible
          book = Rulebook.new(plan.selected)
          if @out_dir && @write_artifacts
            book_path = book.write(File.join(@out_dir, @book_name))
            artifact_paths[:book] = book_path
            artifact_paths[:selection] = ReleaseIO.write_json(File.join(@out_dir, "selection.json"), plan.to_h)
          else
            book.render
          end

          report = Reconciler.new(
            book: book_path || book,
            signoff_rows: plan.rows,
            batch_hosts: @batch,
            selected_rules: plan.selected
          ).run

          if @out_dir && @write_artifacts
            write_receipt_artifacts(artifact_paths, plan, report)
            report_h = report.to_h.merge("plan" => plan.to_h)
            artifact_paths[:reconciliation] =
              ReleaseIO.write_json(File.join(@out_dir, "reconciliation.json"), report_h)
          end
        else
          report = run_failure_gate(plan)
          if @out_dir && @write_artifacts
            book_path = write_failure_artifacts(plan, report, artifact_paths)
          end
        end

        elapsed = Process.clock_gettime(Process::CLOCK_MONOTONIC) - @started_at
        success = plan.feasible && report&.passed?

        Result.new(
          success: success,
          plan: plan,
          report: report,
          book_path: book_path,
          artifact_paths: artifact_paths,
          elapsed: elapsed
        )
      end

      private

      def write_receipt_artifacts(artifact_paths, plan, report)
        signoff_receipts = report.comparisons.map(&:receipt)
        artifact_paths[:receipts] =
          ReleaseIO.write_jsonl(File.join(@out_dir, "receipts.jsonl"), signoff_receipts)

        unless @batch.empty?
          artifact_paths[:batch_receipts] =
            ReleaseIO.write_jsonl(File.join(@out_dir, "batch-receipts.jsonl"), report.batch_receipts)
        end

        collision_h = BookWriter.collisions(plan.selected).map do |key, specs|
          { "section" => key[0].to_s, "key" => key[1], "rules" => specs.map(&:to_h) }
        end
        return if collision_h.empty?

        ReleaseIO.write_json(File.join(@out_dir, "book-collisions.json"), collision_h)
        artifact_paths[:collisions] = File.join(@out_dir, "book-collisions.json")
      end

      # On planning failure, reopen the full approved source pool so the failure
      # receipts still name verifiable hosts and the source rules involved.
      def run_failure_gate(plan)
        approved = plan.approved_rules
        book = Rulebook.new(approved)
        book.render

        Reconciler.new(
          book: book,
          signoff_rows: plan.rows,
          batch_hosts: @batch,
          selected_rules: approved
        ).run
      end

      def write_failure_artifacts(plan, report, artifact_paths)
        failure_book = File.join(@out_dir, "failure-rulebook.txt")
        BookWriter.write(failure_book, plan.approved_rules)
        artifact_paths[:failure_book] = failure_book

        failure_report = {
          "status" => "failed",
          "feasible" => false,
          "plan" => plan.to_h,
          "reconciliation" => report.to_h
        }
        artifact_paths[:failure_report] =
          ReleaseIO.write_json(File.join(@out_dir, "failure-report.json"), failure_report)

        signoff_receipts = report.comparisons.map(&:receipt)
        artifact_paths[:receipts] =
          ReleaseIO.write_jsonl(File.join(@out_dir, "receipts.jsonl"), signoff_receipts)
        unless @batch.empty?
          artifact_paths[:batch_receipts] =
            ReleaseIO.write_jsonl(File.join(@out_dir, "batch-receipts.jsonl"), report.batch_receipts)
        end

        failure_book
      end

    end

  end
end
