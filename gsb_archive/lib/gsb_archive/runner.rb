# frozen_string_literal: true

require "json"

require_relative "archive"
require_relative "transport"
require_relative "replay"
require_relative "attribution"

module GSBArchive
  # Runs the complete offline reconstruction: the three real initiations under
  # the workbench defaults (strict=true, max_hops=5), the two counterfactual
  # 303→302 experiments, the capture single-use guard self-check, and the
  # report attribution / URL-only swap analysis.
  class Audit
    DEFAULT_STRICT = true
    DEFAULT_MAX_HOPS = 5

    Result = Struct.new(
      :archive, :registry, :real_replays, :experiment_replays,
      :verdicts, :swap_analysis, :guard_reuse_error, :settings,
      keyword_init: true
    ) do
      def to_h
        {
          task: "GSB1109-PERSONAL-60099",
          generated_at: "2026-12-06 (synthetic offline reconstruction)",
          offline: true,
          network_requests: 0,
          initial_settings: settings,
          archive: archive.to_h,
          capture_use_ledger: registry.all_usages.map(&:to_h),
          single_use_guard_self_check: {
            capture_id: "CAP-ROOT-01",
            first_actor: "REQ-ROOT-01",
            second_actor: "REQ-COLD-01",
            rejected: !guard_reuse_error.nil?,
            error_class: guard_reuse_error&.class&.name,
            error_message: guard_reuse_error&.message
          },
          real_replays: real_replays.values.map(&:to_h),
          experiment_replays: experiment_replays.map(&:to_h),
          verdicts: verdicts.map(&:to_h),
          url_only_swap_analysis: swap_analysis
        }
      end
    end

    def self.run
      new.run
    end

    def run
      archive = Fixture.build
      registry = UseRegistry.new

      real_replays = {}
      archive.initiations.each_value do |initiation|
        replay = ChainReplay.new(
          archive, initiation, registry: registry,
          strict: DEFAULT_STRICT, max_hops: DEFAULT_MAX_HOPS
        ).run
        real_replays[initiation.id] = replay
      end

      experiment_replays = archive.experiment_specs.map do |spec|
        ChainReplay.new(archive, spec, registry: registry).run
      end

      # Prove the one-capture-one-real-initiation rule is enforced by the ledger
      # itself: re-claiming CAP-ROOT-01 under a different real initiation must
      # be rejected.
      guard_reuse_error = registry.reject_second_real_claim(
        "CAP-ROOT-01", "REQ-ROOT-01", "REQ-COLD-01"
      )

      engine = AttributionEngine.new(archive, real_replays)
      verdicts = engine.attribute_all
      swap_analysis = engine.assignment_analysis(%w[RIBO-02 RIBO-03])

      Result.new(
        archive: archive,
        registry: registry,
        real_replays: real_replays,
        experiment_replays: experiment_replays,
        verdicts: verdicts,
        swap_analysis: swap_analysis,
        guard_reuse_error: guard_reuse_error,
        settings: {
          redirector_defaults: { strict: HTTP::Redirector.new.strict, max_hops: HTTP::Redirector.new.max_hops },
          reconstruction_initial_strict: DEFAULT_STRICT,
          reconstruction_initial_max_hops: DEFAULT_MAX_HOPS,
          experiment_a_strict: true,
          experiment_b_strict: false,
          redirect_codes: HTTP::Redirector::REDIRECT_CODES.to_a.sort,
          strict_sensitive_codes: HTTP::Redirector::STRICT_SENSITIVE_CODES.to_a.sort,
          unsafe_verbs: HTTP::Redirector::UNSAFE_VERBS.map(&:to_s)
        }
      )
    end
  end
end
