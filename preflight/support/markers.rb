# frozen_string_literal: true

# Distinct, fixed byte markers for the three-stage release preflight.
#
# Every pipeline port (stdout/stderr of every stage) carries its own unique
# byte string so that a real Open3 run can prove where bytes actually went.
# The same constants are used by the controllable stage subcommand
# (preflight/support/port_stage.rb) and by the scenario oracle, so the
# expected product and diagnostic bytes cannot drift from what the commands
# emit.
module Open3
  module Preflight
    module PortMarkers
      ROLES = %w[fetch align pack].freeze

      STAGES = {
        "fetch" => {
          out: "PF1-OUT-7Q2K",
          err: "PF1-ERR-3T8W",
          material: "MATERIAL-FETCH-RAW-0123456789"
        },
        "align" => {
          out: "PA2-OUT-9M4X",
          err: "PA2-ERR-6R1N"
        },
        "pack" => {
          out: "PP3-OUT-5B7D",
          err: "PP3-ERR-2H9F"
        }
      }.freeze

      DIAG_PREFIX = "DIAG-"
      PORT_PREFIX = "PORT-"
      END_PREFIX = "END-"

      def self.diagnostic_bytes(role)
        "#{DIAG_PREFIX}#{STAGES.fetch(role)[:err]}\n".b
      end

      def self.stdout_port_line(role)
        "#{PORT_PREFIX}#{STAGES.fetch(role)[:out]}\n".b
      end

      def self.stdout_end_line(role)
        "#{END_PREFIX}#{STAGES.fetch(role)[:out]}\n".b
      end

      def self.diagnostic_markers
        STAGES.keys.to_h { |role| [role, "#{DIAG_PREFIX}#{STAGES[role][:err]}".b] }
      end

      # The exact bytes the third stage's stdout must hold when every stage
      # keeps its diagnostics on its own receiver and the pipeline body is
      # passed through unchanged.
      def self.clean_product
        fetch_out = +"#{stdout_port_line("fetch")}#{STAGES["fetch"][:material]}\n#{stdout_end_line("fetch")}"
        align_out = +"#{stdout_port_line("align")}#{fetch_out}#{stdout_end_line("align")}"
        "#{stdout_port_line("pack")}#{align_out}#{stdout_end_line("pack")}".b
      end
    end
  end
end
