# 采购入仓票本机验收：
#
# * 用 FluentLogger 的原生 MessagePack 入口发送，字节由本机 IO.pipe 替身收下，
#   不经过真实 fluentd，也不从 Ruby 原对象的显示值推断，一律按接收端实际解出的
#   [tag, time, record] 三元组验收。
# * 供方对象（夹具）只明文约定线格式：Item 原生打整数、JSON 兜底成零填充文本；
#   Grade 只提供 JSON，原生打包必失败，整票走 JSON 后再 MessagePack。
# * 前置换算按供方类型 + 指定栏位一次选定，对本批该类型该栏位的所有出现生效，
#   费用按选中的换算条目计，不按票数；清单没开就用原对象。
# * 给出费用最小的可行换算表，并指出因打包失败或实际类型不符被排除的票与栏位；
#   同价按清单登记先后。
# * 纳秒模式下验收 EventTime 的秒与纳秒；普通发送仍走 FluentLogger#post 原入口。
#
# 运行（不依赖 fluentd / rspec-its）：
#   GEM_HOME=.gems/ruby/4.0.0 ruby -Ilib -Ispec \
#     .gems/ruby/4.0.0/bin/rspec spec/intake_acceptance_spec.rb

require 'rspec'
require 'msgpack'
require 'json'
require 'stringio'
require 'logger'
require 'fluent-logger'

module IntakeAcceptance
  # 供方货号对象：原生 MessagePack 输出整数货号；JSON 形态输出零填充文本。
  class Item
    attr_reader :code

    def initialize(code)
      @code = Integer(code)
    end

    def to_msgpack(packer = nil)
      @code.to_msgpack(packer)
    end

    def to_json(*args)
      padded.to_json(*args)
    end

    def as_json(*args)
      padded
    end

    def ==(other)
      other.is_a?(Item) && other.code == @code
    end
    alias eql? ==

    def hash
      [self.class, @code].hash
    end

    private

    def padded
      @code.to_s.rjust(3, '0')
    end
  end

  # 供方等级对象：只提供 JSON（无 #to_msgpack），原生打包必走整票 JSON 兜底。
  class Grade
    attr_reader :text

    def initialize(text)
      @text = text
    end

    def to_json(*args)
      @text.to_json(*args)
    end

    def as_json(*args)
      @text
    end

    def ==(other)
      other.is_a?(Grade) && other.text == @text
    end
    alias eql? ==

    def hash
      [self.class, @text].hash
    end
  end

  # 供方备注对象：同样只提供 JSON，且不在任何批准换算清单内，
  # 含它的票原生打包必失败并落入整票 JSON 兜底。
  class BatchNote
    attr_reader :text

    def initialize(text)
      @text = text
    end

    def to_json(*args)
      @text.to_json(*args)
    end

    def as_json(*args)
      @text
    end
  end

  # 一张合成入仓票。time 给定时走 post_with_time，否则走普通 post 入口。
  Ticket = Struct.new(:id, :record, :time, keyword_init: true)

  # 接收方对某栏位允许的种类与值。
  Requirement = Struct.new(:field, :type, :value, keyword_init: true) do
    def satisfied_by?(actual)
      actual.is_a?(type) && actual == value
    end

    def describe
      "#{type.name}(#{value.inspect})"
    end
  end

  # 批准的前置换算条目：按供方类型名 + 栏位选定，mapping 是已列原值到基本值的表。
  ConversionEntry = Struct.new(:id, :type_name, :field, :mapping, :cost, :index, keyword_init: true) do
    def applies?(object, object_field)
      object.class.name == type_name &&
        object_field == field &&
        mapping.key?(object)
    end
  end

  # 单票验收结论。
  TicketResult = Struct.new(:ticket_id, :status, :triple, :failures, :error, keyword_init: true) do
    def delivered?
      status == :delivered
    end
  end

  # 本机收字节的替身：FluentLogger 写入管道写端，验收时从读端取原始字节解包。
  class ByteWire
    attr_reader :logger

    def initialize(nanosecond_precision: false)
      @reader, @writer = IO.pipe
      @nanosecond_precision = nanosecond_precision
      @logger = Fluent::Logger::FluentLogger.new(
        nil,
        host: '127.0.0.1',
        port: 1,
        nanosecond_precision: nanosecond_precision,
        logger: ::Logger.new(StringIO.new)
      )
      # 构造时的 connect! 必然失败；直接把管道装成本机连接并清掉重连抑制。
      @logger.instance_variable_set(:@con, @writer)
      @logger.instance_variable_set(:@connect_error_history, [])
    end

    # 按票顺序发送，返回 { ticket_id => true/false }（false 即打包/发送失败）。
    def send_all(tickets, converted_records)
      posted = {}
      tickets.each do |ticket|
        tag = "intake.#{ticket.id}"
        record = converted_records.fetch(ticket.id)
        posted[ticket.id] =
          if ticket.time
            @logger.post_with_time(tag, record, ticket.time)
          else
            @logger.post(tag, record)
          end
      end
      posted
    ensure
      @writer.close
    end

    # 在实际解出三元组之后再按发送顺序对齐回票；结果缓存，可重复查询。
    def triples
      return @triples if defined?(@triples)
      @writer.close unless @writer.closed?
      factory = MessagePack::Factory.new
      if @nanosecond_precision
        factory.register_type(Fluent::Logger::EventTime::TYPE, Fluent::Logger::EventTime)
      end
      @triples = []
      factory.unpacker.feed(@reader.read).each { |triple| @triples << triple }
      @triples
    end
  end

  # 一次完整的本机收发 + 接收端验收。
  class WireAudit
    def initialize(tickets, requirements, nanosecond_precision: false)
      @tickets = tickets
      @requirements = requirements
      @nanosecond_precision = nanosecond_precision
    end

    def wire
      @wire ||= ByteWire.new(nanosecond_precision: @nanosecond_precision)
    end

    def run(selected_entries, permissions)
      converted = @tickets.each_with_object({}) do |ticket, out|
        out[ticket.id] = convert_record(ticket, selected_entries, permissions)
      end
      posted = wire.send_all(@tickets, converted)

      triples = wire.triples
      triple_by_id = {}
      @tickets.select { |t| posted[t.id] }.each_with_index do |ticket, idx|
        triple_by_id[ticket.id] = triples[idx]
      end

      @tickets.each_with_object({}) do |ticket, results|
        results[ticket.id] =
          if posted[ticket.id]
            triple = triple_by_id.fetch(ticket.id)
            failures = check_record(ticket.id, triple[2])
            TicketResult.new(
              ticket_id: ticket.id,
              status: failures.empty? ? :delivered : :type_mismatch,
              triple: triple,
              failures: failures
            )
          else
            TicketResult.new(
              ticket_id: ticket.id,
              status: :pack_failed,
              error: wire.logger.last_error
            )
          end
      end
    end

    private

    def convert_record(ticket, selected_entries, permissions)
      allowed = permissions.fetch(ticket.id, selected_entries.map(&:id))
      ticket.record.each_with_object({}) do |(field, object), out|
        entry = selected_entries.find do |candidate|
          allowed.include?(candidate.id) && candidate.applies?(object, field)
        end
        out[field] = entry ? entry.mapping.fetch(object) : object
      end
    end

    def check_record(ticket_id, actual_record)
      (@requirements[ticket_id] || []).each_with_object([]) do |requirement, failures|
        actual = actual_record[requirement.field]
        next if requirement.satisfied_by?(actual)
        failures << {
          field: requirement.field,
          expected: requirement.describe,
          actual_class: actual.class.name,
          actual_value: actual.inspect
        }
      end
    end
  end

  # 换算清单挑选器：枚举本批相关条目的全部组合，按本机实发实解结果排名，
  # 满足票数最多优先，其次费用最小，同价按清单登记先后。
  class IntakePlanner
    def initialize(tickets, requirements, catalog, permissions = nil)
      @tickets = tickets
      @requirements = requirements
      @catalog = catalog
      @permissions = permissions || {}
    end

    def plan(nanosecond_precision: false)
      candidates = applicable_entries
      ranked = subsets(candidates).map do |subset|
        next unless subset_allowed?(subset)
        audit = WireAudit.new(@tickets, @requirements, nanosecond_precision: nanosecond_precision)
        results = audit.run(subset, @permissions)
        satisfied = results.values.count(&:delivered?)
        rank = [-satisfied, subset.sum(&:cost), subset.map(&:index)]
        [rank, subset, results, audit]
      end.compact.min_by(&:first)

      _rank, subset, results, audit = ranked
      excluded = results.values.reject(&:delivered?)
      Plan.new(
        entries: subset,
        cost: subset.sum(&:cost),
        results: results,
        excluded: excluded,
        wire: audit.wire
      )
    end

    private

    def applicable_entries
      pairs = @tickets.flat_map do |ticket|
        ticket.record.map { |field, object| [object.class.name, field] }
      end.uniq
      @catalog.select { |entry| pairs.include?([entry.type_name, entry.field]) }
    end

    def subsets(entries)
      (0..entries.size).flat_map { |n| entries.combination(n).to_a }
    end

    # 某票关掉换算许可后，作用到该票的条目即不可选。
    def subset_allowed?(subset)
      @permissions.all? do |ticket_id, allowed_ids|
        ticket = @tickets.find { |t| t.id == ticket_id }
        subset.none? do |entry|
          ticket.record.any? { |field, object| entry.applies?(object, field) } &&
            !allowed_ids.include?(entry.id)
        end
      end
    end
  end

  Plan = Struct.new(:entries, :cost, :results, :excluded, :wire, keyword_init: true)

  RSpec.describe '采购入仓票本机验收' do
    def build_catalog
      # 登记先后：低价 Item 栏换算在前，高价 Grade 栏换算在后。
      [
        ConversionEntry.new(
          id: 'item-to-text',
          type_name: 'IntakeAcceptance::Item',
          field: 'item',
          mapping: { Item.new(7) => '007' },
          cost: 1,
          index: 0
        ),
        ConversionEntry.new(
          id: 'grade-to-string',
          type_name: 'IntakeAcceptance::Grade',
          field: 'grade',
          mapping: { Grade.new('G') => 'G' },
          cost: 2,
          index: 1
        )
      ]
    end

    def build_tickets
      [
        Ticket.new(id: 'T1', record: { 'item' => Item.new(7) }),
        Ticket.new(
          id: 'T2',
          record: { 'item' => Item.new(7), 'grade' => Grade.new('G') },
          time: Time.at(3, 7, :nsec)
        ),
        # BatchNote 无原生线格式且不在清单内：整票必走 JSON 兜底，
        # 兜底又被 NaN 卡死，打包失败，必被排除。
        Ticket.new(
          id: 'T3',
          record: {
            'grade' => Grade.new('G'),
            'note' => BatchNote.new('nano-not-allowed'),
            'nan' => Float::NAN
          }
        )
      ]
    end

    def build_requirements
      {
        'T1' => [Requirement.new(field: 'item', type: Integer, value: 7)],
        'T2' => [
          Requirement.new(field: 'item', type: Integer, value: 7),
          Requirement.new(field: 'grade', type: String, value: 'G')
        ]
      }
    end

    context '普通整数秒模式' do
      let(:plan) do
        IntakePlanner.new(build_tickets, build_requirements, build_catalog).plan
      end

      it '挑中高价 Grade 换算，保住同票原生整数，费用按条目只计一次' do
        expect(plan.entries.map(&:id)).to eq(['grade-to-string'])
        expect(plan.cost).to eq(2)
      end

      it '第一票按接收端实际字段收到整数 7，时间是普通整数秒' do
        triple = plan.results.fetch('T1').triple
        expect(triple[0]).to eq('intake.T1')
        expect(triple[1]).to be_a(Integer)
        expect(triple[2]['item']).to eq(7)
        expect(triple[2]['item']).to be_a(Integer)
      end

      it '第二票 Item 仍为整数 7、Grade 为文本 G' do
        record = plan.results.fetch('T2').triple[2]
        expect(record['item']).to eq(7)
        expect(record['item']).to be_a(Integer)
        expect(record['grade']).to eq('G')
        expect(record['grade']).to be_a(String)
      end

      it '第三票因打包失败被排除，没有任何字节解出三元组' do
        result = plan.results.fetch('T3')
        expect(result.status).to eq(:pack_failed)
        expect(result.triple).to be_nil
        expect(result.error).to be_a(JSON::GeneratorError)
        expect(plan.excluded.map(&:ticket_id)).to eq(['T3'])
      end

      it '低价 Item 换文本过不了第一票，也过不了第二票' do
        low_entry = build_catalog.first
        forced = WireAudit.new(build_tickets, build_requirements).run([low_entry], {})
        expect(forced.fetch('T1').status).to eq(:type_mismatch)
        expect(forced.fetch('T1').failures.first[:field]).to eq('item')
        expect(forced.fetch('T2').failures.map { |f| f[:field] }).to include('item')

        low_plan = IntakePlanner.new(build_tickets, build_requirements, [low_entry]).plan
        expect(low_plan.entries).to be_empty
        expect(low_plan.results.fetch('T1').status).to eq(:delivered)
      end

      it '普通发送走 FluentLogger#post 原入口，定时票走 post_with_time' do
        audit = WireAudit.new(build_tickets, build_requirements)
        logger = audit.wire.logger
        timed_calls = []
        allow(logger).to receive(:post).and_call_original
        allow(logger).to receive(:post_with_time).and_wrap_original do |original, *args|
          timed_calls << args
          original.call(*args)
        end
        audit.run(build_catalog.last(1), {})
        # 无时间票（含打包失败的 T3）都从原入口 post 进。
        expect(logger).to have_received(:post).with('intake.T1', anything).once
        expect(logger).to have_received(:post).with('intake.T3', anything).once
        # 定时票直接走 post_with_time，携带秒 3 纳秒 7 的 Time，全批仅此一次。
        direct = timed_calls.select do |tag, _record, time|
          tag == 'intake.T2' && time.to_i == 3 && time.nsec == 7
        end
        expect(direct.size).to eq(1)
        expect(audit.wire.triples.map { |triple| triple[0] })
          .to eq(['intake.T1', 'intake.T2'])
      end
    end

    context '纳秒精度模式回放' do
      let(:nano_plan) do
        IntakePlanner.new(build_tickets, build_requirements, build_catalog)
                    .plan(nanosecond_precision: true)
      end

      it '选表结果与费用不变' do
        expect(nano_plan.entries.map(&:id)).to eq(['grade-to-string'])
        expect(nano_plan.cost).to eq(2)
      end

      it '第二票 EventTime 核到秒 3、纳秒 7' do
        event_time = nano_plan.results.fetch('T2').triple[1]
        expect(event_time).to be_a(Fluent::Logger::EventTime)
        sec, nsec = event_time.to_msgpack_ext.unpack('NN')
        expect(sec).to eq(3)
        expect(nsec).to eq(7)
      end

      it '普通票的时间同样以 EventTime 解出，秒为整数' do
        event_time = nano_plan.results.fetch('T1').triple[1]
        expect(event_time).to be_a(Fluent::Logger::EventTime)
        sec, = event_time.to_msgpack_ext.unpack('NN')
        expect(sec).to be_a(Integer)
      end
    end

    context '关掉第二票的换算许可' do
      let(:locked_plan) do
        permissions = { 'T2' => [] }
        IntakePlanner.new(build_tickets, build_requirements, build_catalog, permissions).plan
      end

      it '无换算条目可选，第一票仍原生满足' do
        expect(locked_plan.entries).to be_empty
        expect(locked_plan.results.fetch('T1').status).to eq(:delivered)
        expect(locked_plan.results.fetch('T1').triple[2]['item']).to eq(7)
      end

      it '报出第二票 item 栏不能满足：期望整数 7，实际收到文本 "007"' do
        result = locked_plan.results.fetch('T2')
        expect(result.status).to eq(:type_mismatch)
        # 只报 item 栏；Grade 走整票 JSON 兜底后仍是文本 "G"，该栏照常满足。
        expect(result.failures.map { |f| f[:field] }).to eq(['item'])
        item_failure = result.failures.first
        expect(item_failure[:expected]).to eq('Integer(7)')
        expect(item_failure[:actual_class]).to eq('String')
        expect(item_failure[:actual_value]).to eq('"007"')
        expect(result.triple[2]['grade']).to eq('G')
        expect(locked_plan.excluded.map(&:ticket_id)).to match_array(%w[T2 T3])
      end
    end

    context '换算清单规则' do
      let(:tickets) do
        [Ticket.new(id: 'S1', record: { 'item' => Item.new(7) }),
         Ticket.new(id: 'S2', record: { 'item' => Item.new(7) })]
      end
      let(:requirements) do
        {
          'S1' => [Requirement.new(field: 'item', type: String, value: '007')],
          'S2' => [Requirement.new(field: 'item', type: String, value: '007')]
        }
      end

      it '清单没开便用原对象，按实际解出的整数判定类型不符' do
        plan = IntakePlanner.new(tickets, requirements, []).plan
        expect(plan.entries).to be_empty
        expect(plan.results.fetch('S1').status).to eq(:type_mismatch)
        expect(plan.results.fetch('S1').triple[2]['item']).to eq(7)
      end

      it '费用按选中条目计一次，不按两票重复计' do
        plan = IntakePlanner.new(tickets, requirements, build_catalog.first(1)).plan
        expect(plan.entries.map(&:id)).to eq(['item-to-text'])
        expect(plan.cost).to eq(1)
        expect(plan.results.fetch('S1').triple[2]['item']).to eq('007')
        expect(plan.results.fetch('S2').triple[2]['item']).to eq('007')
      end

      it '同价时按清单登记先后取先登记的条目' do
        mapping = { Item.new(7) => '007' }
        first = ConversionEntry.new(
          id: 'first-registered', type_name: 'IntakeAcceptance::Item', field: 'item',
          mapping: mapping, cost: 5, index: 0
        )
        second = ConversionEntry.new(
          id: 'second-registered', type_name: 'IntakeAcceptance::Item', field: 'item',
          mapping: mapping, cost: 5, index: 1
        )
        plan = IntakePlanner.new(tickets, requirements, [first, second]).plan
        expect(plan.entries.map(&:id)).to eq(['first-registered'])

        reordered = [
          ConversionEntry.new(id: 'first-registered', type_name: 'IntakeAcceptance::Item',
                              field: 'item', mapping: mapping, cost: 5, index: 1),
          ConversionEntry.new(id: 'second-registered', type_name: 'IntakeAcceptance::Item',
                              field: 'item', mapping: mapping, cost: 5, index: 0)
        ]
        swapped = IntakePlanner.new(tickets, requirements, reordered).plan
        expect(swapped.entries.map(&:id)).to eq(['second-registered'])
      end
    end

    context '接收端允许的值种类' do
      let(:mixed_ticket) do
        Ticket.new(
          id: 'M1',
          record: {
            'scalar' => 7,
            'flag' => true,
            'ratio' => 1.5,
            'empty' => nil,
            'list' => [1, 'a', 1.5, true, nil],
            'nested' => { 'k' => { 'x' => [2, 3] } }
          }
        )
      end

      let(:requirements) do
        [
          Requirement.new(field: 'scalar', type: Integer, value: 7),
          Requirement.new(field: 'flag', type: TrueClass, value: true),
          Requirement.new(field: 'ratio', type: Float, value: 1.5),
          Requirement.new(field: 'empty', type: NilClass, value: nil),
          Requirement.new(field: 'list', type: Array, value: [1, 'a', 1.5, true, nil]),
          Requirement.new(field: 'nested', type: Hash, value: { 'k' => { 'x' => [2, 3] } })
        ]
      end

      it '普通基本值、数组、字符串键 Hash 原生往返一致' do
        audit = WireAudit.new([mixed_ticket], { 'M1' => requirements })
        results = audit.run([], {})
        expect(results.fetch('M1').status).to eq(:delivered)
        expect(results.fetch('M1').triple[2]).to eq(mixed_ticket.record)
      end
    end
  end
end
