#
# Specifying fugit
#
# Merging natural language schedules into as few plain crons as possible.
#


group Fugit::Nat::Merge do

  group 'the shift example' do

    # 18:00 (1), 19:15 (2), 18:30 (3), 19:30 (4), and 18:30 again (5),
    # plus a separate Friday-only statement (6).

    SOURCES = {
      1 => 'every day at 18:00',
      2 => 'every day at 19:15',
      3 => 'every day at 18:30',
      4 => 'every day at 19:30',
      5 => 'every day at 18:30',
      6 => 'every friday at 18:00' }

    test 'emits two daily crons plus the Friday one' do

      r = Fugit::Nat.merge(SOURCES)

      assert r.class, Fugit::Nat::Merge::Result
      assert r.collect(&:to_cron_s), [
        '0,30 18 * * *',
        '15,30 19 * * *',
        '0 18 * * 5' ]
    end

    test 'uses explicit hour and minute lists only' do

      r = Fugit::Nat.merge(SOURCES)

      r.each do |c|
        assert c.seconds, [ 0 ]
        assert(c.minutes.all? { |m| m.is_a?(Integer) }, true)
        assert(c.hours.all? { |h| h.is_a?(Integer) }, true)
        assert(c.to_cron_s.split(' ')[0, 2].none? { |f| f.include?('*') }, true)
        assert(c.to_cron_s.split(' ')[0, 2].none? { |f| f.include?('/') }, true)
      end
    end

    test 'covers every input point exactly once' do

      r = Fugit::Nat.merge(SOURCES)

      daily = r.select { |c| c.weekdays.nil? }

      points = daily.collect(&:merge_points).flatten(1)

      assert points.sort, [
        [ 18, 0 ], [ 18, 30 ], [ 19, 15 ], [ 19, 30 ] ]
      assert points.length, points.uniq.length
    end

    test 'records every source id for a repeated point' do

      r = Fugit::Nat.merge(SOURCES)

      c = r.find { |cc| cc.to_cron_s == '0,30 18 * * *' }

      assert c.merge_point_sources, {
        [ 18, 0 ] => [ 1 ],
        [ 18, 30 ] => [ 3, 5 ] }
      assert c.merge_source_ids, [ 1, 3, 5 ]
      assert c.merge_sources[3], 'every day at 18:30'
      assert c.merge_sources[5], 'every day at 18:30'
    end

    test 'keeps a separate date condition in its own group' do

      r = Fugit::Nat.merge(SOURCES)

      friday = r.find { |c| c.weekdays }

      assert friday.to_cron_s, '0 18 * * 5'
      assert friday.merge_points, [ [ 18, 0 ] ]
      assert friday.merge_source_ids, [ 6 ]
    end

    test 'verifies through native parsing and a one day expansion' do

      r = Fugit::Nat.merge(SOURCES, verify: true)

      reports = r.verify

      reports.each do |report|
        assert report[:missing], []
        assert report[:duplicate], []
        assert report[:extra], []
      end

      assert reports.length, 2
    end

    test 'is stable when the sources are reordered' do

      reversed = SOURCES.to_a.reverse.to_h

      assert(
        Fugit::Nat.merge(reversed).collect(&:to_cron_s),
        Fugit::Nat.merge(SOURCES).collect(&:to_cron_s))
    end
  end

  group 'input shapes' do

    test 'accepts an array of strings' do

      r = Fugit::Nat.merge([
        'every day at 18:00', 'every day at 18:30' ])

      assert r.collect(&:to_cron_s), [ '0,30 18 * * *' ]
    end

    test 'numbers array sources from 1' do

      r = Fugit::Nat.merge([ 'every day at 18:00' ])

      assert r.first.merge_source_ids, [ 1 ]
    end

    test 'accepts custom ids' do

      r = Fugit::Nat.merge(
        [ 'every day at 18:00', 'every day at 18:30' ],
        ids: [ :a, :b ])

      assert r.first.merge_source_ids, [ :a, :b ]
    end

    test 'accepts a single string' do

      r = Fugit::Nat.merge('every day at 18:00 and 18:30')

      assert r.collect(&:to_cron_s), [ '0,30 18 * * *' ]
    end

    test 'accepts Fugit::Cron instances' do

      r = Fugit::Nat.merge(
        { 1 => Fugit::Cron.parse('0 18 * * *'),
          2 => 'every day at 18:30' })

      assert r.collect(&:to_cron_s), [ '0,30 18 * * *' ]
    end
  end

  group 'rejections' do

    test 'rejects seconds other than zero' do

      err = begin
        Fugit::Nat.do_merge([ 'every 15s' ])
      rescue Fugit::Nat::Merge::Error => e
        e
      end

      assert err.problems.first.reason,
        'seconds must be fixed to 0, got [0, 15, 30, 45]'
    end

    test 'rejects wildcard hours' do

      err = begin
        Fugit::Nat.do_merge([ 'every hour' ])
      rescue Fugit::Nat::Merge::Error => e
        e
      end

      assert_match err.problems.first.reason, /hours must be an explicit/
    end

    test 'rejects wildcard minutes' do

      err = begin
        Fugit::Nat.do_merge([ Fugit::Cron.parse('* 18 * * *') ])
      rescue Fugit::Nat::Merge::Error => e
        e
      end

      assert_match err.problems.first.reason, /minutes must be an explicit/
    end

    test 'explains unparseable input with the original text' do

      err = begin
        Fugit::Nat.do_merge([ 'nada' ])
      rescue Fugit::Nat::Merge::Error => e
        e
      end

      p = err.problems.first

      assert p.source, 'nada'
      assert p.source_id, 1
      assert_match p.reason, /could not parse/
    end


    test 'can collect problems instead of raising' do

      r = Fugit::Nat.merge(
        [ 'nada', 'every day at 18:00' ],
        on_error: :collect)

      assert r.collect(&:to_cron_s), [ '0 18 * * *' ]
      assert r.problems.length, 1
      assert r.problems.first.source, 'nada'
    end

    test 'do_merge always raises' do

      assert_error(
        lambda { Fugit::Nat.do_merge([ 'nada' ]) },
        Fugit::Nat::Merge::Error)
    end
  end

  group 'date conditions' do

    test 'does not merge different weekdays' do

      r = Fugit::Nat.merge([
        'every friday at 18:00',
        'every saturday at 18:00',
        'every friday at 18:30' ])

      assert r.collect(&:to_cron_s), [ '0,30 18 * * 5', '0 18 * * 6' ]
    end

    test 'does not merge different monthdays' do

      r = Fugit::Nat.merge([
        'every month on day 2 at 18:00',
        'every month on day 3 at 18:00' ])

      assert r.collect(&:to_cron_s), [ '0 18 2 * *', '0 18 3 * *' ]
    end

    test 'does not merge different months' do

      r = Fugit::Nat.merge(
        1 => Fugit::Cron.parse('0 18 * 1 *'),
        2 => Fugit::Cron.parse('0 18 * 2 *'))

      assert r.collect(&:to_cron_s), [ '0 18 * 1 *', '0 18 * 2 *' ]
    end

    test 'keeps timezones apart' do

      r = Fugit::Nat.merge([
        'every day at 23:30 UTC',
        'every day at 23:45 UTC',
        'every day at 23:30 Asia/Tokyo',
        'every day at 23:45 Asia/Tokyo' ])

      assert r.collect(&:to_cron_s).sort, [
        '30,45 23 * * * UTC',
        '30,45 23 * * * Asia/Tokyo' ].sort
    end
  end

  group 'minimality' do

    test 'beats grouping by hour' do

      # grouping by hour would give 18:00, 19:15, and 18:30/19:30

      r = Fugit::Nat.merge([
        'every day at 18:00',
        'every day at 19:15',
        'every day at 18:30',
        'every day at 19:30' ])

      assert r.length, 2
    end

    test 'does not add the 18:15 and 19:00 rectangles' do

      r = Fugit::Nat.merge([
        'every day at 18:00',
        'every day at 19:15',
        'every day at 18:30',
        'every day at 19:30' ])

      points = r.collect(&:merge_points).flatten(1)

      assert points.include?([ 18, 15 ]), false
      assert points.include?([ 19, 0 ]), false
    end

    test 'matches an exhaustive search on small point sets' do

      sets = [
        [ [ 18, 0 ], [ 18, 30 ], [ 19, 15 ], [ 19, 30 ] ],
        [ [ 0, 0 ], [ 0, 15 ], [ 1, 0 ], [ 1, 15 ], [ 2, 0 ] ],
        [ [ 5, 0 ], [ 5, 30 ], [ 6, 0 ], [ 7, 30 ] ],
        [ [ 9, 0 ], [ 9, 15 ], [ 9, 30 ], [ 10, 0 ], [ 10, 30 ] ] ]

      sets.each do |points|

        minimal = BRUTE_RECTS.call(points)
        found = Fugit::Nat::Merge::Partition.new(points).partition.length

        assert found, minimal
      end
    end

    BRUTE_RECTS = lambda do |points|

      hours = points.collect(&:first).uniq.sort
      minutes = points.collect(&:last).uniq.sort

      rects = []
      (1...(1 << hours.length)).each do |hb|
        hs = hours.each_index.select { |i| (hb >> i) & 1 == 1 }.collect { |i| hours[i] }
        (1...(1 << minutes.length)).each do |mb|
          ms = minutes.each_index.select { |i| (mb >> i) & 1 == 1 }.collect { |i| minutes[i] }
          hset = hs.product(ms)
          rects << hset if hset.all? { |pt| points.include?(pt) }
        end
      end

      memo = {}
      solve = lambda do |left|
        return 0 if left.empty?
        key = left.sort
        return memo[key] if memo[key]
        first = key.first
        best = key.length
        rects.each do |rect|
          next unless rect.include?(first)
          next unless rect.all? { |pt| key.include?(pt) }
          v = 1 + solve.call(key - rect)
          best = v if v < best
        end
        memo[key] = best
      end

      solve.call(points)
    end
  end

  group 'verification' do

    test 'reports no problem for valid merged crons' do

      r = Fugit::Nat.merge([
        'every day at 18:00', 'every day at 18:30' ], verify: true)

      report = r.verify.first

      assert report[:missing], []
      assert report[:duplicate], []
      assert report[:extra], []
    end

    test 'catches a broken final cron' do

      r = Fugit::Nat.merge([ 'every day at 18:00', 'every day at 18:30' ])

      broken = Fugit::Cron.parse('0 18 * * *')
      broken.extend(Fugit::Nat::Merge::Provenance)
      broken.instance_variable_set(:@merge_points, [ [ 18, 0 ], [ 18, 30 ] ])
      broken.instance_variable_set(:@merge_source_ids, [ 1, 2 ])
      broken.instance_variable_set(
        :@merge_group_key, r.first.merge_group_key)

      fake = Fugit::Nat::Merge::Result.new(
        [ broken ],
        problems: [],
        groups: r.groups)

      report = fake.verify.first

      assert report[:missing], [ [ 18, 30 ] ]
    end
  end
end

group Fugit do

  group '.parse_nat (merge)' do

    test 'does not change the regular parse_nat behaviour' do

      assert Fugit.parse_nat('every day at 18:00').class, Fugit::Cron
    end

    test 'supports merge: true' do

      r = Fugit.parse_nat(
        { 1 => 'every day at 18:00', 2 => 'every day at 18:30' },
        merge: true)

      assert r.collect(&:to_cron_s), [ '0,30 18 * * *' ]
    end
  end
end
