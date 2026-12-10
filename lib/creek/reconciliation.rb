# frozen_string_literal: true

require 'date'
require 'json'
require 'set'
require 'fileutils'

require 'creek'

require_relative 'reconciliation/cell_ref'
require_relative 'reconciliation/table'
require_relative 'reconciliation/dictionary'
require_relative 'reconciliation/cell_evidence'
require_relative 'reconciliation/style_catalog'
require_relative 'reconciliation/evidence_builder'
require_relative 'reconciliation/sheet_scanner'
require_relative 'reconciliation/records'
require_relative 'reconciliation/source_book'
require_relative 'reconciliation/finding'
require_relative 'reconciliation/volume'
require_relative 'reconciliation/job'
require_relative 'reconciliation/reconciler'
require_relative 'reconciliation/xlsx_writer'
require_relative 'reconciliation/volume_writer'
require_relative 'reconciliation/cli'

module Creek
  # Inventory reconciliation volumes: two date systems (1900/1904), permanent
  # worksheet identity, register/change-order/sign-off driven verification and
  # a Creek-reopenable XLSX volume with a JSON sidecar.
  module Reconciliation
    module_function

    def run_job(job_or_path)
      job = job_or_path.is_a?(Job) ? job_or_path : Job.load(job_or_path)
      job.validate!
      volume = Reconciler.new(job).run
      volume.write_json(job.json_path) if job.json_path
      volume.write_xlsx(job.out_path) if job.out_path
      volume
    end

    def run(attributes)
      job = attributes.is_a?(Job) ? attributes : Job.new(attributes)
      job.validate!
      volume = Reconciler.new(job).run
      volume.write_json(job.json_path) if job.json_path
      volume.write_xlsx(job.out_path) if job.out_path
      volume
    end

    def scope(job_or_path)
      job = job_or_path.is_a?(Job) ? job_or_path : Job.load(job_or_path)
      job.validate!
      reconciler = Reconciler.new(job)
      volume = reconciler.run
      volume.latest_round.scope
    ensure
      reconciler&.books&.each_value(&:close) if defined?(reconciler)
    end
  end
end
