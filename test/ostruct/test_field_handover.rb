# frozen_string_literal: true
require 'test/unit'
require 'ostruct'
require 'stringio'

# 报表接收类：自己定义了 grade 方法，与同名字段撞名，且与字段都返回“待验”。
class DepotRow < OpenStruct
  def grade
    "待验"
  end
end

class TC_FieldHandover < Test::Unit::TestCase
  FH = OpenStruct::FieldHandover

  # 标准构造会把字符串键折叠成符号；要保留同字异型原键，直接落内部表。
  def raw_row(klass, table)
    row = klass.allocate
    row.instance_variable_set(:@table, table)
    row
  end

  def capture_stdout
    original = $stdout
    $stdout = StringIO.new
    yield
    $stdout.string
  ensure
    $stdout = original
  end

  def build_batch
    OpenStruct.field_handover(receivers: [OpenStruct, DepotRow])
  end

  def build_rows
    depot = raw_row(DepotRow, "grade" => "字符串档", :grade => "待验", :category => nil)
    board_row = raw_row(OpenStruct, board: "看板")
    screen_row = raw_row(OpenStruct, screen: "屏幕")
    [depot, board_row, screen_row]
  end

  def publish_first(batch, *rows)
    batch.take(*rows).publish!(
      "grade"   => :grade_text,
      :grade    => :grade_mark,
      :category => :category,
      :board    => :display,
      :screen   => :display,
    )
  end

  def test_entry_point_and_shared_approved_name
    batch = build_batch
    depot, board_row, screen_row = build_rows
    release = publish_first(batch, depot, board_row, screen_row)

    assert_equal(1, release.number)
    assert_same(release, batch.current_release)
    # 同一原字段在所有接收类里共用一个批准名。
    assert_equal(:grade_mark, release.name_for(:grade))
    assert_equal([:board, :screen].sort, release.sources_for(:display).to_a.sort)
  end

  def test_same_spelling_string_and_symbol_keys_are_distinct_sources
    batch = build_batch
    depot, = build_rows
    publish_first(batch, depot)

    # 同字异型原键在内部表里共存。
    assert(depot.send(:table!).key?("grade"))
    assert(depot.send(:table!).key?(:grade))

    # 下标读口会把字符串折叠成符号，无法区分。
    assert_equal("待验", depot["grade"])
    assert_equal("待验", depot[:grade])

    # 交接入口不折叠，能精确取回各自的原字段。
    assert_equal("字符串档", batch.read(depot, :grade_text))
    assert_equal("待验", batch.read(depot, :grade_mark))
    text_point = batch.read_points.find { |point| point[:name] == :grade_text }
    mark_point = batch.read_points.find { |point| point[:name] == :grade_mark }
    assert_equal("grade", text_point[:source])
    assert_equal(:grade, mark_point[:source])

    # 旧读口同样区分两型，且不经过批准名。
    assert_equal("字符串档", batch.legacy_read(depot, "grade"))
    assert_equal("待验", batch.legacy_read(depot, :grade))
    assert_equal(:legacy, batch.read_points.last[:kind])
  end

  def test_nil_value_still_occupies_a_slot
    batch = build_batch
    depot, = build_rows
    publish_first(batch, depot)

    assert(depot.send(:table!).key?(:category))
    assert_nil(batch.read(depot, :category))
    point = batch.read_points.find { |point| point[:name] == :category }
    assert_not_nil(point)
    assert_equal(:category, point[:source])
    # 缺失字段返回 nil，但读口同样占位置。
    assert_nil(batch.read(depot, :absent))
    assert_equal(nil, batch.read_points.last[:source])
  end

  def test_grade_method_call_is_distinguished_from_field
    batch = build_batch
    depot, = build_rows
    publish_first(batch, depot)

    # 直接调用属性走到报表类自己的方法，属主是 DepotRow。
    assert_equal("待验", depot.grade)
    assert_equal(DepotRow, depot.method(:grade).owner)

    # 方法与符号字段显示值一致，但交接入口取回的是字段而非方法。
    assert_equal("待验", batch.read(depot, :grade_mark))
    point = batch.read_points.find { |point| point[:name] == :grade_mark }
    assert_equal(:grade, point[:source])

    # 同名批准名被受保护 Ruby 方法挡住。
    blockage = batch.blockage_for(:grade, sources: [:grade])
    assert(blockage.blocked?)
    assert_equal(DepotRow, blockage.methods[DepotRow])
    assert_include(blockage.reasons, [:method, DepotRow, DepotRow])
  end

  def test_disjoint_sources_share_display_name_without_invoking_method
    batch = build_batch
    _depot, board_row, screen_row = build_rows
    output = capture_stdout do
      publish_first(batch, board_row, screen_row)
    end
    assert_equal("", output)

    # 两个原字段出现在互不相交的实例上，可共用 display。
    assert_equal("看板", batch.read(board_row, :display))
    assert_equal("屏幕", batch.read(screen_row, :display))

    blockage = batch.blockage_for(:display)
    refute(blockage.blocked?)
    assert(blockage.side_effect) # Kernel#display 有副作用，仅警示不阻断。
    # 整个核验过程没有真正调用 display 往标准输出写东西。
    assert_equal("", capture_stdout { batch.blockage_for(:display) })
  end

  def test_new_row_intersects_shared_name_and_requires_joint_adjustment
    batch = build_batch
    _depot, board_row, screen_row = build_rows
    publish_first(batch, board_row, screen_row)
    batch.read(board_row, :display)
    batch.read(board_row, :display)
    batch.read(screen_row, :display)
    batch.legacy_read(board_row, :board) # 旧读口不参与费用。

    joined = raw_row(OpenStruct, board: "看板C", screen: "屏幕C")
    batch.take(joined)

    # 单独看各张表仍能取到值。
    assert_equal("看板C", joined.send(:table!)[:board])
    assert_equal("屏幕C", joined.send(:table!)[:screen])

    # 整批层面，共用名现在与两个原字段相交而冲突。
    blockage = batch.blockage_for(:display)
    assert(blockage.blocked?)
    assert_equal([:board, :screen].sort, blockage.sources.to_a.sort)

    # 原样重发会被拒，且不留下中间版本，旧版照常可读。
    assert_raise(FH::Error) do
      batch.republish!(board: :display, screen: :display)
    end
    assert_equal(1, batch.releases.size)
    assert_equal("看板", batch.read(board_row, :display, release: 1))
  end

  def test_replan_picks_minimum_cost_and_reports_blockers
    batch = build_batch
    _depot, board_row, screen_row = build_rows
    publish_first(batch, board_row, screen_row)
    batch.read(board_row, :display)
    batch.read(board_row, :display) # board 两个历史读口
    batch.read(screen_row, :display) # screen 一个历史读口

    joined = raw_row(OpenStruct, board: "看板C", screen: "屏幕C")
    batch.take(joined)

    plan = batch.replan(
      board: [:board_label, :display],
      screen: [:screen_label, :display],
    )

    assert_equal(2, plan[:selections][:board][:cost])
    assert_equal(1, plan[:selections][:screen][:cost])
    assert_equal(:board_label, plan[:selections][:board][:name])
    assert_equal(:screen_label, plan[:selections][:screen][:name])
    # 旧下标读口不计入费用。
    assert_equal(0, batch.rename_cost(:never_approved))

    blocked_names = plan[:blocked].map { |entry| entry[:name] }.uniq.sort
    assert_equal([:display], blocked_names)
    display_blockage = plan[:blocked].first[:blockage]
    assert_include(display_blockage.reasons, [:source, :board])
    assert_include(display_blockage.reasons, [:side_effect])

    # 计划产出的映射可直接原子重发。
    release = batch.republish!(plan[:mapping])
    assert_equal(2, release.number)
    assert_equal("看板C", batch.read(joined, :board_label))
    assert_equal("屏幕C", batch.read(joined, :screen_label))
  end

  def test_equal_cost_follows_approval_order
    batch = OpenStruct.field_handover(receivers: [OpenStruct])
    first = OpenStruct.new(first: 1)
    second = OpenStruct.new(second: 2)
    batch.take(first, second).publish!(first: :a, second: :b)

    plan = batch.replan(first: [:a2, :a3], second: [:b2, :b3])
    # 两者费用同为 0，按批准先后 first 在前。
    assert_equal([:first, :second], plan[:selections].keys)
    assert_equal(0, batch.approval_rank(:first))
    assert_equal(1, batch.approval_rank(:second))
  end

  def test_republish_keeps_old_version_readable
    batch = build_batch
    _depot, board_row, screen_row = build_rows
    publish_first(batch, board_row, screen_row)

    joined = raw_row(OpenStruct, board: "看板C", screen: "屏幕C")
    batch.take(joined)
    plan = batch.replan(board: [:board_label], screen: [:screen_label])
    batch.republish!(plan[:mapping])

    assert_equal(2, batch.releases.size)
    # 新版入口按新版本取新别名。
    assert_equal("看板C", batch.read(joined, :board_label))
    # 旧版本快照仍能按旧批准名取回原字段。
    assert_equal("看板", batch.read(board_row, :display, release: 1))
    assert_raise(FH::Error) { batch.read(board_row, :display, release: 99) }
  end

  def test_legacy_read_points_survive_rename
    batch = build_batch
    _depot, board_row, = build_rows
    publish_first(batch, board_row)
    batch.legacy_read(board_row, :board)

    batch.republish!(board: :board_label)
    assert_equal("看板", batch.legacy_read(board_row, :board))
    legacy = batch.read_points.select { |point| point[:kind] == :legacy }
    assert(legacy.all? { |point| point[:source] == :board })
  end

  def test_invalid_publish_leaves_no_release
    klass = Class.new(OpenStruct) { def grade; "待验"; end }
    batch = OpenStruct.field_handover(receivers: [klass])
    row = raw_row(klass, grade: "待验")
    batch.take(row)

    assert_raise(FH::Error) { batch.publish!(grade: :grade) }
    assert_equal([], batch.releases)
    assert_nil(batch.current_release)
    assert_raise(FH::Error) { batch.republish!(grade: :other) }
  end

  def test_release_snapshots_are_frozen
    batch = build_batch
    depot, = build_rows
    release = publish_first(batch, depot)

    assert(release.frozen?)
    assert_raise(FrozenError) { release.source_to_name[:x] = 1 }
    assert_raise(FrozenError) { release.sources_for(:display) << :x }
  end

  def test_rejects_unknown_receiver_and_non_ostruct_row
    assert_raise(FH::Error) do
      OpenStruct.field_handover(receivers: [String])
    end
    batch = OpenStruct.field_handover(receivers: [OpenStruct])
    assert_raise(FH::Error) { batch.take(Object.new) }
  end

  def test_method_added_after_release_is_detected
    klass = Class.new(OpenStruct)
    batch = OpenStruct.field_handover(receivers: [klass])
    row = raw_row(klass, flow: 1)
    batch.take(row).publish!(flow: :flow)

    # 发布之后，接收类才新增一个同名报表方法。
    klass.class_eval do
      def flow
        :method_flow
      end
    end

    blockage = batch.blockage_for(:flow, sources: [:flow])
    assert(blockage.blocked?)
    assert_equal(klass, blockage.methods[klass])
    assert_raise(FH::Error) { batch.republish!(flow: :flow) }
    # 旧版仍然保留且可读。
    assert_equal(1, batch.releases.size)
    assert_equal(1, batch.read(row, :flow, release: 1))
  end

  def test_replan_raises_when_every_candidate_blocked
    batch = build_batch
    _depot, board_row, screen_row = build_rows
    publish_first(batch, board_row, screen_row)
    joined = raw_row(OpenStruct, board: "看板C", screen: "屏幕C")
    batch.take(joined)

    # display 因原字段相交且有副作用而不可行，且没有别的候选。
    assert_raise(FH::Error) do
      batch.replan(board: [:display], screen: [:display])
    end
  end
end
