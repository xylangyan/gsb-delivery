# frozen_string_literal: true

module ShiftCheck
	# Command line entry point for the reproducible reconciliation check.
	#
	#   bin/shift-check run [--case DIR] [--out DIR] [--layer original|revision:ID]
	#                        [--no-cache] [--strict]
	#   bin/shift-check verify-batch --batch ID [--case DIR] [--out DIR]
	#   bin/shift-check batches [--case DIR] [--out DIR]
	#   bin/shift-check runs [--out DIR]
	#   bin/shift-check show [--layer LAYER] [--format md|json|rows] [--out DIR]
	#   bin/shift-check diff [--from original] [--to revision:CORR-1] [--out DIR]
	#   bin/shift-check version
	#   bin/shift-check help
	class CLI
		DEFAULT_CASE = File.expand_path("../../examples/handover-case", __dir__)
		DEFAULT_OUT = File.expand_path("../../out", __dir__)

		class Options
			attr_accessor :case_dir, :out_dir, :layer, :batch, :format,
				:from_layer, :to_layer, :no_cache, :strict

			def initialize
				@case_dir = DEFAULT_CASE
				@out_dir = DEFAULT_OUT
				@layer = "original"
				@batch = nil
				@format = "md"
				@from_layer = "original"
				@to_layer = "revision:CORR-1"
				@no_cache = false
				@strict = false
			end
		end

		class << self
			def start(argv)
				args = argv.dup
				command = args.shift || "run"
				options = Options.new
				parse_options!(args, options)

				case command
				when "run"
					cmd_run(options)
				when "verify-batch"
					cmd_verify_batch(options)
				when "batches"
					cmd_batches(options)
				when "runs"
					cmd_runs(options)
				when "show"
					cmd_show(options)
				when "diff"
					cmd_diff(options)
				when "version", "-v", "--version"
					puts "shift-check #{ShiftCheck::VERSION} (Ruby #{RUBY_VERSION})"
					0
				when "help", "-h", "--help"
					puts usage
					0
				else
					warn "未知命令：#{command}"
					warn usage
					2
				end
			rescue ShiftCheck::CaseError, ShiftCheck::ReplayError, ArgumentError => error
				warn "核对失败：#{error.message}"
				2
			end

			private

			def parse_options!(args, options)
				boolean_flags = %w[--no-cache --strict]
				value_flags = %w[--case --out --layer --batch --format --from --to]
				i = 0
				while i < args.size
					token = args[i]
					key, inline_value = token.split("=", 2)
					if boolean_flags.include?(key)
						set_boolean(options, key, true)
					elsif value_flags.include?(key)
						value = inline_value
						if value.nil?
							i += 1
							value = args[i]
						end
						raise ArgumentError, "选项 #{key} 缺少值" if value.nil?

						set_value(options, key, value)
					else
						raise ArgumentError, "未知选项：#{token}"
					end
					i += 1
				end
			end

			def set_boolean(options, key, value)
				case key
				when "--no-cache" then options.no_cache = value
				when "--strict" then options.strict = value
				end
			end

			def set_value(options, key, value)
				case key
				when "--case" then options.case_dir = File.expand_path(value)
				when "--out" then options.out_dir = File.expand_path(value)
				when "--layer" then options.layer = value
				when "--batch" then options.batch = value
				when "--format" then options.format = value
				when "--from" then options.from_layer = value
				when "--to" then options.to_layer = value
				end
			end

			def load_case(options)
				raise CaseError, "案卷目录不存在：#{options.case_dir}" unless File.directory?(options.case_dir)

				Case.load(options.case_dir)
			end

			def cmd_run(options)
				case_bundle = load_case(options)
				runner = Runner.new(
					case_bundle,
					layer: options.layer,
					out_dir: options.out_dir,
					use_cache: !options.no_cache
				)
				report = runner.run
				print_run_summary(report, options)
				if options.strict && report["summary"]["conflict_receipts"].any?
					warn "strict 模式：存在抵触回执 #{report["summary"]["conflict_receipts"].join(", ")}"
					return 3
				end
				0
			end

			def cmd_verify_batch(options)
				raise CaseError, "verify-batch 需要 --batch ID" if options.batch.nil?

				case_bundle = load_case(options)
				runner = Runner.new(
					case_bundle,
					layer: options.layer,
					out_dir: options.out_dir,
					use_cache: false
				)
				report = runner.verify_batch(options.batch)
				puts "批次 #{options.batch} 独立核验完成：run #{report["run_id"]}"
				batch = report["batch_results"].first
				puts "  重放轮次 #{batch["rounds_total"]}（通过 #{batch["rounds_verified"]}），动作 #{batch["stats_totals"]["actions_executed"]} 个，纤程 #{batch["stats_totals"]["fibers_created"]} 个"
				puts "  正式凭据 #{batch["credential_decisions"].size}，见证 #{batch["witnesses"].size}，抵触 #{batch["conflicts"].size}"
				if batch["conflicts"].empty?
					puts "  证据已写入缓存：#{File.join(options.out_dir, "cache", "proofs", "#{options.batch}-#{batch["fingerprint"]}.json")}"
				else
					puts "  存在抵触，未写入已证缓存；详见 #{File.join(options.out_dir, "runs", "#{report["run_id"]}.json")}"
				end
				0
			end

			def cmd_batches(options)
				case_bundle = load_case(options)
				store = Store.new(options.out_dir)
				index = store.cache_index
				events = store.list_events

				live_rounds = Hash.new(0)
				events.each do |event|
					next unless event["event"] == "live"

					live_rounds[event["batch_id"]] += event["rounds"].to_i
				end

				puts "案卷：#{case_bundle.id}（#{options.case_dir}）"
				puts format("%-12s %-34s %-6s %-14s %-10s %-10s", "批次", "标题", "槽位", "缓存指纹", "累计live轮", "缓存证据")
				case_bundle.batches.each do |batch|
					batch_id = batch["id"]
					slots = case_bundle.gaps_for_batch(batch_id).size
					proofs = (index["proofs"] || []).select { |item| item["batch_id"] == batch_id }
					fingerprints = proofs.map { |item| item["fingerprint"] }.uniq.join(",") || "-"
					latest = proofs.max_by { |item| item["saved_at"] || "" }
					status = latest ? "已独立证好" : "未缓存"
					puts format(
						"%-12s %-34s %-6d %-14s %-10d %-10s",
						batch_id, truncate(batch["title"].to_s, 34), slots,
						fingerprints, live_rounds[batch_id], status
					)
				end
				puts
				puts "重放事件流：#{File.join(options.out_dir, "cache", "events.jsonl")}（共 #{events.size} 条）"
				0
			end

			def cmd_runs(options)
				store = Store.new(options.out_dir)
				index_path = File.join(options.out_dir, "index.json")
				index = JsonIO.read_json(index_path)
				if index.nil? || (index["runs"] || []).empty?
					puts "尚无运行记录：先执行 `bin/shift-check run`。"
					return 0
				end

				puts format("%-26s %-12s %-16s %-8s %-8s %-8s %-6s %-6s %-6s",
					"run_id", "kind", "layer", "live轮", "动作", "纤程", "正式行", "见证", "抵触")
				index["runs"].each do |run|
					puts format(
						"%-26s %-12s %-16s %-8s %-8s %-8s %-6s %-6s %-6s",
						run["run_id"], run["kind"], run["layer_key"],
						run["live_replay_rounds"].to_i, run["actions_executed"].to_i,
						run["fibers_created"].to_i, run["formal_rows"].to_i,
						run["witnesses"].to_i, (run["conflict_receipts"] || []).size
					)
				end
				0
			end

			def cmd_show(options)
				layer_key = options.layer == "original" ? "original" : options.layer.sub("revision:", "revision-")
				store = Store.new(options.out_dir)
				dir = store.layer_dir(layer_key)

				case options.format
				when "md"
					path = File.join(dir, "summary.md")
					unless File.file?(path)
						warn "层 #{options.layer} 尚无报告（#{path} 不存在），请先运行 `bin/shift-check run --layer #{options.layer}`。"
						return 2
					end
					puts File.read(path)
				when "json"
					report = store.load_layer_report(layer_key)
					unless report
						warn "层 #{options.layer} 尚无 report.json，请先运行 run。"
						return 2
					end
					puts JSON.pretty_generate(report)
				when "rows"
					path = File.join(dir, "formal_rows.jsonl")
					unless File.file?(path)
						warn "正式行文件不存在：#{path}"
						return 2
					end
					File.readlines(path).each { |line| puts line }
				else
					raise ArgumentError, "未知 format #{options.format.inspect}（支持 md|json|rows）"
				end
				0
			end

			def cmd_diff(options)
				store = Store.new(options.out_dir)
				from_key = options.from_layer == "original" ? "original" : options.from_layer.sub("revision:", "revision-")
				to_key = options.to_layer == "original" ? "original" : options.to_layer.sub("revision:", "revision-")
				diff_path = File.join(store.layer_dir(to_key), "diff_vs_original.json")
				if File.file?(diff_path)
					puts File.read(diff_path)
					return 0
				end

				from_report = store.load_layer_report(from_key)
				to_report = store.load_layer_report(to_key)
				unless from_report && to_report
					warn "缺少对比层报告：需要先分别运行 `run --layer #{options.from_layer}` 与 `run --layer #{options.to_layer}`。"
					return 2
				end
				case_bundle = Case.load(options.case_dir)
				diff = LayerDiff.compute(case_bundle, from_report, to_report)
				puts JSON.pretty_generate(diff)
				0
			end

			def print_run_summary(report, options)
				summary = report["summary"]
				puts "核对完成：case #{report["case_id"]} / 层 #{report["layer"]} / run #{report["run_id"]}"
				puts "  真实重放 #{summary["live_replay_rounds"]} 轮，执行动作 #{summary["actions_executed"]} 个，创建纤程 #{summary["fibers_created"]} 个"
				puts "  缓存命中批次：#{summary["cache_hits"].empty? ? "无" : summary["cache_hits"].join(", ")}；本运行 live 批次：#{summary["cache_misses"].join(", ")}"
				conflict_receipts = summary["conflict_receipts"]
				puts "  正式回单行 #{summary["formal_rows"]}，已确认凭据 #{summary["credential_decisions"]}，见证 #{summary["witnesses"]}，抵触回执 #{conflict_receipts.empty? ? "无" : conflict_receipts.join(", ")}"
				report["formal_rows"].each do |row|
					puts "  [正式] #{row["receipt"]}: #{Canonical.dump(row["completed_values"])}"
				end
				report["witnesses"].each do |witness|
					puts "  [见证] #{witness["witness_id"]} 解释 #{Canonical.dump(witness["complete_assignment"])}"
				end
				report["conflicts"].each do |conflict|
					dead_end = conflict["dead_end"]
					puts "  [抵触] #{conflict["receipt"]}：#{conflict["conflict_id"]}；死端点 seq=#{dead_end["seq"]} #{dead_end["action_id"]}（#{dead_end["reason"]}）"
				end
				puts "  报告目录：#{File.join(options.out_dir, "layers", report["layer_key"])}"
				puts "  运行清单：#{File.join(options.out_dir, "runs", "#{report["run_id"]}.json")}"
			end

			def truncate(text, length)
				text.length <= length ? text : "#{text[0, length - 1]}…"
			end

			def usage
				<<~USAGE
					shift-check #{ShiftCheck::VERSION} — 纤程当班记录换班补证的可复跑核对入口

					用法：
					  bin/shift-check run [--case DIR] [--out DIR] [--layer original|revision:ID]
					                      [--no-cache] [--strict]
					  bin/shift-check verify-batch --batch ID [--case DIR] [--out DIR] [--layer L]
					  bin/shift-check batches [--case DIR] [--out DIR]
					  bin/shift-check runs [--out DIR]
					  bin/shift-check show [--layer original|revision:ID] [--format md|json|rows] [--out DIR]
					  bin/shift-check diff [--from original] [--to revision:CORR-1] [--out DIR]
					  bin/shift-check version
					  bin/shift-check help

					默认案卷：#{DEFAULT_CASE}
					默认输出：#{DEFAULT_OUT}
				USAGE
			end
		end
	end
end
