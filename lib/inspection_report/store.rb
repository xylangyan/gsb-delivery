# frozen_string_literal: true

require "yaml"
require "fileutils"
require_relative "serialization"
require_relative "report"

module InspectionReport
  # 版次存储：内存实现用于测试，文件实现把每版完整明细落盘，新旧两版均可重开。
  module VersionStore
    class Memory
      def initialize
        @versions = {}
        @order = []
      end

      def save(version)
        @versions[version.id.to_s] = version
        @order << version.id.to_s unless @order.include?(version.id.to_s)
        version
      end

      def open(id)
        @versions[id.to_s] || raise(KeyError, "找不到班报版本: #{id}")
      end
      alias get open
      alias find open

      def ids
        @order.dup
      end

      def each
        return enum_for(:each) unless block_given?
        @order.each { |id| yield @versions[id] }
      end

      def latest
        open(@order.last) if @order.any?
      end

      def size
        @order.size
      end
    end

    class FileStore
      VERSIONS_DIR = "versions"
      INDEX_FILE = "index.yaml"

      attr_reader :root

      def initialize(root)
        @root = ::File.expand_path(root)
        @versions_dir = ::File.join(@root, VERSIONS_DIR)
        FileUtils.mkdir_p(@versions_dir)
      end

      def save(version)
        version_id = version.id.to_s
        path = version_path(version_id)
        FileUtils.mkdir_p(::File.dirname(path))
        tmp_path = "#{path}.tmp-#{Process.pid}-#{object_id}"
        ::File.write(tmp_path, InspectionReport.yaml_dump(version.to_h))
        ::File.rename(tmp_path, path)
        update_index(version)
        version
      end

      def open(id)
        path = version_path(id)
        raise KeyError, "找不到班报版本文件: #{path}" unless ::File.file?(path)
        data = InspectionReport.yaml_load(::File.read(path))
        ReportVersion.from_h(data)
      rescue Psych::SyntaxError => e
        raise ArgumentError, "班报版本 YAML 损坏 #{path}: #{e.message}"
      end

      def ids
        return [] unless ::Dir.exist?(@versions_dir)
        ::Dir.children(@versions_dir)
             .select { |name| name.end_with?(".yaml") }
             .map { |name| name.delete_suffix(".yaml") }
             .sort_by { |id| [id.to_i, id] }
      end

      def each
        return enum_for(:each) unless block_given?
        ids.each { |id| yield open(id) }
      end

      def latest
        opened = ids.map { |id| open(id) }
        opened.max_by { |version| [version.created_at.to_s, version.id.to_i] }
      end

      def index
        path = ::File.join(@root, INDEX_FILE)
        return [] unless ::File.file?(path)
        data = InspectionReport.yaml_load(::File.read(path)) || []
        Array(data)
      end

      private

      def version_path(id)
        ::File.join(@versions_dir, "#{id}.yaml")
      end

      def update_index(version)
        entries = index.reject { |entry| entry["id"].to_s == version.id.to_s }
        counts = version.counts
        entries << {
          "id" => version.id.to_s,
          "title" => version.title,
          "shift" => version.shift,
          "created_at" => version.created_at,
          "parent_id" => version.parent_id,
          "path" => ::File.join(VERSIONS_DIR, "#{version.id}.yaml"),
          "station_count" => version.station_count,
          "segment_count" => version.segment_count,
          "counts" => counts
        }
        entries.sort_by! { |entry| [entry["id"].to_i, entry["id"].to_s] }
        ::File.write(::File.join(@root, INDEX_FILE), InspectionReport.yaml_dump(entries))
      end
    end
  end
end
