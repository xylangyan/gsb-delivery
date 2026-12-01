# Scenario inquiry: chunk commit / rollback / late-ack semantics
# Run: ruby -Ilib chunk_rollback_inquiry.rb
#
# 故事 -> Fluentd 概念映射:
#   设备观测        -> events (chunk 内的记录)
#   厂 / 班次       -> chunk metadata (tag / timekey)
#   仓库            -> output 目的地
#   签字 / 回执     -> commit (按 chunk unique_id purge_chunk)
#   已落未签字      -> dequeued chunk (已写出, 等 delayed commit)
#   回切            -> rollback (takeback_chunk 回到队首)
#   源身份书签      -> chunk.unique_id
#   入账            -> purged (已提交)

$LOAD_PATH.unshift File.expand_path('lib', __dir__)
require 'fluent/test'
require 'fluent/plugin/buf_memory'
require 'fluent/plugin/base'
require 'fluent/plugin_id'
require 'fluent/log'
require 'fluent/unique_id'

Fluent::Test.setup

class InquiryOwner < Fluent::Plugin::Base
  include Fluent::PluginId
  include Fluent::PluginLoggerMixin
end

def new_buffer(compress: 'gzip')
  buffer_conf = Fluent::Config::Element.new('buffer', '', { 'compress' => compress }, [])
  owner = InquiryOwner.new
  owner.configure(Fluent::Config::Element.new('ROOT', '', {}, [buffer_conf]))
  buf = Fluent::Plugin::MemoryBuffer.new
  buf.owner = owner
  buf.configure(buffer_conf)
  buf.start
  buf
end

def hid(id) = Fluent::UniqueId.hex(id)[8...16] # 跳过时间前缀, 取随机部分便于区分身份

def show_buffer(buf, title)
  q = buf.queue.map { |c| "#{hid(c.unique_id)}@#{c.metadata.tag}(seq=#{c.metadata.seq},#{c.size}条,#{c.state})" }
  d = buf.dequeued.values.map { |c| "#{hid(c.unique_id)}@#{c.metadata.tag}(#{c.size}条)" }
  s = buf.statistics['buffer']
  puts "  [#{title}]"
  puts "    实际待发 queue:    #{q.empty? ? '(空)' : q.join(' ')}"
  puts "    仓库已接 dequeued: #{d.empty? ? '(空)' : d.join(' ')}"
  puts "    指标 statistics:   queue_length=#{s['queue_length']} queue_byte_size=#{s['queue_byte_size']} stage_byte_size=#{s['stage_byte_size']}"
end

DAY = Time.utc(2026, 12, 1).to_i
meta_a = Fluent::Plugin::Buffer::Metadata.new(DAY, 'factoryA.line_a', nil) # 原分组(厂A, 班次=当天)
meta_b = Fluent::Plugin::Buffer::Metadata.new(DAY, 'factoryA.line_b', nil) # 新产线(同一天 timekey)
meta_x = Fluent::Plugin::Buffer::Metadata.new(DAY, 'factoryC.metrics', nil) # 独立的厂

buf = new_buffer

puts "== 1. 本地样本: 原 chunk 含第 1~5 条, 入队并压缩 (gzip) =="
buf.write({ meta_a => %w[obs-1 obs-2 obs-3 obs-4 obs-5] }, enqueue: true)
old = buf.queue.first
puts "  原 chunk #{hid(old.unique_id)} @#{old.metadata.tag} timekey=#{old.metadata.timekey} #{old.size}条 state=#{old.state} compress=gzip"
OLD_ID = old.unique_id
show_buffer(buf, '入队后')

puts "\n== 2. 旧 chunk 出队: 仓库落 1,2,3(3 未签字), 4,5 未写入 -> 整chunk 在'已接范围'等回执 =="
shipped = buf.dequeue_chunk
puts "  dequeue #{hid(shipped.unique_id)} -> dequeued(已落未签字, 等 delayed commit)"
show_buffer(buf, '出队后')

puts "\n== 3. 回切 + 新版映射: 3,4 换到 line_b; 5 留原分组(新 chunk 复用旧序号 seq=0, 身份不同) =="
puts "  回切状态查询: takeback_chunk(在途旧chunk) => #{buf.takeback_chunk(OLD_ID)} (true=可回切, 已回队首)"
puts "  再次 takeback_chunk(同一id)           => #{buf.takeback_chunk(OLD_ID)} (false=不在已接范围, 无需再回切)"
re_shipped = buf.dequeue_chunk # 回切演练后重新出队, 恢复'已落未签字'状态等待迟到回执
puts "  旧 chunk 重新出队: #{hid(re_shipped.unique_id)} (与旧回执同一源身份书签)"
buf.write({ meta_b => %w[obs-3 obs-4] }, enqueue: true) # 新版映射: 3,4 -> line_b
buf.write({ meta_a => %w[obs-5] }, enqueue: true)       # 5 留原分组: 与旧 chunk 同 metadata/seq, 不同 unique_id
n1 = buf.queue.find { |c| c.metadata.tag == 'factoryA.line_b' }
n2 = buf.queue.find { |c| c.metadata.tag == 'factoryA.line_a' }
puts "  新 chunk N1=#{hid(n1.unique_id)}@line_b(3,4)  N2=#{hid(n2.unique_id)}@line_a(5)  旧=#{hid(OLD_ID)}"
puts "  N2 与旧 chunk 同来源分组(tag/timekey/seq 全同), 但 unique_id 不同 -> 身份不同"
show_buffer(buf, '重映射写入后')

puts "\n== 4. 先让新版正式收到 4 (N1 出队并提交) =="
c = buf.dequeue_chunk
raise 'order' unless c.unique_id == n1.unique_id
buf.purge_chunk(c.unique_id)
puts "  N1 #{hid(c.unique_id)} 已入账(purged)"
show_buffer(buf, 'N1 提交后')

puts "\n== 5. 旧 chunk 回送迟到的确认: 按源身份书签入账, 不覆盖新身份 =="
puts "  迟到回执前 dequeued 含旧身份: #{buf.dequeued.key?(OLD_ID)}"
buf.purge_chunk(OLD_ID) # 迟到的确认: 只按 unique_id 结算旧 chunk
puts "  purge_chunk(旧身份) 后 dequeued: #{buf.dequeued.keys.map { |k| hid(k) }.inspect} (空=旧账已结)"
puts "  N2(同序号新身份) 仍在队列未被旧回执覆盖: #{buf.queue.any? { |x| x.unique_id == n2.unique_id }}"
show_buffer(buf, '迟到确认入账后')

puts "\n== 6. 回执证据不足(重复/未知身份): 留待核, 状态不变, 独立的厂继续 =="
before = [buf.queue.map(&:unique_id), buf.dequeued.keys]
buf.purge_chunk(OLD_ID)               # 同一回执再到一次
buf.purge_chunk('unknown-chunk-id')   # 无法判断真实去处的回执
after = [buf.queue.map(&:unique_id), buf.dequeued.keys]
puts "  重复/未知回执后队列与已接范围不变: #{before == after} (受影响记录留待核, 不丢不重)"
buf.write({ meta_x => %w[c-obs-1] }, enqueue: true)
held = nil
cx = nil
while (c = buf.dequeue_chunk)
  if c.metadata.tag == 'factoryC.metrics'
    cx = c
  else
    held = c # N2 暂不结算, 留在下一步
  end
end
buf.purge_chunk(cx.unique_id)
puts "  独立的厂 factoryC chunk #{hid(cx.unique_id)} 正常提交, 不受存疑回执影响"
buf.takeback_chunk(held.unique_id) # N2 回到队首, 等待最后统一提交
puts "  N2 #{hid(held.unique_id)}@line_a(5) 仍在待发队列: #{buf.queue.first.unique_id == held.unique_id}"

puts "\n== 7. 只需提交剩余记录给能接受正确标签的下游 =="
while (c = buf.dequeue_chunk)
  tag, nrec = c.metadata.tag, c.size
  buf.purge_chunk(c.unique_id)
  puts "  剩余 chunk #{hid(c.unique_id)} @#{tag}(#{nrec}条) 已提交"
end
puts "  回切状态查询: takeback_chunk(已入账旧id) => #{buf.takeback_chunk(OLD_ID)} (false=已结清, 无法再回切)"
show_buffer(buf, '全部结清后')
