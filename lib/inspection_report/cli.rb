# frozen_string_literal: true

require "optparse"
require "yaml"
require "json"
require "fileutils"

require_relative "../inspection_report"

module InspectionReport
  module CLI
    module_function

    def run(argv)
      command = argv.shift
      case command
      when "demo" then run_demo(argv)
      when "run" then run_batch(argv)
      when "build" then build_command(argv)
      when "show" then show_command(argv)
      when "diff" then diff_command(argv)
      when "list" then list_command(argv)
      when "-v", "--version"
        puts InspectionReport::VERSION
      when nil, "-h", "--help", "help"
        puts usage
      else
        warn "未知命令: #{command}\n\n#{usage}"
        exit 1
      end
    rescue KeyError => e
      warn "错误: #{e.message}"
      exit 1
    rescue ArgumentError => e
      warn "错误: #{e.message}"
      exit 1
    rescue SystemCallError => e
      warn "文件错误: #{e.message}"
      exit 1
    end

    def usage
      <<~USAGE
        厂房巡检通行稽核报表引擎 #{InspectionReport::VERSION}

        用法: inspection-report <命令> [选项]

        命令:
          demo                 生成题面 canonical 场景（含千工位），构建 v1/v2、落盘并输出报表与差异
          run --batch DIR      按 batch.yaml 顺序构建一个班的所有版次（数据包目录含 raw_points/signoffs/copies）
          build --packet PATH  构建单个数据包（目录或 YAML 文件）为一版班报
          show --store DIR --version ID   重开某版；可加 --segment/--station/--format text|yaml|json
          diff --store DIR --from ID --to ID   核对两版判定变化
          list --store DIR     列出已存档版次与计数

        通用选项: -h, --help  显示帮助；-v, --version 显示版本
      USAGE
    end

    def run_demo(argv)
      options = { out: "tmp/inspection-report-demo/out", store: "tmp/inspection-report-demo/store", print_report: false }
      parser = OptionParser.new do |opts|
        opts.banner = "用法: inspection-report demo [选项]"
        opts.on("--out DIR", "报表输出目录（默认 #{options[:out]}）") { |value| options[:out] = value }
        opts.on("--store DIR", "版次存储目录（默认 #{options[:store]}）") { |value| options[:store] = value }
        opts.on("--print-report", "在标准输出打印 v2 中文班报") { options[:print_report] = true }
        opts.on("-h", "--help") { puts opts; exit 0 }
      end
      parser.parse!(argv)

      v1, v2, diff, _builder = InspectionReport.run_demo
      store = VersionStore::FileStore.new(options[:store])
      store.save(v1)
      store.save(v2)
      write_version_outputs(options[:out], v1)
      write_version_outputs(options[:out], v2)
      write_diff_outputs(options[:out], diff)

      puts "demo 完成："
      puts "  版次存储: #{File.expand_path(options[:store])}"
      puts "  报表目录: #{File.expand_path(options[:out])}"
      print_counts("v1 初版", v1.counts)
      print_counts("v2 补签生效版", v2.counts)
      puts "  判定随补签改变的测段: #{diff.changed_segment_ids.join(", ")}"
      puts "  忽略抄件: #{v2.ignored_copies.size} 份（#{v2.ignored_copies.map { |notice| notice["copy_sheet_id"] }.uniq.join(", ")}）"
      if options[:print_report]
        puts
        print Render.text(v2)
      end
      0
    end

    def run_batch(argv)
      options = { store: "tmp/inspection-report/store", out: "tmp/inspection-report/out" }
      parser = OptionParser.new do |opts|
        opts.banner = "用法: inspection-report run --batch DIR [--store DIR] [--out DIR]"
        opts.on("--batch DIR", "批次目录（含 batch.yaml）") { |value| options[:batch] = value }
        opts.on("--store DIR", "版次存储目录") { |value| options[:store] = value }
        opts.on("--out DIR", "报表输出目录") { |value| options[:out] = value }
        opts.on("-h", "--help") { puts opts; exit 0 }
      end
      parser.parse!(argv)
      raise ArgumentError, "缺少 --batch DIR" unless options[:batch]

      batch_dir = File.expand_path(options[:batch])
      manifest_path = File.join(batch_dir, "batch.yaml")
      raise ArgumentError, "批次清单不存在: #{manifest_path}" unless File.file?(manifest_path)
      manifest = InspectionReport.yaml_load(File.read(manifest_path)) || {}
      versions = Array(manifest["versions"])
      raise ArgumentError, "batch.yaml 中没有 versions" if versions.empty?

      store = VersionStore::FileStore.new(options[:store])
      builder = Builder.new
      previous = nil
      diffs = []

      versions.each do |entry|
        entry = entry.to_h
        version_id = entry["id"].to_s
        packet_dir = File.join(batch_dir, entry["packet"].to_s)
        packet = Packet.load_dir(packet_dir)
        version = if previous.nil?
                    builder.build_initial(packet, id: version_id, title: entry["title"],
                                                  shift: entry["shift"] || manifest["shift"])
                  else
                    builder.apply_supplement(previous, packet, id: version_id, title: entry["title"])
                  end
        store.save(version)
        write_version_outputs(options[:out], version)
        if previous
          diff = VersionDiff.new(previous, version)
          write_diff_outputs(options[:out], diff)
          diffs << diff
        end
        print_counts("v#{version_id} #{version.title}".strip, version.counts)
        previous = version
      end

      if versions.size > 1
        first = store.open(versions.first["id"].to_s)
        last = store.open(versions.last["id"].to_s)
        overall = VersionDiff.new(first, last)
        write_diff_outputs(options[:out], overall, suffix: "first-last")
        puts "首末版差异测段: #{overall.changed_segment_ids.join(", ")}"
      end

      puts "已存档 #{versions.size} 版到 #{File.expand_path(options[:store])}，报表写入 #{File.expand_path(options[:out])}"
      0
    end

    def build_command(argv)
      options = { format: "text" }
      parser = OptionParser.new do |opts|
        opts.banner = "用法: inspection-report build --packet PATH --id ID [--store DIR] [--title T] [--format text|yaml|json]"
        opts.on("--packet PATH", "数据包目录或 YAML 文件") { |value| options[:packet] = value }
        opts.on("--id ID", "版次号") { |value| options[:id] = value.to_s }
        opts.on("--title T", "版次标题") { |value| options[:title] = value }
        opts.on("--shift SHIFT", "班次") { |value| options[:shift] = value }
        opts.on("--store DIR", "可选：存档目录") { |value| options[:store] = value }
        opts.on("--format FORMAT", "输出格式 text/yaml/json（默认 text）") { |value| options[:format] = value }
        opts.on("-h", "--help") { puts opts; exit 0 }
      end
      parser.parse!(argv)
      raise ArgumentError, "缺少 --packet PATH" unless options[:packet]
      raise ArgumentError, "缺少 --id ID" unless options[:id]

      packet = Packet.load_any(options[:packet])
      version = InspectionReport.build(packet, id: options[:id], title: options[:title], shift: options[:shift])
      VersionStore::FileStore.new(options[:store]).save(version) if options[:store]
      puts render_version(version, options[:format])
      0
    end

    def show_command(argv)
      options = { format: "text", verbose: false }
      parser = OptionParser.new do |opts|
        opts.banner = "用法: inspection-report show --store DIR --version ID [--segment SEG] [--station ST] [--format text|yaml|json] [--verbose]"
        opts.on("--store DIR") { |value| options[:store] = value }
        opts.on("--version ID") { |value| options[:version] = value.to_s }
        opts.on("--segment SEG") { |value| options[:segment] = value }
        opts.on("--station ST") { |value| options[:station] = value }
        opts.on("--format FORMAT") { |value| options[:format] = value }
        opts.on("--verbose") { options[:verbose] = true }
        opts.on("-h", "--help") { puts opts; exit 0 }
      end
      parser.parse!(argv)
      raise ArgumentError, "缺少 --store DIR" unless options[:store]
      raise ArgumentError, "缺少 --version ID" unless options[:version]

      version = VersionStore::FileStore.new(options[:store]).open(options[:version])

      if options[:segment]
        evaluation = version.segment_evaluation(options[:segment])
        raise KeyError, "版本 #{version.id} 中找不到测段 #{options[:segment]}" if evaluation.nil?
        puts options[:format] == "text" ? Render.segment_trace(evaluation) : encode(evaluation.to_h, options[:format])
      elsif options[:station]
        station = version.station_report(options[:station])
        raise KeyError, "版本 #{version.id} 中找不到工位 #{options[:station]}" if station.nil?
        if options[:format] == "text"
          puts station.evaluations.sort_by(&:segment).map { |evaluation| Render.segment_trace(evaluation) }.join
        else
          puts encode(station.to_h, options[:format])
        end
      else
        puts render_version(version, options[:format], verbose: options[:verbose])
      end
      0
    end

    def diff_command(argv)
      options = { format: "text" }
      parser = OptionParser.new do |opts|
        opts.banner = "用法: inspection-report diff --store DIR --from ID --to ID [--format text|yaml|json]"
        opts.on("--store DIR") { |value| options[:store] = value }
        opts.on("--from ID") { |value| options[:from] = value.to_s }
        opts.on("--to ID") { |value| options[:to] = value.to_s }
        opts.on("--format FORMAT") { |value| options[:format] = value }
        opts.on("-h", "--help") { puts opts; exit 0 }
      end
      parser.parse!(argv)
      raise ArgumentError, "缺少 --store DIR" unless options[:store]
      raise ArgumentError, "缺少 --from/--to" unless options[:from] && options[:to]

      store = VersionStore::FileStore.new(options[:store])
      diff = VersionDiff.new(store.open(options[:from]), store.open(options[:to]))
      puts options[:format] == "text" ? Render.diff_text(diff) : encode(diff.to_h, options[:format])
      0
    end

    def list_command(argv)
      options = {}
      parser = OptionParser.new do |opts|
        opts.banner = "用法: inspection-report list --store DIR"
        opts.on("--store DIR") { |value| options[:store] = value }
        opts.on("-h", "--help") { puts opts; exit 0 }
      end
      parser.parse!(argv)
      raise ArgumentError, "缺少 --store DIR" unless options[:store]

      store = VersionStore::FileStore.new(options[:store])
      store.index.each do |entry|
        counts = entry["counts"] || {}
        puts "v#{entry["id"]} #{entry["title"] || ""} #{entry["shift"] || ""} " \
             "工位=#{entry["station_count"]} 测段=#{entry["segment_count"]} " \
             "通过=#{counts["pass"]} 待核=#{counts["pending"]} 退回=#{counts["returned"]} " \
             "父版=#{entry["parent_id"] || "-"}"
      end
      0
    end

    def render_version(version, format, verbose: false)
      case format
      when "text" then Render.text(version, verbose: verbose)
      when "yaml" then InspectionReport.yaml_dump(version.to_h)
      when "json" then JSON.pretty_generate(version.to_h)
      else raise ArgumentError, "未知格式 #{format}（应为 text/yaml/json）"
      end
    end

    def encode(data, format)
      case format
      when "yaml" then InspectionReport.yaml_dump(data)
      when "json" then JSON.pretty_generate(data)
      else raise ArgumentError, "分段明细仅支持 yaml/json 格式（text 为默认）"
      end
    end

    def write_version_outputs(out_dir, version)
      FileUtils.mkdir_p(out_dir)
      base = File.join(out_dir, "version-#{version.id}")
      File.write("#{base}.txt", Render.text(version))
      File.write("#{base}.yaml", InspectionReport.yaml_dump(version.to_h))
      File.write("#{base}.json", JSON.pretty_generate(version.to_h))
    end

    def write_diff_outputs(out_dir, diff, suffix: nil)
      FileUtils.mkdir_p(out_dir)
      name = suffix ? "diff-#{diff.from_id}-#{diff.to_id}-#{suffix}" : "diff-#{diff.from_id}-#{diff.to_id}"
      base = File.join(out_dir, name)
      File.write("#{base}.txt", Render.diff_text(diff))
      File.write("#{base}.yaml", InspectionReport.yaml_dump(diff.to_h))
      File.write("#{base}.json", JSON.pretty_generate(diff.to_h))
    end

    def print_counts(label, counts)
      puts "  #{label}: 通过=#{counts["pass"]} 待核=#{counts["pending"]} " \
           "退回=#{counts["returned"]} 合计=#{counts["total"]}"
    end
  end
end
