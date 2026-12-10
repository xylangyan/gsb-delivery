# frozen_string_literal: true

module Ridgepole
  module Handover
    module DefaultPaths
      module_function

      def ledger_dir(manifest)
        explicit = manifest.data['ledger_dir']
        return File.expand_path(explicit) if explicit

        File.join(Dir.pwd, 'handover-ledger')
      end

      def ledger_path(manifest)
        File.join(ledger_dir(manifest), 'ledger.jsonl')
      end

      def state_dir(manifest)
        File.join(ledger_dir(manifest), 'state')
      end

      def evidence_dir(manifest)
        File.join(ledger_dir(manifest), 'evidence')
      end
    end
  end
end
