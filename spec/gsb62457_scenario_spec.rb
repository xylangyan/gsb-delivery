require 'rspec'

$LOAD_PATH.unshift(File.expand_path('../../lib', __FILE__))

require 'fluent-logger'

include Fluent::Logger

RSpec.describe 'GSB1109-PERSONAL-62457 shared TestLogger replay scenario' do
  def tags_of(queue)
    queue.map { |receipt| [receipt.tag, receipt.time] }
  end

  describe 'shared public queue with two local replayers' do
    let(:shared_queue) { [] }
    let(:replayer_l) { TestLogger.new(shared_queue) }
    let(:replayer_r) { TestLogger.new(shared_queue) }

    before do
      replayer_l.max = 2
      replayer_r.max = 3
    end

    it 'keeps original bytes, template reuse isolation and shared inner-array identity' do
      shared_inner_a = ['A']
      template_a = { 'nested' => 'A', :left => shared_inner_a, :right => shared_inner_a }
      replayer_l.post_with_time('A', template_a, 10)

      template_a['nested'] = 'B'
      shared_inner_b = ['B']
      template_b = { 'nested' => 'B', :left => shared_inner_b, :right => shared_inner_b }
      replayer_r.post_with_time('B', template_b, 20)

      expect(tags_of(shared_queue)).to eq([['A', 10], ['B', 20]])
      expect(shared_queue.first['nested']).to eq('A')
      expect(shared_queue.last['nested']).to eq('B')

      handed_a = replayer_l.tag_queue('A').first
      expect(handed_a[:left]).to equal(handed_a[:right])
      expect(handed_a[:left]).to eq(['A'])

      handed_a[:left][0] = 'TAMPERED'
      handed_a[:right].replace(['ALSO_TAMPERED'])
      handed_a['nested'] = 'TAMPERED_NESTED'

      fresh_from_l = replayer_l.tag_queue('A').first
      fresh_from_r = replayer_r.tag_queue('A').first
      [fresh_from_l, fresh_from_r].each do |fresh|
        expect(fresh['nested']).to eq('A')
        expect(fresh[:left]).to eq(['A'])
        expect(fresh[:left]).to equal(fresh[:right])
      end

      expect(shared_queue.first['nested']).to eq('A')
      expect(shared_queue.first[:left]).to eq(['A'])
      expect(shared_queue.first[:left]).to equal(shared_queue.first[:right])
    end

    it 'accepts frozen Hash templates' do
      frozen_template = { 'payload' => { 'nested' => 'FROZEN' }, :array => [1, 2] }.freeze
      expect { replayer_l.post_with_time('F', frozen_template, 30) }.not_to raise_error
      result = replayer_r.tag_queue('F').first
      expect(result['payload']['nested']).to eq('FROZEN')
      expect(result[:array]).to eq([1, 2])
    end

    it 'produces only B,C,D or D,C under parallel C/D sends with atomic trimming' do
      replayer_l.post_with_time('A', { :v => 'A' }, 10)
      replayer_l.post_with_time('B', { :v => 'B' }, 20)

      observed_states = []
      stop_watching = false
      watcher = Thread.new do
        while !stop_watching
          snapshot = shared_queue.dup
          observed_states << snapshot.map { |receipt| receipt.tag }
          Thread.pass
        end
      end

      thread_c = Thread.new { replayer_l.post_with_time('C', { :v => 'C' }, 30) }
      thread_d = Thread.new { replayer_r.post_with_time('D', { :v => 'D' }, 40) }
      [thread_c, thread_d].each(&:join)

      stop_watching = true
      watcher.join

      final_tags = shared_queue.map(&:tag)
      expect([['B', 'C', 'D'], ['D', 'C']]).to include(final_tags)

      legal_states = [
        %w[A B],
        %w[B C],
        %w[B C D],
        %w[A B D],
        %w[D C]
      ]
      observed_states.each do |state|
        expect(legal_states).to include(state)
      end
    end

    it('covers both race orderings deterministically and stresses many parallel rounds') do
      def ordered_round(order)
        queue = []
        l = TestLogger.new(queue)
        r = TestLogger.new(queue)
        l.max = 2
        r.max = 3
        l.post_with_time('A', { :round => 0 }, 10)
        l.post_with_time('B', { :round => 0 }, 20)
        if order == :c_first
          l.post_with_time('C', { :round => 0 }, 30)
          r.post_with_time('D', { :round => 0 }, 40)
        else
          r.post_with_time('D', { :round => 0 }, 40)
          l.post_with_time('C', { :round => 0 }, 30)
        end
        queue.map(&:tag)
      end

      expect(ordered_round(:c_first)).to eq(%w[B C D])
      expect(ordered_round(:d_first)).to eq(%w[D C])

      80.times do |round|
        queue = []
        l = TestLogger.new(queue)
        r = TestLogger.new(queue)
        l.max = 2
        r.max = 3
        l.post_with_time('A', { :round => round }, 10)
        l.post_with_time('B', { :round => round }, 20)

        barrier = Thread::Queue.new
        threads = [
          Thread.new { barrier.pop; l.post_with_time('C', { :round => round }, 30) },
          Thread.new { barrier.pop; r.post_with_time('D', { :round => round }, 40) }
        ]
        2.times { barrier << true }
        threads.each(&:join)

        expect([%w[B C D], %w[D C]]).to include(queue.map(&:tag))
      end
    end

    it 'handles a zero-capacity round on R and lets L receive afterwards' do
      replayer_l.post_with_time('A', { :v => 'A' }, 10)
      replayer_r.post_with_time('B', { :v => 'B' }, 20)
      replayer_l.post_with_time('C', { :v => 'C' }, 30)

      replayer_r.max = 0
      send_result = replayer_r.post_with_time('Z', { :v => 'Z' }, 99)
      expect(send_result).to eq(true)

      tags_after_zero = shared_queue.map(&:tag)
      expect(tags_after_zero).not_to include('A', 'B', 'C')
      expect(tags_after_zero).to eq(['Z'])

      replayer_r.max = 3

      expect(replayer_l.post_with_time('E', { :v => 'E' }, 100)).to eq(true)
      expect(shared_queue.map(&:tag)).to eq(%w[Z E])
      expect(replayer_l.queue.size).to eq(2)
    end
  end

  describe 'paginated replay windows with queryable cursors and shared archive' do
    let(:logger) { TestLogger.new([]) }

    before do
      logger.post_with_time('alpha', { 'body' => 'A', 'trace' => ['shared-a'] }, 10)
      logger.post_with_time('beta', { 'body' => 'B', 'trace' => ['shared-b'] }, 20)
    end

    it 'captures tags and times at open and ignores later trimmed same-tag/same-time versions' do
      window = logger.open_window
      expect(window.cursor).to eq(0)
      expect(window).to respond_to(:id)

      first_page = window.next_page
      expect(first_page.records.map { |r| [r.tag, r.time, r['body']] }).to eq([['alpha', 10, 'A']])
      expect(first_page.cursor).to eq(1)
      expect(first_page.has_more?).to eq(true)
      expect(window.expired?).to eq(false)
      expect(window.status).to eq(:active)
      expect(window.expires_at).to be_nil

      trimmer = TestLogger.new(logger.queue)
      trimmer.max = 1
      expect(trimmer.post_with_time('alpha', { 'body' => 'NEW-A' }, 10)).to eq(true)
      expect(logger.queue.map(&:tag)).to eq(['alpha'])

      second_page = window.next_page
      expect(second_page.records.map { |r| [r.tag, r.time, r['body']] }).to eq([['beta', 20, 'B']])
      expect(second_page.records.first['body']).to eq('B')

      expect(window.expired?).to eq(true)
      expect(window.completed?).to eq(true)
      expect(window.status).to eq(:completed)
      expect(window.expires_at).to be_a(Time)
    end

    it 'reopens the original window while the two page receipts are valid and rereads originals' do
      window = logger.open_window
      page_one = window.next_page
      page_two = window.next_page
      expect(page_one.records.first['body']).to eq('A')
      expect(page_two.records.first['body']).to eq('B')

      reopened = logger.reopen_window(window.id)
      expect(reopened).to equal(window)
      expect(reopened.records.map { |r| r['body'] }).to eq(['A', 'B'])

      rewound = reopened.rewind
      again_one = rewound.next_page
      again_two = rewound.next_page
      expect(again_one.records.first['body']).to eq('A')
      expect(again_two.records.first['body']).to eq('B')

      by_token = logger.reopen_window(window.id).page_from(page_one.token)
      expect(by_token.records.first['body']).to eq('A')
    end

    it 'only reports expiry after two-page delivery or explicit close' do
      window = logger.open_window(page_size: 1)
      expect(window.expired?).to eq(false)
      window.next_page
      expect(window.expired?).to eq(false)
      window.next_page
      expect(window.expired?).to eq(true)

      other = logger.open_window
      expect(other.expired?).to eq(false)
      other.close
      expect(other.closed?).to eq(true)
      expect(other.expired?).to eq(true)
      expect(other.status).to eq(:closed)
      expect(other.expires_at).to be_a(Time)
    end

    it 'supports an agreed two-page protocol with explicit page count' do
      window = logger.open_window(page_size: 1, pages: 2)
      first = window.next_page
      second = window.next_page
      expect(first.records.map { |r| r['body'] }).to eq(['A'])
      expect(second.records.map { |r| r['body'] }).to eq(['B'])
      expect(window.pages_delivered).to eq(2)
      expect(window.expired?).to eq(true)
    end

    it 'gives adjacent windows one shared archive body per occurrence plus distinct tails and independent cursors' do
      adjacent_logger = TestLogger.new([])
      3.times do |index|
        adjacent_logger.post_with_time('hist', { 'n' => index, 'blob' => "body-#{index}" }, index + 1)
      end

      window_l = adjacent_logger.open_window
      adjacent_logger.post_with_time('boundary', { 'n' => 'X', 'blob' => 'body-X' }, 4)
      window_r = adjacent_logger.open_window

      bodies_l = window_l.records.map { |r| r['blob'] }
      bodies_r = window_r.records.map { |r| r['blob'] }
      expect(bodies_l).to eq(%w[body-0 body-1 body-2])
      expect(bodies_r).to eq(%w[body-0 body-1 body-2 body-X])

      shared_ids_l = window_l.entries.map(&:id)
      shared_ids_r = window_r.entries.map(&:id)
      expect(shared_ids_l).to eq(shared_ids_r.first(3))
      shared_entries_l = window_l.entries
      shared_entries_r = window_r.entries
      shared_ids_l.each_with_index do |entry_id, index|
        expect(shared_entries_r[index]).to equal(adjacent_logger.archive.entry_for_id(entry_id))
      end

      expect(adjacent_logger.archive.size).to eq(4)
      expect(adjacent_logger.archive.entries.map(&:id).uniq.size).to eq(4)

      page_l = window_l.next_page
      page_r = window_r.next_page
      expect(window_l.cursor).to eq(1)
      expect(window_r.cursor).to eq(1)
      expect(page_l.records.first['blob']).to eq('body-0')
      expect(page_r.records.first['blob']).to eq('body-0')

      window_l.close
      expect(window_l.closed?).to eq(true)
      expect(window_r.active?).to eq(true)
      expect(window_r.records.last['blob']).to eq('body-X')

      adjacent_logger.post_with_time('after-close', { 'blob' => 'body-Y' }, 5)
      expect(window_r.records.map { |r| r['blob'] }).to eq(%w[body-0 body-1 body-2 body-X])
      expect(adjacent_logger.archive.size).to eq(5)
      expect(window_r.page_at(3).records.first['blob']).to eq('body-X')
    end

    it 'keeps the live queue as the official inbox with tag queries, occupancy and send order' do
      expect(logger.tag_queue('alpha').size).to eq(1)
      expect(logger.tag_queue('beta').size).to eq(1)
      expect(logger.tag_queue('missing').size).to eq(0)
      expect(logger.tags).to eq(%w[alpha beta])

      occupancy = logger.archive_occupancy
      expect(occupancy[:count]).to eq(2)
      expect(occupancy[:bytes]).to be > 0
      expect(logger.archive_size).to eq(2)
      expect(logger.archive_bytes).to eq(occupancy[:bytes])

      expect(logger.send_order).to eq([[1, 'alpha', 10], [2, 'beta', 20]])

      page = logger.open_window(page_size: 2).next_page
      expect(page.records.map(&:tag)).to eq(%w[alpha beta])
      expect(page.records.map(&:time)).to eq([10, 20])
      expect(page.token).to eq('1:0')
    end

    it 'works through the Replayer wrapper sharing a public logger queue' do
      public_logger = TestLogger.new([])
      replay_l = TestLogger::Replayer.new(public_logger, keep: 2)
      replay_r = TestLogger::Replayer.new(public_logger.queue, keep: 3)

      replay_l.post_with_time('A', { :v => 'A' }, 10)
      replay_l.post_with_time('B', { :v => 'B' }, 20)
      replay_l.post_with_time('C', { :v => 'C' }, 30)
      replay_r.post_with_time('D', { :v => 'D' }, 40)

      expect(public_logger.queue.map(&:tag)).to eq(%w[B C D])
      expect(replay_l.queue.map(&:tag)).to eq(%w[B C D])

      window = replay_r.open_window
      expect(window.records.map { |r| r.tag }).to eq(%w[B C D])
      expect(replay_r.archive.size).to eq(4)
      expect(Fluent::Logger::Replayer).to equal(TestLogger::Replayer)
      expect(Fluent::Logger::ReplayWindow).to equal(TestLogger::ReplayWindow)
    end
  end

  describe 'backward compatible TestLogger behavior' do
    it 'stores hashes with tag/time accessors and keeps max trimming' do
      logger = TestLogger.new
      logger.post('tag1', { :foo => :bar })
      logger.post('tag2', { :foo => :baz })

      expect(logger.queue.first).to eq({ :foo => :bar })
      expect(logger.queue.last).to eq({ :foo => :baz })
      expect(logger.queue.first.tag).to eq('tag1')
      expect(logger.queue.last.tag).to eq('tag2')
      expect(logger.tag_queue('tag1').size).to eq(1)
      expect(logger.tag_queue('tag2').size).to eq(1)
      expect(logger.tag_queue('tag3').size).to eq(0)

      capped = TestLogger.new
      capped.max = 2
      10.times { |i| capped.post(i.to_s, {}) }
      expect(capped.queue.size).to eq(2)
      expect(capped.queue.last.tag).to eq('9')
    end
  end
end
