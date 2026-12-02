#!/usr/bin/env ruby
# frozen_string_literal: true

# 三件合作方原件 -> 一个可下载 ZIP 的可续传封包样例。
#
# 运行方式（任务自带 bundle，内含 minitest 与 rubyzip）：
#
#   BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby examples/resumable_zip_export/run_sample.rb
#
# 脚本会依次演示：
#   1. 来源单（对象版本 + 整件 SHA-256 摘要）落盘；
#   2. 旧作业：第一件完整；第二件只写下本地头和一截载荷后来源中断；
#      第三件正文与数据描述符全部落地，但成功回执在记账前丢失；
#   3. 新作业重开：凭所持追加请求 + 读回范围核对证据，沿用第三件字节不双写；
#      第二件用原归档路径重取并重写，中央目录只收重取成功的那份；
#      写目录的最后一次追加回执也丢失时，重开后归档大小与目录完全一致；
#   4. 旧作业迟到的同路径失败回调被 run 纪元栅栏忽略；
#   5. 收件人在封包完成前只看到 preparing；
#   6. “长度恰好符合”的伪候选被证据门槛拒绝，并列出所缺证据；
#   7. 用能模拟真实偏移的稀疏存储替身再跑一遍，把第三件本地头推到
#      32 位偏移之外（ZIP64），rubyzip 仍可按中央目录读出全部三件；
#   8. 原有的 ZipKit::Streamer 直接写完关闭调用照常可用。

$LOAD_PATH.unshift(File.expand_path("../../lib", __dir__))

require_relative "../../test/support/resumable_acceptance_harness"
require "digest"
require "fileutils"
require "stringio"
require "zip"

A = ZipKit::Resumable::Acceptance
WORK = File.expand_path("../../tmp/resumable_sample", __dir__)

def heading(title)
  puts "\n======================================================================"
  puts "  #{title}"
  puts "======================================================================"
end

def step(title)
  puts "\n-- #{title} --"
end

def pass(message)
  puts "  [PASS] #{message}"
end

def detail(message)
  puts "         #{message}"
end

def check(condition, message)
  raise "验收失败: #{message}" unless condition
  pass(message)
end

def hex_offset(value)
  format("0x%016x", value)
end

FileUtils.rm_rf(WORK)
FileUtils.mkdir_p(WORK)

# ---------------------------------------------------------------------------
heading("0. 来源单：合作方原件的对象版本与整件摘要")
# ---------------------------------------------------------------------------
items = A.sample_items
manifest = ZipKit::Resumable::SourceManifest.new(
  items,
  manifest_id: "#{A::JOB_ID}/source-manifest",
  issued_at: "2026-12-03T00:00:00Z"
)
manifest_path = File.join(WORK, "source_manifest.json")
manifest.write_json(manifest_path)
pass("来源单已写出: #{manifest_path}")
items.each do |item|
  detail("#{item.key.ljust(5)} #{item.archive_name}")
  detail("        version=#{item.version} size=#{item.size} sha256=#{item.digest[0, 32]}...")
end

# ---------------------------------------------------------------------------
heading("1. 第一次运行（旧作业 #{A::OLD_RUN}）：三件的三种命运")
# ---------------------------------------------------------------------------
memory_storage = A.memory_storage
scenario = A::Scenario.new(workdir: File.join(WORK, "memory"), storage: memory_storage)

step("旧作业执行（第二件来源中断、第三件回执丢失均按脚本注入）")
scenario.run_old_job!
check(scenario.phase1_stop.is_a?(ZipKit::Resumable::ReceiptLost),
      "第三件数据描述符追加已落地，但成功回执丢失: #{scenario.phase1_stop.request_id[-60..]}")

old_ledger = scenario.phase1_ledger
check(old_ledger.committed?("alpha"), "第一件 alpha 完整并已记账")
check(!old_ledger.committed?("beta"), "第二件 beta 只有半写，未进入有效条目")
check(!old_ledger.committed?("gamma"), "第三件 gamma 字节已传完，但尚未记入作业账")

beta_attempt = old_ledger.item_state("beta")["attempts"].last
check(beta_attempt["status"] == "aborted_halfwrite" && beta_attempt["requests"].size == 2,
      "beta 第一次尝试只保留 本地头 + 1 个载荷块（实际不足一件）")
beta_orphan = old_ledger.item_state("beta")["orphan_ranges"].last
detail("beta 半写残留区间: #{hex_offset(beta_orphan["start"])} .. #{hex_offset(beta_orphan["end"])}")

gamma_attempt = old_ledger.item_state("gamma")["attempts"].last
gamma_attempt["requests"].each do |request|
  record = memory_storage.query_request(request["request_id"])
  check(record&.landed?, "所持追加请求可查询且已落地: #{request["purpose"]}@#{hex_offset(record.offset)}")
end
detail("旧作业退出时对象大小: #{memory_storage.size} 字节（前缀字节全部保留，未重写/截断）")

gate_before = ZipKit::Resumable::DeliveryGate.new(old_ledger)
snapshot = gate_before.snapshot
check(snapshot[:state] == "preparing" && snapshot[:committed_entries] == 1,
      "封包完成前收件人只看到 preparing（已记账 #{snapshot[:committed_entries]}/#{snapshot[:total_entries]}）")
begin
  gate_before.fetch_zip!(memory_storage)
  raise "应当拒绝下载"
rescue ZipKit::Resumable::NotReady
  pass("收件人此时下载被拒绝: NotReady（归档仍在准备中）")
end

# ---------------------------------------------------------------------------
heading("2. 换作业（#{A::NEW_RUN_2}）：核对证据、沿用第三件、重写第二件")
# ---------------------------------------------------------------------------
step("新作业重开账本并恢复")
scenario.run_new_job_until_directory_loss!
new_ledger = scenario.phase2_ledger

gamma_entry = new_ledger.committed_entry("gamma")
gamma_recovery = new_ledger.item_state("gamma")["recovery"]
check(gamma_recovery["recovered_from_existing_bytes"] == true,
      "第三件凭完整凭据（请求落地回执 + 链连续性 + CRC32 + 整件 SHA-256）被采纳")
check(scenario.phase2_source.fetch_attempts("gamma") == 0,
      "第三件没有重新向来源下载：恢复只读取对象中需要补证的范围")
detail("gamma 沿用字节的实际本地头位置: #{hex_offset(gamma_entry["local_header_offset"])}")
detail("gamma 证据链: #{gamma_recovery["evidence"].grep(/sha256|crc32|version/).join(" | ")}")

beta_entry = new_ledger.committed_entry("beta")
beta_recovery = new_ledger.item_state("beta")["recovery"]
check(beta_recovery["recovered_from_existing_bytes"] == false,
      "第二件半写无法证明完整，登记为孤儿区间后从来源重新抓取")
check(scenario.phase2_source.fetch_attempts("beta") == 1,
      "第二件在新作业中恰好重取一次并成功写入原归档对象")
check(beta_entry["local_header_offset"] > beta_orphan["end"],
      "重取成功的 beta 写在半写残留之后: #{hex_offset(beta_entry["local_header_offset"])}")
check(new_ledger.item_state("beta")["committed_entry"] == beta_entry,
      "目录将来只引用重取成功的那一份 beta（半写原始字节不进中央目录）")

check(scenario.cd_stop.is_a?(ZipKit::Resumable::ReceiptLost),
      "中央目录最后一次追加的成功回执也丢失（字节已落地）")
check(scenario.cd_landed_request&.landed?,
      "重开前即可查询到目录追加实际落地于 #{hex_offset(scenario.cd_landed_request.offset)}，#{scenario.cd_landed_request.bytesize} 字节")
size_after_cd = scenario.size_after_cd_landed
request_count_after_cd = memory_storage.requests.size

gate_during = ZipKit::Resumable::DeliveryGate.new(new_ledger)
check(gate_during.state == "preparing", "目录回执未确认前，收件人视角仍是 preparing")

# ---------------------------------------------------------------------------
heading("3. 再次重开（#{A::NEW_RUN_3}）：调和丢失的目录回执，幂等收尾")
# ---------------------------------------------------------------------------
scenario.reopen_and_finalize!
final_ledger = scenario.final_ledger
check(final_ledger.completed?, "第三次重开后作业状态 completed")
check(scenario.size_after_phase3 == size_after_cd,
      "重开后归档大小不变: #{scenario.size_after_phase3} 字节（没有重复追加目录）")
check(scenario.request_count_after_phase3 == request_count_after_cd,
      "存储中的追加请求数不变: #{request_count_after_cd}（目录按原请求调和，不双写）")

cd_offset = scenario.cd_landed_request.offset
cd_bytes = scenario.cd_bytes_after_loss
cd_after_reopen = memory_storage.read_at(cd_offset, cd_bytes.bytesize)
check(Digest::SHA256.hexdigest(cd_after_reopen) == Digest::SHA256.hexdigest(cd_bytes),
      "同一份中央目录字节（SHA-256 一致）")

ready_gate = ZipKit::Resumable::DeliveryGate.new(final_ledger)
check(ready_gate.state == "ready", "封包完成，收件人视角变为 ready")

step("旧作业迟到的同路径失败回调")
scenario.deliver_old_job_failure!
check(scenario.callback_result == :ignored_stale_run,
      "旧 run #{A::OLD_RUN} 对同一归档路径的失败回调被纪元栅栏忽略")
check(final_ledger.stale_callbacks.size == 1, "迟到回调已记入 stale_callbacks 备查，未改动任何已完成条目")
check(memory_storage.size == size_after_cd, "新作业已完成的条目与归档大小不受旧回调影响")

# ---------------------------------------------------------------------------
heading("4. 按中央目录验收常规归档（rubyzip + 内置目录检查器）")
# ---------------------------------------------------------------------------
scenario.verify_with_rubyzip!("partner-bundle.zip")
check(scenario.zip_names == items.map(&:archive_name),
      "中央目录条目顺序与名称正确: #{scenario.zip_names.map { |n| File.basename(n) }.join(", ")}")
items.each do |item|
  check(scenario.zip_contents[item.archive_name] == item.content,
        "rubyzip 按中央目录读出 #{item.key} 内容与来源原件逐字节一致")
  committed = final_ledger.committed_entry(item.key)
  check(scenario.zip_offsets[item.archive_name] == committed["local_header_offset"],
        "#{item.key} 的 CD 偏移 #{hex_offset(committed["local_header_offset"])} 与账本实际位置一致")
end

puts "\n  中央目录实际指向："
scenario.inspection[:entries].each do |entry|
  puts "    - #{entry.name.ljust(38)} offset=#{hex_offset(entry.local_header_offset)} " \
       "crc32=#{format("0x%08x", entry.crc32)} zip64=#{entry.zip64}"
end
orphan_range = beta_orphan
scenario.inspection[:entries].each do |entry|
  in_orphan = entry.local_header_offset >= orphan_range["start"] && entry.local_header_offset < orphan_range["end"]
  check(!in_orphan, "目录条目 #{File.basename(entry.name)} 未指向 beta 半写残留区间")
end
scenario.assert_prefixes_unchanged!
pass("所有已保存追加范围重算 SHA-256 不变：确认前缀从未被重写")

zip_artifact = File.join(WORK, "GSB1109-PERSONAL-43925-partners.zip")
FileUtils.cp(scenario.zip_path, zip_artifact)
pass("可下载 ZIP 样例已复制到: #{zip_artifact}")

# ---------------------------------------------------------------------------
heading("5. 证据门槛：只凭“长度恰好符合”不能收件")
# ---------------------------------------------------------------------------
decoy_item = items.find { |item| item.key == "gamma" }
decoy_storage = A.memory_storage
decoy_ledger = ZipKit::Resumable::JobLedger.new(
  path: nil, job_id: A::JOB_ID, archive_path: A::ARCHIVE_PATH, run_id: A::OLD_RUN
)
decoy_attempt = "#{A::JOB_ID}:#{A::OLD_RUN}:gamma:attempt-1"
decoy_ledger.create_attempt!("gamma", decoy_attempt)

decoy_payload = ("z" * decoy_item.size).b
decoy_header = "".b
ZipKit::ZipWriter.new.write_local_file_header(
  io: decoy_header, filename: decoy_item.archive_name,
  compressed_size: 0, uncompressed_size: 0, crc32: 0,
  gp_flags: 0x0008, mtime: decoy_item.mtime, storage_mode: 0
)
decoy_header_request = "#{decoy_attempt}:local_header:0"
decoy_ledger.record_append_intent!("gamma", decoy_attempt, {
  "request_id" => decoy_header_request, "purpose" => "local_header", "seq" => 0,
  "expected_end" => 0, "bytesize" => decoy_header.bytesize,
  "sha256" => Digest::SHA256.hexdigest(decoy_header), "ledger_status" => "held"
})
decoy_header_receipt = decoy_storage.append(
  request_id: decoy_header_request, expected_end: 0, bytes: decoy_header,
  purpose: "local_header", item_key: "gamma"
)
decoy_payload_request = "#{decoy_attempt}:payload:1"
decoy_ledger.record_append_intent!("gamma", decoy_attempt, {
  "request_id" => decoy_payload_request, "purpose" => "payload", "seq" => 1,
  "expected_end" => decoy_header_receipt.end_offset,
  "bytesize" => decoy_payload.bytesize,
  "sha256" => Digest::SHA256.hexdigest(decoy_payload), "ledger_status" => "held"
})
decoy_storage.append(
  request_id: decoy_payload_request, expected_end: decoy_header_receipt.end_offset,
  bytes: decoy_payload, purpose: "payload", item_key: "gamma"
)
detail("伪候选正文长度 = #{decoy_payload.bytesize}，与来源单大小 #{decoy_item.size} 恰好相等，但内容全是 'z'")

assessment = ZipKit::Resumable::EvidenceGate.new.assess(
  storage: decoy_storage, item: decoy_item, attempt: decoy_ledger.latest_attempt("gamma")
)
check(!assessment.complete?, "证据门槛拒绝该长度巧合候选（complete=false）")
puts "\n  所缺/不符的证据清单："
assessment.missing_evidence.each { |missing| puts "    * #{missing}" }
check(assessment.missing_evidence.any? { |line| line.include?("data_descriptor_request") },
      "明确列出缺少数据描述符凭据")
check(assessment.missing_evidence.any? { |line| line.include?("whole_item_digest_mismatch") },
      "明确列出生成整件摘要不符（长度相同也不收件）")

# ---------------------------------------------------------------------------
heading("6. 验收复跑：能模拟实际偏移的存储替身 + 第三件越过 32 位边界")
# ---------------------------------------------------------------------------
offset_storage = A.offset_storage
offset_scenario = A::Scenario.new(workdir: File.join(WORK, "offset"), storage: offset_storage)
offset_scenario.run_all!(zip_file_name: "offset-partner-bundle.zip")

offset_gamma = offset_scenario.final_ledger.committed_entry("gamma")
check(offset_gamma["local_header_offset"] > ZipKit::Resumable::EntryProbe::FOUR_BYTE_MAX_UINT,
      "第三件 gamma 自身仅 #{offset_gamma["payload_size"]} 字节，本地头却位于 #{hex_offset(offset_gamma["local_header_offset"])}（> 0xFFFFFFFF）")
check(offset_scenario.inspection[:zip64] &&
      offset_scenario.inspection[:entries].find { |e| e.name.include?("gamma") }.zip64,
      "中央目录与 EOCD 自动使用 ZIP64 记录/额外字段")
check(offset_scenario.zip_names == items.map(&:archive_name),
      "偏移复跑目录仍为三件且名称正确")
items.each do |item|
  check(offset_scenario.zip_contents[item.archive_name] == item.content,
        "ZIP64 归档中 #{item.key} 经 rubyzip 按中央目录读出且内容一致")
end
check(offset_scenario.size_after_phase3 == offset_scenario.size_after_cd_landed,
      "偏移复跑中目录回执丢失后重开仍是同一归档大小")
check(offset_scenario.request_count_after_phase3 == offset_scenario.request_count_before_phase3,
      "偏移复跑中重开没有重复追加目录")

apparent_size = File.size(offset_scenario.zip_path)
allocated_blocks = File.stat(offset_scenario.zip_path).blocks || 0
stored_bytes = offset_storage.segments.sum { |_offset, bytes| bytes.bytesize }
detail("稀疏落盘文件表观大小: #{apparent_size} 字节 (#{format("%.2f", apparent_size / 1024.0 / 1024 / 1024)} GiB)")
detail("实际分配块约: #{(allocated_blocks * 512 / 1024.0).round(1)} KiB；替身保存的真实字节合计: #{stored_bytes}")
check(apparent_size > 0x1_0000_0000 && stored_bytes < 10_000,
      "存储替身以稀疏方式模拟 GB 级偏移，只保存样例真实字节")
offset_artifact = File.join(WORK, "GSB1109-PERSONAL-43925-offset-zip64.zip")
FileUtils.rm_f(offset_artifact)
FileUtils.ln(offset_scenario.zip_path, offset_artifact)
pass("ZIP64 稀疏样例已链接到: #{offset_artifact}（稀疏硬链接，不额外占用块；可用支持 ZIP64 的解压工具打开）")

# ---------------------------------------------------------------------------
heading("7. 兼容性：原有直接写完再关闭的调用照常可用")
# ---------------------------------------------------------------------------
direct_path = File.join(WORK, "direct-streamer.zip")
File.open(direct_path, "w+b") do |file|
  ZipKit::Streamer.open(file) do |zip|
    zip.write_stored_file("hello.txt") { |sink| sink << "hello-zipkit-direct" }
    zip.write_deflated_file("data.bin") { |sink| sink << ("abcdefgh" * 100) }
  end
end
Zip::File.open(direct_path) do |zip_file|
  check(zip_file.entries.map(&:name) == ["hello.txt", "data.bin"],
        "ZipKit::Streamer.open { ... } 直接写关闭仍生成正确目录")
  check(zip_file.read("hello.txt") == "hello-zipkit-direct", "直接调用的 stored 条目内容正确")
  check(zip_file.read("data.bin") == ("abcdefgh" * 100), "直接调用的 deflated 条目内容正确")
end

heading("样例完成：全部检查通过")
puts "  产物目录: #{WORK}"
puts "    - source_manifest.json                     来源单（版本 + 整件摘要）"
puts "    - memory/job-ledger.json                   作业账（跨三次 run）"
puts "    - memory/partner-bundle.zip                常规偏移三件归档"
puts "    - GSB1109-PERSONAL-43925-partners.zip      可下载归档副本"
puts "    - offset/offset-partner-bundle.zip         ZIP64 偏移复跑（稀疏）"
puts "    - GSB1109-PERSONAL-43925-offset-zip64.zip  ZIP64 归档副本"
puts "    - direct-streamer.zip                      原有直接调用兼容性产物"
