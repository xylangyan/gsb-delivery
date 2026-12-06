# frozen_string_literal: true

# GSB1109-PERSONAL-60108
# 邮件归档 ESEARCH 回包对账：受理号 K 的“从头翻 A / 从尾翻 B / COUNT 6 / 尾端外负窗 NIL”。
#
# 原则：
#   * 所有对照只使用工作区内冻结的 Net::IMAP 0.6.8 原生解析器
#     （lib/net/imap/response_parser.rb）解析固定本机响应原文，不手解析协议。
#   * 候选结果只受证据、UID 严格递增、UID 上下界约束；不摊平长区间、不枚举 32 位总数。
#   * 序位从 1 起，-1 为末条；负序窗把所落名次的 UID 按 UID 递增对齐。
#   * 窗口部分越界时按实际存在的名次核长度；窗完全落空必须是 NIL。

$LOAD_PATH.unshift(File.expand_path("../lib", __dir__))
require "net/imap"

UID_MIN = 1
UID_MAX = 4_294_967_295 # RFC 3501 UID 为 32 位非零无符号整数

LINES = []
REPORT = Object.new
REPORT.define_singleton_method(:puts) do |line = ""|
  LINES << line
  $stdout.puts(line)
end

# 一张保存的 ESEARCH 原回包（固定本机响应原文，CRLF 线格式）。
Evidence = Struct.new(:id, :ticket, :mailbox, :uidvalidity, :tag, :raw, :done_raw, keyword_init: true)

# 受理号 K 的工单明确给出的 tag -> 受理号/代次归属：
# A、B 同属 K 的同一次冻结搜索代次（同邮箱身份 + 同 UIDVALIDITY）；
# C6 是工单要求“再给 K 补”的真实 COUNT 回包（按 K 同代次参与联合签核）；
# NIL 是工单要求补的尾端外负窗探针。题目文本未给邮箱身份/UIDVALIDITY 的具体
# 数字，故用符号代次键表示；秩算术只依赖 tag 归属与 UID 序，不依赖这两个字面值。
K_MAILBOX = "K:mailbox-identity-from-ticket"
K_UV      = "K:UIDVALIDITY-generation-from-ticket"

EVIDENCES = [
  Evidence.new(
    id: "A", ticket: "K", mailbox: K_MAILBOX, uidvalidity: K_UV,
    tag: "K-A",
    raw: "* ESEARCH (TAG \"K-A\") UID PARTIAL (1:3 10,20,30)\r\n",
    done_raw: "K-A OK UID SEARCH partial head window completed\r\n"
  ),
  Evidence.new(
    id: "B", ticket: "K", mailbox: K_MAILBOX, uidvalidity: K_UV,
    tag: "K-B",
    raw: "* ESEARCH (TAG \"K-B\") UID PARTIAL (-1:-3 30,40,50)\r\n",
    done_raw: "K-B OK UID SEARCH partial tail window completed\r\n"
  ),
  Evidence.new(
    id: "C6", ticket: "K", mailbox: K_MAILBOX, uidvalidity: K_UV,
    tag: "K-C6",
    raw: "* ESEARCH (TAG \"K-C6\") UID COUNT 6\r\n",
    done_raw: "K-C6 OK UID SEARCH count credential completed\r\n"
  ),
  Evidence.new(
    id: "NIL", ticket: "K", mailbox: K_MAILBOX, uidvalidity: K_UV,
    tag: "K-NIL",
    raw: "* ESEARCH (TAG \"K-NIL\") UID PARTIAL (-6:-10 NIL)\r\n",
    done_raw: "K-NIL OK UID SEARCH tail-out negative window completed\r\n"
  )
].freeze

# 用冻结的原生解析器解析每张原文，并核对 ESEARCH 关联 tag 与完成行 tag 一致。
def parse_evidence(ev)
  parser = Net::IMAP::ResponseParser.new
  untagged = parser.parse(ev.raw)
  raise "expected UntaggedResponse, got #{untagged.class}" unless untagged.name == "ESEARCH"
  es = untagged.data
  raise "tag mismatch #{es.tag.inspect} vs #{ev.tag.inspect}" unless es.tag == ev.tag
  done = parser.parse(ev.done_raw)
  raise "done tag mismatch #{done.tag.inspect} vs #{ev.tag.inspect}" unless done.tag == ev.tag
  ev.define_singleton_method(:esearch) { es }
  es
end

# 独立复核器：把一个具体候选完整 UID 序列与全部回包原文解析结果逐条核对。
# 这是“每份压缩证据要能核全部回包”的执行器；实现题目规定的越界/NIL 长度规则。
def candidate_verdict(seq, evs, bounds = [UID_MIN, UID_MAX])
  lo, hi = bounds
  n = seq.length
  return [false, "总长 N=#{n} 不在允许范围"] if n.negative?
  return [false, "UID 不是严格递增: #{seq.inspect}"] unless seq.each_cons(2).all? { |x, y| x < y }
  return [false, "UID 越过上下界 #{bounds.inspect}: #{seq.inspect}"] unless
    seq.all? { |u| u.is_a?(Integer) && u >= lo && u <= hi }

  evs.each do |ev|
    es = ev.esearch
    if es.count && es.count != n
      return [false, "[#{ev.tag}] COUNT=#{es.count} 与候选总长 N=#{n} 不符"]
    end
    if es.min && (n.zero? || seq.first != es.min)
      return [false, "[#{ev.tag}] MIN=#{es.min} 与首条 UID=#{seq.first.inspect} 不符"]
    end
    if es.max && (n.zero? || seq.last != es.max)
      return [false, "[#{ev.tag}] MAX=#{es.max} 与末条 UID=#{seq.last.inspect} 不符"]
    end

    pr = es.partial
    next unless pr

    range = pr.range # 解析器已把有符号两端 minmax 规范化为整数 Range
    got = pr.results&.numbers # NIL -> nil
    if range.begin.positive?
      a, b = range.begin, range.end
      if a > n
        expect = nil
      else
        land_hi = [b, n].min
        expect = seq[a - 1...land_hi]
      end
      if got.nil?
        return [false, "[#{ev.tag}] 原文为 NIL，但候选在窗 #{a}:#{b} 仍有名次 #{expect.inspect}"] unless expect.nil? || expect.empty?
      elsif got.size != (expect || []).size || got != expect
        return [false, "[#{ev.tag}] 头窗 #{a}:#{b} 回包 UID=#{got.inspect}，候选所落名次 UID=#{expect.inspect}"]
      end
    else
      far_k = range.begin.abs  # 远端负序号绝对值 b（如 -10 -> 10）
      near_k = range.end.abs   # 近尾端负序号绝对值 a（如 -6 -> 6）
      if n < near_k
        expect = nil
      else
        k_hi = [far_k, n].min
        count_landed = k_hi - near_k + 1
        expect = (0...count_landed).map { |j| seq[n - k_hi + j] }
      end
      if got.nil?
        return [false, "[#{ev.tag}] 原文为 NIL，但负窗 -#{near_k}:-#{far_k} 在 N=#{n} 仍落 #{expect.inspect}"] unless expect.nil? || expect.empty?
      elsif got.size != (expect || []).size || got != expect
        return [false, "[#{ev.tag}] 尾窗 -#{near_k}:-#{far_k} 回包 UID=#{got.inspect}，候选所落名次 UID=#{expect.inspect}"]
      end
    end
  end
  [true, "全部 #{evs.size} 张回包核对通过"]
end

# 秩约束抽取：把每张 PARTIAL/COUNT/MIN/MAX 转成 N 的强约束与 秩->UID 赋值。
# RankTerm = [:abs, r] 表示绝对名次 r；[:tail, k] 表示名次 N-k（k=0 即末条）。
def extract_constraints(evs)
  claims = []   # 强制 N 为某个具体整数的来源（COUNT、越界截断窗长度）
  lower = 0     # N >= lower
  upper = UID_MAX # N <= upper（仅受 UID 空间与证据收紧）
  assigns = []  # [RankTerm, uid, tag, evidence_id]
  notes = []

  evs.each do |ev|
    es = ev.esearch
    if es.count
      claims << [es.count, "#{ev.tag} COUNT #{es.count}"]
    end
    if es.min
      assigns << [[:abs, 1], es.min, ev.tag]
    end
    if es.max
      assigns << [[:tail, 0], es.max, ev.tag]
    end

    pr = es.partial
    next unless pr
    range = pr.range
    got = pr.results&.numbers

    if range.begin.positive?
      a, b = range.begin, range.end
      width = b - a + 1
      if got.nil?
        upper = [upper, a - 1].min
        notes << "[#{ev.tag}] 头窗 #{a}:#{b} NIL => N <= #{a - 1}"
      else
        m = got.size
        raise "#{ev.tag}: PARTIAL 结果数 #{m} 超过窗宽 #{width}" if m > width
        if m == width
          lower = [lower, b].max
          notes << "[#{ev.tag}] 头窗 #{a}:#{b} 完整落 #{m} 条 => N >= #{b}；u#{a}..u#{b}=#{got.inspect}"
          got.each_with_index { |uid, j| assigns << [[:abs, a + j], uid, ev.tag] }
        else
          n_exact = a + m - 1
          claims << [n_exact, "#{ev.tag}] 头窗 #{a}:#{b} 远端越界、实落 #{m} 条 => N = #{n_exact}"]
          notes << "[#{ev.tag}] 头窗 #{a}:#{b} 部分越界：实存名次 #{a}..#{n_exact}，按长度核 => N=#{n_exact}"
          got.each_with_index { |uid, j| assigns << [[:abs, a + j], uid, ev.tag] }
        end
      end
    else
      far_k = range.begin.abs
      near_k = range.end.abs
      width = far_k - near_k + 1
      if got.nil?
        upper = [upper, near_k - 1].min
        notes << "[#{ev.tag}] 尾窗 -#{near_k}:-#{far_k} NIL（完全落空）=> N <= #{near_k - 1}"
      else
        m = got.size
        raise "#{ev.tag}: PARTIAL 结果数 #{m} 超过窗宽 #{width}" if m > width
        if m == width
          lower = [lower, far_k].max
          notes << "[#{ev.tag}] 尾窗 -#{near_k}:-#{far_k} 完整落 #{m} 条 => N >= #{far_k}；" \
                   "u(N-#{far_k - 1})..u(N)=#{got.inspect}"
          got.each_with_index do |uid, j|
            k_term = far_k - j - 1 # 第 j 条（UID 递增序）落在名次 N-k_term
            assigns << [[:tail, k_term], uid, ev.tag]
          end
        else
          n_exact = near_k + m - 1
          claims << [n_exact, "#{ev.tag}] 尾窗 -#{near_k}:-#{far_k} 远端越界、实落 #{m} 条 => N = #{n_exact}"]
          notes << "[#{ev.tag}] 尾窗 -#{near_k}:-#{far_k} 部分越界：负序端伸过头，回包即名次 1..#{m} => N=#{n_exact}"
          got.each_with_index { |uid, j| assigns << [[:abs, j + 1], uid, ev.tag] }
        end
      end
    end
  end

  { claims: claims, lower: lower, upper: upper, assigns: assigns, notes: notes }
end

# 符号合并：所有强制 N 的等式必须指向同一个 N；共享 UID 的跨形式秩项给出锚点方程。
# 返回 [status, payload]；status=:unique 时 payload 为 {n:, rank_uid:, conflicts:[]}；
# status=:contradiction 时 payload 为冲突说明数组；status=:interval 时给出 N 区间与固定赋值。
def solve(evs)
  c = extract_constraints(evs)
  required_n = c[:claims].map(&:first)

  # 同一 UID 在严格递增且不重复的搜索结果中只能占一个名次。
  by_uid = c[:assigns].group_by { |_term, uid, _tag| uid }
  anchor_notes = []
  by_uid.each do |uid, rows|
    rows.combination(2).each do |(t1, _u1, tag1), (t2, _u2, tag2)|
      form1, v1 = t1
      form2, v2 = t2
      if form1 == form2
        if v1 != v2
          return [:contradiction, ["同一 UID #{uid} 在 #{tag1}/#{tag2} 对应同一秩项 #{t1.inspect} 但值不一致"]]
        end
        next
      end
      # abs r 与 tail k 相遇：N - k = r  => N = r + k
      if form1 == :abs && form2 == :tail
        n_anchor = v1 + v2
        required_n << n_anchor
        anchor_notes << "UID #{uid}：#{tag1} 固定名次 #{v1}，#{tag2} 尾窗名次 N-#{v2}；同一名次 => N=#{n_anchor}"
      elsif form2 == :abs && form1 == :tail
        n_anchor = v2 + v1
        required_n << n_anchor
        anchor_notes << "UID #{uid}：#{tag2} 固定名次 #{v2}，#{tag1} 尾窗名次 N-#{v1}；同一名次 => N=#{n_anchor}"
      end
    end
  end

  # 同一秩项被赋不同 UID（N 无关的形式）直接冲突。
  c[:assigns].group_by(&:first).each do |term, rows|
    uids = rows.map { |_t, u, _tag| u }.uniq
    if uids.size > 1
      return [:contradiction, ["秩项 #{term.inspect} 被赋予不同 UID #{uids.inspect}（tags: #{rows.map(&:last).uniq.inspect}）"]]
    end
  end

  n_lo = c[:lower]
  n_hi = c[:upper]
  in_bounds = ->(n) { n >= n_lo && n <= n_hi }

  if required_n.empty?
    return [:interval, { interval: [n_lo, n_hi], assigns: c[:assigns], notes: c[:notes] + anchor_notes }]
  end

  distinct_n = required_n.uniq
  unless distinct_n.size == 1
    detail = distinct_n.map do |n|
      sources = c[:claims].select { |cn, _src| cn == n }.map(&:last)
      anchors = anchor_notes.reject { |note| note !~ /=> N=#{n}\z/ }
      "N=#{n} 的来源：#{sources.concat(anchors).join("；")}"
    end
    return [:contradiction, ["同一受理号下各回包强制出不同总长：#{distinct_n.inspect}", *detail,
                             "冲突原 tag：#{evs.map(&:tag).inspect}"]]
  end

  n = distinct_n.first
  unless in_bounds.call(n)
    return [:contradiction, ["推得 N=#{n} 越过证据区间 [#{n_lo}, #{n_hi}]（NIL/窗长约束）"]]
  end

  rank_uid = {}
  c[:assigns].each do |term, uid, tag|
    rank = term[0] == :abs ? term[1] : n - term[1]
    return [:contradiction, ["#{tag} 的秩项 #{term.inspect} 在 N=#{n} 落到非法名次 #{rank}"]] if rank < 1 || rank > n
    if rank_uid.key?(rank) && rank_uid[rank] != uid
      return [:contradiction, ["N=#{n} 时名次 #{rank} 同时被赋 UID #{rank_uid[rank]} 与 #{uid}（tags #{tag}）"]]
    end
    rank_uid[rank] = uid
  end

  ordered = rank_uid.sort_by { |r, _u| r }
  ordered.each_cons(2) do |(r1, u1), (r2, u2)|
    if u1 >= u2
      return [:contradiction, ["N=#{n} 时名次 #{r1}->UID #{u1} 与名次 #{r2}->UID #{u2} 不满足严格递增/唯一"]]
    end
  end
  unless rank_uid.values.all? { |u| u >= UID_MIN && u <= UID_MAX }
    return [:contradiction, ["赋值 UID 越出 32 位 UID 边界"]]
  end

  [:unique, { n: n, rank_uid: rank_uid, notes: c[:notes] + anchor_notes }]
end

def print_parse(ev)
  es = ev.esearch
  REPORT.puts "  原文: #{ev.raw.inspect}"
  REPORT.puts "  解析: tag=#{es.tag.inspect} UID=#{es.uid.inspect} COUNT=#{es.count.inspect} " \
              "MIN=#{es.min.inspect} MAX=#{es.max.inspect}"
  if (pr = es.partial)
    REPORT.puts "        PARTIAL range=#{pr.range.inspect} results=#{pr.results&.numbers.inspect} " \
                "(SequenceSet #{pr.results&.string.inspect})"
  end
end

REPORT.puts "=" * 78
REPORT.puts "GSB1109-PERSONAL-60108 受理号 K — Net::IMAP ESEARCH 冻结搜索对账"
REPORT.puts "解析器: #{Net::IMAP::VERSION}（工作区冻结副本 lib/net/imap）"
REPORT.puts "=" * 78

EVIDENCES.each { |ev| parse_evidence(ev) }

REPORT.puts "\n[1] 固定本机响应原文 -> 冻结 Net::IMAP 原生解析"
EVIDENCES.each do |ev|
  REPORT.puts "- 回包 #{ev.id}  tag=#{ev.tag}  工单归属: 受理号 #{ev.ticket} / " \
              "mailbox=#{ev.mailbox} / UIDVALIDITY=#{ev.uidvalidity}"
  print_parse(ev)
end

# 解析器语义自检：与仓库 RFC9394 夹具同款结构必须一致。
parser = Net::IMAP::ResponseParser.new
fixture = parser.parse("* ESEARCH (TAG \"A01\") UID PARTIAL (-1:-100 200:250,252:300)\r\n").data
raise "parser semantics drift" unless fixture.partial ==
  Net::IMAP::ESearchResult::PartialResult.new(-100..-1, Net::IMAP::SequenceSet[200..250, 252..300])
REPORT.puts "\n[2] 解析器自检通过：-1:-100 规范化为 Range(-100..-1)，与 test 夹具期望一致。"

def run_scenario(title, evs, witnesses: [])
  REPORT.puts "\n" + "-" * 78
  REPORT.puts "场景：#{title}"
  REPORT.puts "证据 tags: #{evs.map(&:tag).inspect}"
  status, payload = solve(evs)
  case status
  when :unique
    REPORT.puts "求解结果：唯一可行总长 N = #{payload[:n]}（总长区间 [#{payload[:n]}, #{payload[:n]}]）"
    payload[:notes].each { |note| REPORT.puts "  · #{note}" }
    seq = Array.new(payload[:n]) { |i| payload[:rank_uid][i + 1] }
    missing = seq.each_with_index.select { |u, _i| u.nil? }.map { |_u, i| i + 1 }
    REPORT.puts "  秩->UID 核定: #{payload[:rank_uid].sort.map { |r, u| "第#{r}名次=UID #{u}" }.join("，")}"
    if missing.empty?
      REPORT.puts "  完整冻结结果序列（按 UID 递增）: #{seq.inspect}"
      ok, msg = candidate_verdict(seq, evs)
      REPORT.puts "  原生规则复核唯一序列: #{ok ? "通过" : "失败"} — #{msg}"
      raise "unique sequence failed verification" unless ok
    else
      REPORT.puts "  未被证据固定的名次: #{missing.inspect}（这些名次 UID 不唯一）"
    end
    witnesses.each do |w|
      ok, msg = candidate_verdict(w, evs)
      REPORT.puts "  压缩候选 #{w.inspect}: #{ok ? "可核全部回包 ✓" : "不可行 ✗"} — #{msg}"
    end
  when :interval
    REPORT.puts "求解结果：无锚点钉死 N，可行总长连续区间 N ∈ [#{payload[:interval][0]}, #{payload[:interval][1]}]"
    payload[:notes].each { |note| REPORT.puts "  · #{note}" }
    witnesses.each do |w|
      ok, msg = candidate_verdict(w, evs)
      REPORT.puts "  压缩候选 #{w.inspect} (N=#{w.length}): #{ok ? "可核全部回包 ✓" : "不可行 ✗"} — #{msg}"
    end
  when :contradiction
    REPORT.puts "求解结果：没有共同结果（证据互相矛盾）"
    payload.each { |line| REPORT.puts "  ✗ #{line}" }
    REPORT.puts "  矛盾证据原 tag 与原文："
    evs.each do |ev|
      REPORT.puts "    tag=#{ev.tag} id=#{ev.id}: #{ev.raw.strip}"
    end
    witnesses.each do |w|
      ok, msg = candidate_verdict(w, evs)
      REPORT.puts "  探针候选 #{w.inspect}: #{ok ? "意外可行" : "被否"} — #{msg}"
    end
  end
  [status, payload]
end

ka = EVIDENCES[0]
kb = EVIDENCES[1]
kc = EVIDENCES[2]
kn = EVIDENCES[3]

run_scenario(
  "K 主干：A 头窗 (1:3 10,20,30) + B 尾窗 (-1:-3 30,40,50)，同一受理号 K/同一代次",
  [ka, kb]
)

run_scenario(
  "K 主干 + 尾端外负窗 NIL (-6:-10 NIL)：核 NIL 给出的总数限制",
  [ka, kb, kn]
)

run_scenario(
  "反事实一：仅 A + 真实 COUNT 6（B 缺失/未入卷）",
  [ka, kc],
  witnesses: [
    [10, 20, 30, 31, 32, 33],
    [10, 20, 30, 40, 50, 60]
  ]
)

run_scenario(
  "反事实二：仅 B + 真实 COUNT 6（A 缺失）",
  [kb, kc],
  witnesses: [
    [1, 2, 3, 30, 40, 50],
    [5, 10, 20, 30, 40, 50]
  ]
)

run_scenario(
  "联合签核：A + B + 补入的真实 COUNT 6 —— 三份能否同属一次冻结搜索",
  [ka, kb, kc],
  witnesses: [
    [10, 20, 30, 40, 50],        # A+B 合并出的 N=5 序列
    [10, 20, 30, 40, 50, 60]    # A+COUNT6 的一个 N=6 候选
  ]
)

run_scenario(
  "单独 NIL 凭据：(-6:-10 NIL) 自身给出的总长上限",
  [kn],
  witnesses: [
    [10, 20, 30, 40, 50], # N=5：窗内 k=6..10 全部越界 -> 与 NIL 相容
    [10, 20, 30, 40, 50, 60] # N=6：k=6 落名次 1 -> 必须有 1 条 UID，不能 NIL
  ]
)

# 越界长度规则的原生复核小测：N=2 时 -1:-3 窗只落 2 个名次。
REPORT.puts "\n" + "-" * 78
REPORT.puts "边界规则小测：部分越界按实际名次核长度"
truncated = Evidence.new(id: "T", ticket: "T", mailbox: "m", uidvalidity: 1, tag: "K-T",
                         raw: "* ESEARCH (TAG \"K-T\") UID PARTIAL (-1:-3 10,20)\r\n",
                         done_raw: "K-T OK\r\n")
parse_evidence(truncated)
ok1, m1 = candidate_verdict([10, 20], [truncated])
ok2, m2 = candidate_verdict([10, 20, 30], [truncated])
REPORT.puts "  原文 (-1:-3 10,20) 对候选 N=2 [10,20]: #{ok1 ? "通过" : "失败"} (#{m1})"
REPORT.puts "  原文 (-1:-3 10,20) 对候选 N=3 [10,20,30]: #{ok2 ? "通过(不应)" : "被否"} (#{m2})"
raise "overflow rule broken" unless ok1 && !ok2

out = LINES.join("\n") + "\n"
File.write(File.expand_path("verification_output.txt", __dir__), out)
