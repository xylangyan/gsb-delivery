# frozen_string_literal: true

require "minitest/autorun"
require "tmpdir"
require "fileutils"

REPO_ROOT = File.expand_path("../..", __dir__)
$LOAD_PATH.unshift(File.join(REPO_ROOT, "lib"))

require "inspection_report"

module InspectionReportTestSupport
  EXAMPLE_BATCH = File.join(REPO_ROOT, "examples", "inspection_report", "shift-20261211")

  def example_packet(version)
    InspectionReport::Packet.load_dir(File.join(EXAMPLE_BATCH, version))
  end

  def build_example_versions
    builder = InspectionReport::Builder.new
    v1 = builder.build_initial(example_packet("intake-v1"), id: "1", title: "初版")
    v2 = builder.apply_supplement(v1, example_packet("supplement-v2"), id: "2", title: "补签版")
    [v1, v2, InspectionReport::VersionDiff.new(v1, v2)]
  end

  def write_temp_store
    dir = Dir.mktmpdir("gsb-inspection-")
    store = InspectionReport::VersionStore::FileStore.new(File.join(dir, "store"))
    [dir, store]
  end
end
