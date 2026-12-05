require "kiba/managed/resource_ticket"
require "kiba/managed/ledger"
require "kiba/managed/receipt"
require "kiba/managed/run"
require "kiba/managed/runner"

module Kiba
  # Optional managed execution. The standard Kiba.run / StreamingRunner
  # behaviour is left untouched; this is a separate entry point for jobs that
  # acquire real resources during pre_process or component construction and
  # need dependency-safe rollback plus an auditable receipt.
  module Managed
    # Runs a job under management and always returns its Receipt. On failure
    # the dependency-aware cleanup has already run by the time this returns;
    # the original error is available through receipt.first_failure.
    def self.run(job = nil, &block)
      unless job.nil? ^ block.nil?
        fail ArgumentError.new("Kiba::Managed.run takes either one argument (the job) or a block (defining the job)")
      end

      job ||= Kiba.parse { instance_exec(&block) }
      managed = Run.new
      begin
        ManagedRunner.new(managed).run(job)
      rescue StandardError
        # The runner records the first failure and performs cleanup before
        # re-raising; here we surface the receipt instead of the exception.
      end
      managed.receipt
    end

    # Continues cleanup of a failed run. Only the still-held tickets recorded
    # on the receipt are eligible: sources are not read again and tail rows
    # are not re-sent. Accepts a Receipt (preferred) or the Run handle.
    # Returns the updated receipt.
    def self.resume(token)
      case token
      when Receipt
        token.resume
      when Run
        token.resume_cleanup!
        token.receipt
      else
        fail ArgumentError, "Kiba::Managed.resume expects a Receipt or Run"
      end
    end

    # Component-facing registration. Only valid while a managed run is active
    # (i.e. from a pre_process block or a component constructor).
    def self.register(key, revoker = nil, depends_on: nil)
      current = Run.current
      fail "Kiba::Managed.register can only be used during a managed run" unless current
      current.register(key, revoker, depends_on: depends_on)
    end
  end
end
