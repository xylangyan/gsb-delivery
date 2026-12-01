# frozen_string_literal: true

# GSB1109-PERSONAL-43861
# 三台采集机日志 × 接收仓文件号回执 的签收对账：可重演短顺序 + 时序约束枚举。
#
# 运行（在 workspace 根目录）：
#   GEM_HOME="$PWD/.gems/ruby/4.0.0" GEM_PATH="$PWD/.gems/ruby/4.0.0" \
#     /Users/guo/.local/share/mise/installs/ruby/4.0.7/bin/ruby case-43861/replay.rb
#
# 第一段用 workspace 内的真实 socketry/async 2.46.0 跑一遍题面两条链，
# 证明 defer_cancel / 父子取消传播下的真实事件先后；
# 第二段把题面关系落成“本地刻度表”，枚举各机固定偏移（钟差 <= 2.0s）下的
# 跨机先后，并校验两个结论相反但都合法的归属世界 W+ / W-。
# 真实排查时，用采集日志与接收仓回执的原始行替换 EVIDENCE 常量即可重跑。

require "json"
require "fileutils"
require_relative "../lib/async"
require_relative "../lib/async/queue"

$stdout.sync = true
$stderr.sync = true

CASE_DIR = __dir__
ARTIFACTS = File.join(CASE_DIR, "artifacts")
FileUtils.mkdir_p(ARTIFACTS)

TICK_SECONDS = 0.1 # 一个刻度 = 0.1s；“按本地时钟刻度处理”

# ---------------------------------------------------------------------------
# 第一段：真实 Async 语义重演（父 P / 受保护子 A / 未保护子 B）
# ---------------------------------------------------------------------------

class ReceiptLedger
  # 接收端视角：只记录带文件号、连接号的仓库确认；另存上次重试遗留的待确认账。
  def initialize
    @acks = []
    @pending = {
      "CN-R0-3" => {file_no: "F-43861", name: "segment-43861.dat", since_tick: 891}
    }
  end

  def acknowledge!(conn:, file_no:, name:, tick:)
    ack = {ack: "ACK-#{@acks.size + 1}", conn:, file_no:, name:, repo_tick: tick}
    @acks << ack
    @pending.delete(conn)
    ack
  end

  attr_reader :acks, :pending
end

def run_async_replay
  trace = []
  ledger = ReceiptLedger.new
  write_a = File.join(ARTIFACTS, "segment-43861.dat")
  write_b = File.join(ARTIFACTS, "B-must-not-exist.dat")
  File.delete(write_a) if File.exist?(write_a)
  File.delete(write_b) if File.exist?(write_b)

  child_a = nil
  child_b = nil

  Async do |root|
    # 用带缓冲的 Queue 做握手：子任务“已进入保护区/已挂到取消点”的信号
    # 即使先于父任务 wait 也不会丢（Notification 是边沿触发，先 signal 会丢）。
    a_parked = Async::Queue.new
    a_go = Async::Queue.new
    b_parked = Async::Queue.new

    parent = root.async(annotation: "P-parent-fetch") do |task|
      log = lambda do |source, event, **fields|
        trace << {seq: trace.size + 1, source:, event:, **fields}
      end

      log.call("M1/P", "parent_start")

      child_a = task.async(annotation: "A-protected-writer") do |child|
        child.defer_cancel do
          log.call("M1/A", "enter_defer_cancel", local_tick: 1000)
          a_parked.push(:inside)
          a_go.pop # 停在保护区内的写前点；此时取消若到达只会被延迟

          log.call("M1/A", "resume_inside_region",
                   cancel_deferred: child.cancel_deferred?, local_tick: 1006)

          File.write(write_a, "capture segment-43861 payload\n")
          log.call("M1/A", "write_file_done",
                   file: File.basename(write_a), bytes: File.size(write_a), local_tick: 1012)

          log.call("M1/A", "send_on_connection", conn: "CN-A7", file_no: "F-43861", local_tick: 1013)
          ledger.acknowledge!(conn: "CN-A7", file_no: "F-43861",
                              name: "segment-43861.dat", tick: 1015)

          log.call("M1/A", "exit_defer_cancel", local_tick: 1014)
        end
        log.call("M1/A", "task_settled", status: child.status)
      end

      child_b = task.async(annotation: "B-unprotected") do |child|
        log.call("M1/B", "child_start", local_tick: 1000)
        b_parked.push(:parked)

        # 未进入保护区：裸 sleep 是取消点；父取消传播来的 Async::Cancel 在该点展开，
        # 其后的写文件语句不可达（与题面“发取消后没有写文件”一致）。
        sleep(10)

        File.write(write_b, "this write must never happen\n")
        log.call("M1/B", "write_file_UNEXPECTED")
      end

      # 复刻“取消到达时 A 已在延迟取消区间内、B 未进入保护区”的机内先后。
      a_parked.pop
      b_parked.pop
      task.yield

      log.call("M1/P", "parent_sends_cancel", local_tick: 1006)
      task.cancel # 当前任务即父 P：直接 raise Cancel -> cancelled! -> stop_children
    end

    # 父 P 取消并完成向两个子任务的传播后，才放行 A 的保护区内写；
    # B 的 sleep 永不放行，取消异常会直接把它展开。
    parent.wait
    trace << {seq: trace.size + 1, source: "ROOT", event: "parent_cancelled", status: parent.status}

    a_go.push(:go)
    child_a.wait
    sleep(0.2) # 留出调度轮次，让注入 B 的 Cancel 完成展开
    child_b.wait

    trace << {seq: trace.size + 1, source: "ROOT", event: "replay_settled",
              a_status: child_a.status, b_status: child_b.status,
              a_file_exists: File.exist?(write_a), b_file_exists: File.exist?(write_b)}
  end

  {
    trace:,
    receiver_acks: ledger.acks,
    pending_ledger_after: ledger.pending,
    files: {
      a_written: File.exist?(write_a),
      b_written: File.exist?(write_b)
    },
    statuses: {a: child_a&.status, b: child_b&.status}
  }
end

# ---------------------------------------------------------------------------
# 第二段：本地刻度表 + 固定偏移枚举 + 两个归属世界校验
# ---------------------------------------------------------------------------

# 题面关系的具体刻度落成（单位 tick=0.1s，读数均为各机本地钟刻度）。
# 真实排查时用日志/回执原始行替换这些值；事件的机内先后顺序是硬约束。
EVIDENCE = {
  M1: {
    label: "collector-alpha（Async 抓取进程：父 P + 子 A/B）",
    events: [
      {id: :a_enter,   tick: 1000, order: 1, owner: :A,   note: "A 已进入 defer_cancel 保护区"},
      {id: :p_cancel,  tick: 1006, order: 2, owner: :P,   note: "父任务发出取消"},
      {id: :a_arm,     tick: 1006, order: 3, owner: :A,   note: "A 的取消被延迟（@defer_cancel=Cause）"},
      {id: :b_hit,     tick: 1006, order: 4, owner: :B,   note: "B 在保护区外收到 Cancel"},
      {id: :b_end,      tick: 1007, order: 5, owner: :B,   note: "B 终止；本机日志无 write 事件"},
      {id: :a_write,   tick: 1012, order: 6, owner: :A,   note: "A 实际写出 segment-43861.dat（F-43861）"},
      {id: :a_send,    tick: 1013, order: 7, owner: :A,   note: "A 经连接 CN-A7 发出 F-43861"},
      {id: :a_exit,    tick: 1014, order: 8, owner: :A,   note: "A 退出保护区，延迟 Cancel 生效"}
    ]
  },
  M2: {
    label: "collector-beta（前次重试 R0 所在段）",
    events: [
      {id: :r0_orig,   tick: 890, order: 1, owner: :R0,  note: "前次重试“原件”经连接 CN-R0-3 发送同文件 F-43861"},
      {id: :r0_ledger, tick: 891, order: 2, owner: :LED, note: "待确认账遗留：CN-R0-3 / F-43861 / awaiting"},
      {id: :r0_retry,  tick: 906, order: 3, owner: :R0R, note: "前次重试的重发件经连接 CN-R0-4（W- 世界用到的合法旧线归属）"}
    ]
  },
  M3: {
    label: "collector-gamma（第三台采集机段，时钟对齐用）",
    events: [
      {id: :g_beat,    tick: 1006, order: 1, owner: :X,   note: "段内心跳刻度覆盖争议窗口；不涉及争议回执"}
    ]
  },
  R: {
    label: "receipt-repo（接收仓回执，接收端独立记录）",
    events: [
      {id: :ack1, tick: 1015, order: 1, owner: :ACK, conn: "R-118", note: "ACK-1：F-43861 / segment-43861.dat"},
      {id: :ack2, tick: 1021, order: 2, owner: :ACK, conn: "R-121", note: "ACK-2：F-43861 / segment-43861.dat"}
    ]
  }
}

# 全局时间（tick）：T = 本地读数 - bias[m]，bias = 本机钟读数 - 真实时间。
# 约束：同一台整段一个 bias；三台采集机 bias 两两差 <= 20 ticks（2.0s）。
SKEW_TICKS = 20
BIAS_GRID = (-10..10).to_a

def global_tick(machine, tick, biases)
  tick - biases[machine]
end

# 枚举全部满足钟差包络的偏移组合，统计关键跨机先后是否 invariant。
def enumerate_order_ambiguity
  key_pairs = [
    [:a_send, :M1, :ack1, :R, "A 发送(CN-A7) vs ACK-1"],
    [:a_send, :M1, :ack2, :R, "A 发送(CN-A7) vs ACK-2"],
    [:a_write, :M1, :ack1, :R, "A 写出 vs ACK-1"],
    [:r0_orig, :M2, :ack1, :R, "R0 原件发送 vs ACK-1"],
    [:p_cancel, :M1, :ack1, :R, "父取消 vs ACK-1"]
  ]

  stats = key_pairs.map do |e1, m1, e2, m2, label|
    t1 = EVIDENCE[m1][:events].find { |e| e[:id] == e1 }[:tick]
    t2 = EVIDENCE[m2][:events].find { |e| e[:id] == e2 }[:tick]
    before = after = equal = 0
    witness_flip = nil

    BIAS_GRID.each do |b1|
      BIAS_GRID.each do |b2|
        next if (b1 - b2).abs > SKEW_TICKS # 两机钟差 <= 2s（网格内自动满足，保留通用检查）
        g1 = t1 - b1
        g2 = t2 - b2
        if g1 < g2
          before += 1
        elsif g1 > g2
          after += 1
          witness_flip ||= {biases: {m1 => b1, m2 => b2}, global: {e1 => g1, e2 => g2}}
        else
          equal += 1
        end
      end
    end

    {pair: label, e1:, m1:, e2:, m2:, e1_before_e2: before, e1_after_e2: after, equal:,
     flip_witness: witness_flip}
  end

  {bias_grid: BIAS_GRID, skew_ticks: SKEW_TICKS, pair_stats: stats}
end

# 校验一个归属世界：给定偏移 + 每条回执的归属 episode，检查
# 1) 机内顺序与题面可信顺序一致（表本身已按 order 排列，这里复核同机单调）；
# 2) 偏移包络；
# 3) 每条“回执←发送”的全局先后（发送必须早于回执，含网络时延至少 1 tick）；
# 4) 单连接至多一条回执（反双重计数）。
def validate_world(name, verdict, biases, assignments)
  errors = []

  EVIDENCE.each do |machine, table|
    ticks = table[:events].sort_by { |e| [e[:order], e[:tick]] }
    ticks.each_cons(2) do |e, f|
      if f[:tick] < e[:tick] && f[:order] > e[:order]
        # 同刻度允许同 tick；若 order 增大而 tick 回退则违背机内顺序可信
        errors << "#{machine} 机内顺序冲突: #{e[:id]}(t=#{e[:tick]},ord=#{e[:order]}) -> #{f[:id]}(t=#{f[:tick]},ord=#{f[:order]})"
      end
    end
  end

  collector_biases = biases.slice(:M1, :M2, :M3).values
  if (collector_biases.max - collector_biases.min).abs > SKEW_TICKS
    errors << "三台采集机偏移 spread=#{collector_biases.max - collector_biases.min} > 20 ticks(2.0s)"
  end

  send_events = {
    A:   {machine: :M1, id: :a_send, conn: "CN-A7"},
    R0:  {machine: :M2, id: :r0_orig, conn: "CN-R0-3"},
    R0R: {machine: :M2, id: :r0_retry, conn: "CN-R0-4"}
  }
  ack_events = EVIDENCE[:R][:events].each_with_object({}) { |e, h| h[e[:id]] = e }

  conn_used = Hash.new(0)
  global_order = []
  assignments.each do |ack_id, owner|
    ack = ack_events[ack_id]
    send = send_events[owner] or raise "未知归属 #{owner}"
    send_row = EVIDENCE[send[:machine]][:events].find { |e| e[:id] == send[:id] }

    t_send = global_tick(send[:machine], send_row[:tick], biases)
    t_ack = global_tick(:R, ack[:tick], biases)
    global_order << {at: t_send, kind: :send, id: send[:id], owner:, conn: send[:conn]}
    global_order << {at: t_ack, kind: :ack, id: ack_id, owner:, conn: ack[:conn]}

    if t_ack <= t_send
      errors << "时序不可能: #{ack_id}(全局 t=#{t_ack}) 不晚于 #{owner} 发送 #{send[:id]}(全局 t=#{t_send})"
    end

    conn_used[send[:conn]] += 1
    if conn_used[send[:conn]] > 1
      errors << "同一连接 #{send[:conn]} 被匹配了两条回执（单交付单确认），全局时序不可能"
    end
  end

  global_order.sort_by! { |o| [o[:at], o[:kind] == :ack ? 1 : 0] }

  {name:, verdict:, biases:, assignments:, valid: errors.empty?, errors:, global_order:}
end

def run_timeline_analysis
  ambiguity = enumerate_order_ambiguity

  # W+：连接号交叉对应后，ACK-1(R-118) -> A 的 CN-A7；ACK-2(R-121) -> R0 原件 CN-R0-3（核销待确认账）。
  world_plus = validate_world(
    "W+ 新链已签（一一对应：一条归 A，一条归前次重试原件）",
    "A 的退出文件 segment-43861.dat 已在接收仓签收（ACK-1 ↔ CN-A7）",
    {M1: 0, M2: 0, M3: 0, R: 0},
    {ack1: :A, ack2: :R0}
  )

  # W-：连接号/账本的另一合法归属——两条回执都由前次重试谱系解释
  # （ACK-2 ↔ 待确认账 CN-R0-3 原件；ACK-1 ↔ 同次重试的重发连接 CN-R0-4）；
  # A 的 CN-A7 交付在本回执摘录窗内没有可归属确认。
  world_minus = validate_world(
    "W- 新链未获可归属签收（两条回执均归前次重试谱系）",
    "现有两条回执不能把 A 的退出文件列为已签；被签收的是 R0/R0R 旧线文件",
    {M1: 10, M2: -10, M3: 0, R: 10},
    {ack1: :R0R, ack2: :R0}
  )

  # 同一 W- 归属在零偏移下也成立，说明差异来自“归属解释”而非硬刻度冲突；
  # 上面选极端偏移（M1 比 M2 快 2.0s 包络边界）是为了同时演示钟差对跨机先后的翻转能力。
  world_minus_zero = validate_world(
    "W-（零偏移复核）",
    world_minus[:verdict],
    {M1: 0, M2: 0, M3: 0, R: 0},
    {ack1: :R0R, ack2: :R0}
  )

  {ambiguity:, worlds: [world_plus, world_minus, world_minus_zero]}
end

# ---------------------------------------------------------------------------
# 报告输出
# ---------------------------------------------------------------------------

def tick_label(t)
  format("%+.1fs", t * TICK_SECONDS)
end

def print_async_report(replay)
  puts "=" * 78
  puts "第一段 真实 Async #{Async::VERSION} 重演：机内事件顺序（seq 即真实执行序）"
  puts "=" * 78
  replay[:trace].each do |e|
    tick = e[:local_tick] ? " [本地刻度 #{e[:local_tick]}]" : ""
    extra = e.slice(:status, :cancel_deferred, :file, :bytes, :conn, :file_no,
                    :a_status, :b_status, :a_file_exists, :b_file_exists).compact
    extra_s = extra.empty? ? "" : "  #{extra.map { |k, v| "#{k}=#{v.inspect}" }.join(" ")}"
    puts format("%3d  %-10s %-26s%s%s", e[:seq], e[:source], e[:event], tick, extra_s)
  end
  puts
  puts "落盘文件: A=#{replay[:files][:a_written]} (artifacts/segment-43861.dat), " \
       "B=#{replay[:files][:b_written]} (artifacts/B-must-not-exist.dat)"
  puts "接收端模型回执: #{replay[:receiver_acks].map { |a| "#{a[:ack]}(#{a[:conn]}/#{a[:file_no]})" }.join(", ")}"
  puts "重演后待确认账剩余: #{replay[:pending_ledger_after].empty? ? "{}（CN-R0-3 未被本次模型触碰，仍在账）" : replay[:pending_ledger_after].inspect}"
  puts
end

def print_world(world)
  puts "-" * 78
  puts "#{world[:name]}"
  puts "  结论: #{world[:verdict]}"
  puts "  偏移 bias(tick): M1=#{world[:biases][:M1]} M2=#{world[:biases][:M2]} " \
       "M3=#{world[:biases][:M3]} R=#{world[:biases][:R]} " \
       "(采集机 spread=#{world[:biases].slice(:M1, :M2, :M3).values.max - world[:biases].slice(:M1, :M2, :M3).values.min} ticks = " \
       "#{(world[:biases].slice(:M1, :M2, :M3).values.max - world[:biases].slice(:M1, :M2, :M3).values.min) * TICK_SECONDS}s)"
  if world[:valid]
    puts "  校验: 通过（机内顺序可信、偏移 <=2.0s、发送先于回执、单连接单回执）"
    puts "  全局短顺序（全局刻度，相对同一参考；tick=0.1s）:"
    world[:global_order].each do |o|
      tag = o[:kind] == :send ? "发送" : "回执"
      puts format("    t=%6d (%7s)  %-10s %-6s conn=%-8s -> 归属 %s",
                  o[:at], tick_label(o[:at]), tag, o[:id], o[:conn], o[:owner])
    end
  else
    puts "  校验: 不可能 -> #{world[:errors].join("; ")}"
  end
  puts
end

async_result = run_async_replay
File.write(File.join(ARTIFACTS, "async-replay-trace.json"), JSON.pretty_generate(async_result))
print_async_report(async_result)

timeline = run_timeline_analysis
File.write(File.join(ARTIFACTS, "timeline-worlds.json"), JSON.pretty_generate(timeline))

puts "=" * 78
puts "第二段 时钟偏移枚举：关键跨机先后在 2.0s 包络内是否 invariant"
puts "=" * 78
timeline[:ambiguity][:pair_stats].each do |s|
  puts format("  %-28s 前者早于后者 %4d 组 / 晚于 %4d 组 / 同刻 %3d 组",
              s[:pair], s[:e1_before_e2], s[:e1_after_e2], s[:equal])
  if s[:flip_witness]
    w = s[:flip_witness]
    puts "      翻转样例: biases=#{w[:biases].inspect} 全局刻度 #{w[:global].inspect}（同一对事件在合法偏移下先后可反转）"
  end
end
puts

timeline[:worlds].each { |w| print_world(w) }

puts "=" * 78
puts "判定摘要"
puts "=" * 78
a_replay_ok = async_result[:trace].any? { |e| e[:event] == "write_file_done" } &&
               async_result[:files][:a_written] && !async_result[:files][:b_written]
a_status = async_result[:trace].last[:a_status]
b_status = async_result[:trace].last[:b_status]
puts "  [硬事实-任何时序] A 保护区内 write_file_done=#{a_replay_ok}；A 终态=#{a_status}；" \
     "B 终态=#{b_status}；B 文件存在=#{async_result[:files][:b_written]}"
puts "  [硬约束] W+ 合法=#{timeline[:worlds][0][:valid]}；W- 合法=#{timeline[:worlds][1][:valid]}；" \
     "W-零偏移复核=#{timeline[:worlds][2][:valid]}"
puts "  产物: case-43861/artifacts/async-replay-trace.json, case-43861/artifacts/timeline-worlds.json"
