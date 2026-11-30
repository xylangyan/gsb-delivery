# frozen_string_literal: true
require 'test/unit'
require 'pstore'
require 'tmpdir'
require 'pathname'
require 'fileutils'

class PStoreTest < Test::Unit::TestCase
  def setup
    @pstore_file = File.join(Dir.tmpdir, "pstore.tmp.#{Process.pid}")
    @pstore = PStore.new(@pstore_file)
  end

  def teardown
    File.unlink(@pstore_file) rescue nil
  end

  def test_opening_new_file_in_readonly_mode_should_result_in_empty_values
    @pstore.transaction(true) do
      assert_nil @pstore[:foo]
      assert_nil @pstore[:bar]
    end
  end

  def test_opening_new_file_in_readwrite_mode_should_result_in_empty_values
    @pstore.transaction do
      assert_nil @pstore[:foo]
      assert_nil @pstore[:bar]
    end
  end

  def test_data_should_be_loaded_correctly_when_in_readonly_mode
    @pstore.transaction do
      @pstore[:foo] = "bar"
    end
    @pstore.transaction(true) do
      assert_equal "bar", @pstore[:foo]
    end
  end

  def test_data_should_be_loaded_correctly_when_in_readwrite_mode
    @pstore.transaction do
      @pstore[:foo] = "bar"
    end
    @pstore.transaction do
      assert_equal "bar", @pstore[:foo]
    end
  end

  def test_changes_after_commit_are_discarded
    @pstore.transaction do
      @pstore[:foo] = "bar"
      @pstore.commit
      @pstore[:foo] = "baz"
    end
    @pstore.transaction(true) do
      assert_equal "bar", @pstore[:foo]
    end
  end

  def test_changes_are_not_written_on_abort
    @pstore.transaction do
      @pstore[:foo] = "bar"
      @pstore.abort
    end
    @pstore.transaction(true) do
      assert_nil @pstore[:foo]
    end
  end

  def test_data_should_be_stored_correctly_when_in_ultra_safe_mode
    @pstore.ultra_safe = true
    @pstore.transaction do
      @pstore[:foo] = "bar"
    end
    @pstore.transaction(true) do
      assert_equal "bar", @pstore[:foo]
    end
  end

  def test_ultra_safe_mode_preserves_file_mode
    omit("ultra_safe mode is not supported on Windows") if Gem.win_platform?

    @pstore.transaction { |store| store[:foo] = "bar" }
    File.chmod(0o600, @pstore_file)
    @pstore.ultra_safe = true

    original_umask = File.umask(0o000)
    @pstore.transaction { |store| store[:foo] = "baz" }

    assert_equal 0o600, File.stat(@pstore_file).mode & 0o7777
  ensure
    File.umask(original_umask) if original_umask
  end

  def test_writing_inside_readonly_transaction_raises_error
    assert_raise(PStore::Error) do
      @pstore.transaction(true) do
        @pstore[:foo] = "bar"
      end
    end
  end

  def test_thread_safe
    q1 = Thread::Queue.new
    assert_raise(PStore::Error) do
      th = Thread.new do
        @pstore.transaction do
          @pstore[:foo] = "bar"
          q1.push true
          sleep
        end
      end
      begin
        q1.pop
        @pstore.transaction {}
      ensure
        th.kill
        th.join
      end
    end
    q2 = Thread::Queue.new
    begin
      pstore = PStore.new(second_file, true)
      cur = Thread.current
      th = Thread.new do
        pstore.transaction do
          pstore[:foo] = "bar"
          q1.push true
          q2.pop
          # wait for cur to enter a transaction
          sleep 0.1 until cur.stop?
        end
      end
      begin
        q1.pop
        q2.push true
        assert_equal("bar", pstore.transaction { pstore[:foo] })
      ensure
        th.join
      end
    end
  ensure
    File.unlink(second_file) rescue nil
  end

  def test_thread_safe_argument
    assert_equal false, PStore.new(@pstore_file).instance_variable_get(:@thread_safe)
    assert_equal true, PStore.new(@pstore_file, true).instance_variable_get(:@thread_safe)
    assert_equal true, PStore.new(@pstore_file, thread_safe: true).instance_variable_get(:@thread_safe)
    assert_equal false, PStore.new(@pstore_file, true, thread_safe: false).instance_variable_get(:@thread_safe)
  end

  def test_ultra_safe_argument
    assert_equal false, PStore.new(@pstore_file).ultra_safe
    assert_equal true, PStore.new(@pstore_file, ultra_safe: true).ultra_safe
    assert_equal false, PStore.new(@pstore_file, ultra_safe: false).ultra_safe
  end

  def test_follows_symlink_by_default
    Dir.mktmpdir do |dir|
      target = File.join(dir, "target")
      link = File.join(dir, "link")
      PStore.new(target).transaction { |store| store[:key] = "value" }
      File.symlink(target, link)

      assert_equal "value", PStore.new(link).transaction(true) { |store| store[:key] }
    end
  end

  def test_does_not_follow_symlink_when_disabled
    omit("O_NOFOLLOW is not supported") unless nofollow_supported?

    Dir.mktmpdir do |dir|
      target = File.join(dir, "target")
      link = File.join(dir, "link")
      File.write(target, "")
      File.symlink(target, link)

      assert_raise(Errno::ELOOP) do
        PStore.new(link, follow_symlink: false).transaction {}
      end
      assert_empty File.read(target)
    end
  end

  def test_nested_transaction_raises_error
    assert_raise(PStore::Error) do
      @pstore.transaction { @pstore.transaction { } }
    end
    pstore = PStore.new(second_file, true)
    assert_raise(PStore::Error) do
      pstore.transaction { pstore.transaction { } }
    end
  ensure
    File.unlink(second_file) rescue nil
  end

  # Test that PStore's file operations do not blow up when default encodings are set
  def test_pstore_files_are_accessed_as_binary_files
    bug5311 = '[ruby-core:39503]'
    n = 128
    top_dir = File.expand_path('../lib', __dir__)
    assert_in_out_err(["-Eutf-8:utf-8", "-I#{top_dir}", "-rpstore", "-", @pstore_file], <<-SRC, [bug5311], [], bug5311, timeout: 30)
      @pstore = PStore.new(ARGV[0])
      (1..#{n}).each do |i|
        @pstore.transaction {@pstore["Key\#{i}"] = "value \#{i}"}
      end
      @pstore.transaction {@pstore["Bug5311"] = '#{bug5311}'}
      puts @pstore.transaction {@pstore["Bug5311"]}
    SRC
    assert_equal(bug5311, @pstore.transaction {@pstore["Bug5311"]}, bug5311)
  end

  def test_key_p
    [:key?, :root?].each do |method|
      clear_store
      @pstore.transaction do
        @pstore[:foo] = 0
        assert_equal(true, @pstore.send(method, :foo))
        assert_equal(false, @pstore.send(method, :bar))
      end
    end
  end

  def test_keys
    [:keys, :roots].each do |method|
      clear_store
      @pstore.transaction do
        assert_equal([], @pstore.send(method))
      end
      @pstore.transaction do
        @pstore[:foo] = 0
        assert_equal([:foo], @pstore.send(method))
      end
    end
  end

  def clear_store
    @pstore.transaction do
      @pstore.keys.each do |key|
        @pstore.delete(key)
      end
    end
  end

  def nofollow_supported?
    return false unless IO.const_defined?(:NOFOLLOW)

    Dir.mktmpdir do |dir|
      target = File.join(dir, "target")
      link = File.join(dir, "link")
      File.write(target, "")
      File.symlink(target, link)
      File.open(link, IO::RDONLY|IO::NOFOLLOW).close
    end
    false
  rescue Errno::ELOOP
    true
  rescue NotImplementedError, SystemCallError
    false
  end

  def second_file
    File.join(Dir.tmpdir, "pstore.tmp2.#{Process.pid}")
  end

  def test_truncated_read_only_store_is_not_empty
    @pstore.transaction { @pstore[:foo] = "bar" }
    data = File.binread(@pstore_file)
    File.binwrite(@pstore_file, data.byteslice(0, data.bytesize - 1))

    assert_raise(EOFError) { @pstore.transaction(true) { @pstore[:foo] } }
  end

  def test_store_operations_require_transaction_owner
    ready = Thread::Queue.new
    release = Thread::Queue.new
    owner = Thread.new do
      @pstore.transaction do
        @pstore[:foo] = "bar"
        ready << true
        release.pop
      end
    end

    ready.pop
    assert_raise(PStore::Error) { @pstore[:foo] }
    assert_raise(PStore::Error) { @pstore[:foo] = "other" }
  ensure
    release << true if release
    owner.join if owner
  end

  def test_commit_targets_the_owning_store
    inner = PStore.new(second_file)
    @pstore.transaction do
      @pstore[:outer] = true
      inner.transaction do
        inner[:inner] = true
        @pstore.commit
        flunk("outer commit should exit its own transaction")
      end
      flunk("outer commit should exit its own transaction")
    end

    assert_equal(true, @pstore.transaction(true) { @pstore[:outer] })
    assert_nil(inner.transaction(true) { inner[:inner] })
  ensure
    File.unlink(second_file) rescue nil
  end

  def test_fetch_compares_missing_default_by_identity
    default = Object.new
    def default.==(_other)
      true
    end

    assert_same(default, @pstore.transaction(true) { @pstore.fetch(:missing, default) })
  end

  def test_lock_retries_when_atomic_save_replaces_file
    fake_file = Struct.new(:closed) do
      def flock(_mode)
        true
      end

      def close
        self.closed = true
      end
    end
    first = fake_file.new(false)
    second = fake_file.new(false)
    files = [first, second]
    original_new = File.method(:new)
    original_identical = File.method(:identical?)
    EnvUtil.suppress_warning do
      File.define_singleton_method(:new) { |*_args, **_kwargs| files.shift }
      File.define_singleton_method(:identical?) { |file, _path| file.equal?(second) }
    end

    result = @pstore.send(:open_and_lock_file, @pstore_file, false)

    assert_same(second, result)
    assert_equal(true, first.closed)
    assert_equal(false, second.closed)
  ensure
    result.close if result && !result.closed
    EnvUtil.suppress_warning do
      File.define_singleton_method(:new, original_new) if original_new
      File.define_singleton_method(:identical?, original_identical) if original_identical
    end
  end

  def test_interrupted_atomic_save_removes_temporary_file
    return if /mswin|mingw|bccwin|wince/ =~ RUBY_PLATFORM

    @pstore.transaction { @pstore[:foo] = "old" }
    @pstore.ultra_safe = true
    original_new = File.method(:new)
    store_path = @pstore_file
    EnvUtil.suppress_warning do
      File.define_singleton_method(:new) do |path, **options|
        file = original_new.call(path, **options)
        if path.start_with?("#{store_path}.tmp.")
          file.define_singleton_method(:write) { |_data| raise Interrupt }
        end
        file
      end
    end

    assert_raise(Interrupt) { @pstore.transaction { @pstore[:foo] = "new" } }
    assert_equal([], Dir.glob("#{@pstore_file}.tmp.*"))
    assert_equal("old", @pstore.transaction(true) { @pstore[:foo] })
  ensure
    EnvUtil.suppress_warning do
      File.define_singleton_method(:new, original_new) if original_new
    end
    Dir.glob("#{@pstore_file}.tmp.*").each { |path| File.unlink(path) rescue nil }
  end

  def test_path_like_filename_is_normalized
    store = PStore.new(Pathname(@pstore_file))
    store.ultra_safe = true
    store.transaction { store[:foo] = "bar" }

    assert_instance_of(String, store.path)
    assert_equal(@pstore_file, store.path)
    assert_equal("bar", store.transaction(true) { store[:foo] })
  end

  LONG_SYMBOL = ("offline_inventory_batch_marker_" + "z" * 32).to_sym

  def inventory_base_entries
    {
      ledger_meta: {created: "2026-12-01", station: "HQ"},
      next_id: 100,
    }
  end

  def inventory_deliveries
    [
      {score: 5, entries: {
        slip_alpha_items: [LONG_SYMBOL, "alpha", 1],
        slip_alpha_meta: {station: "east", seq: 1},
      }},
      {score: 5, entries: {
        slip_beta_items: [LONG_SYMBOL, "beta", 2],
        slip_beta_meta: {station: "west", seq: 2},
      }},
      {score: 9, entries: {slip_note: "n" * 60}},
    ]
  end

  def populate_store(path, entries)
    PStore.new(path).transaction do |store|
      entries.each { |key, value| store[key] = value }
    end
  end

  # Receive +picked+ deliveries onto a fresh copy of +snapshot+ using an
  # ordinary transaction, and return the actual file size produced.
  def measured_size(snapshot, deliveries, picked, dir, name)
    copy = File.join(dir, "#{name}.pstore")
    FileUtils.cp(snapshot, copy)
    PStore.new(copy).transaction do |store|
      picked.each do |index|
        deliveries[index][:entries].each { |key, value| store[key] = value }
      end
    end
    File.size(copy)
  end

  # Enumerate every delivery combination on local copies of the initial
  # store and derive the expected receipt purely from observed file sizes.
  def brute_force_expected_receipt(snapshot, deliveries, byte_limit, dir)
    best = nil
    (1 << deliveries.size).times do |mask|
      picked = []
      deliveries.each_index do |index|
        picked << index if mask.anybits?(1 << index)
      end
      bytes = measured_size(snapshot, deliveries, picked, dir, "combo_#{mask}")
      next if bytes > byte_limit
      score = picked.sum { |index| deliveries[index][:score] }
      if best.nil? || score > best[:score] ||
         (score == best[:score] && (picked <=> best[:picked]) < 0)
        best = {score: score, picked: picked, bytes: bytes}
      end
    end
    {selected: best[:picked], bytes: best[:bytes]}
  end

  # Read the store back through a fresh PStore and check that the original
  # root keys and the received deliveries are all there as-is.
  def assert_received_data(path, base_entries, deliveries, picked)
    store = PStore.new(path)
    store.transaction(true) do
      base_entries.each { |key, value| assert_equal(value, store[key]) }
      picked.each do |index|
        deliveries[index][:entries].each do |key, value|
          assert_equal(value, store[key])
        end
      end
    end
  end

  def test_receive_deliveries_picks_highest_scoring_combination_within_byte_limit
    base_entries = inventory_base_entries
    deliveries = inventory_deliveries
    populate_store(@pstore_file, base_entries)

    Dir.mktmpdir do |dir|
      snapshot = File.join(dir, "initial.pstore")
      FileUtils.cp(@pstore_file, snapshot)

      # The hard limit is the actual PStore length generated by receiving
      # the first two slips (which share one long symbol).
      byte_limit = measured_size(snapshot, deliveries, [0, 1], dir, "limit")

      # The independent text slip fits alone, but not with any small slip.
      assert_operator(measured_size(snapshot, deliveries, [2], dir, "t"), :<=, byte_limit)
      assert_operator(measured_size(snapshot, deliveries, [0, 2], dir, "at"), :>, byte_limit)
      assert_operator(measured_size(snapshot, deliveries, [1, 2], dir, "bt"), :>, byte_limit)

      receipt = @pstore.receive_deliveries(byte_limit, deliveries)

      expected = brute_force_expected_receipt(snapshot, deliveries, byte_limit, dir)
      assert_equal([0, 1], expected[:selected])
      assert_equal(expected, receipt)
      assert_equal(byte_limit, receipt[:bytes])
      assert_equal(byte_limit, File.size(@pstore_file))
      assert_received_data(@pstore_file, base_entries, deliveries, [0, 1])
    end
  end

  def test_receive_deliveries_with_smaller_budget
    base_entries = inventory_base_entries
    deliveries = inventory_deliveries
    populate_store(@pstore_file, base_entries)

    Dir.mktmpdir do |dir|
      snapshot = File.join(dir, "initial.pstore")
      FileUtils.cp(@pstore_file, snapshot)

      # A smaller budget that only the independent text slip fits into.
      byte_limit = measured_size(snapshot, deliveries, [2], dir, "budget")

      receipt = @pstore.receive_deliveries(byte_limit, deliveries)

      expected = brute_force_expected_receipt(snapshot, deliveries, byte_limit, dir)
      assert_equal([2], expected[:selected])
      assert_equal(expected, receipt)
      assert_equal(receipt[:bytes], File.size(@pstore_file))
      assert_received_data(@pstore_file, base_entries, deliveries, [2])
    end
  end

  def test_receive_deliveries_when_store_already_contains_the_shared_symbol
    base_entries = inventory_base_entries.merge(
      seed_items: [LONG_SYMBOL, "seed", 0]
    )
    deliveries = inventory_deliveries
    populate_store(@pstore_file, base_entries)

    Dir.mktmpdir do |dir|
      snapshot = File.join(dir, "initial.pstore")
      FileUtils.cp(@pstore_file, snapshot)

      # The same hard limit as a ledger that did not already contain the
      # shared long symbol.
      plain = File.join(dir, "plain.pstore")
      populate_store(plain, inventory_base_entries)
      byte_limit = measured_size(plain, deliveries, [0, 1], dir, "limit")

      receipt = @pstore.receive_deliveries(byte_limit, deliveries)

      expected = brute_force_expected_receipt(snapshot, deliveries, byte_limit, dir)
      assert_equal([2], expected[:selected])
      assert_equal(expected, receipt)
      assert_equal(receipt[:bytes], File.size(@pstore_file))
      assert_received_data(@pstore_file, base_entries, deliveries, [2])
    end
  end

  def test_receive_deliveries_breaks_ties_by_earlier_delivery_number
    base_entries = inventory_base_entries
    deliveries = [
      {score: 5, entries: {slip_one: "x" * 40}},
      {score: 5, entries: {slip_two: "y" * 40}},
    ]
    populate_store(@pstore_file, base_entries)

    Dir.mktmpdir do |dir|
      snapshot = File.join(dir, "initial.pstore")
      FileUtils.cp(@pstore_file, snapshot)

      byte_limit = measured_size(snapshot, deliveries, [0], dir, "limit")
      assert_equal(byte_limit, measured_size(snapshot, deliveries, [1], dir, "other"))
      assert_operator(measured_size(snapshot, deliveries, [0, 1], dir, "both"), :>, byte_limit)

      receipt = @pstore.receive_deliveries(byte_limit, deliveries)

      assert_equal({selected: [0], bytes: byte_limit}, receipt)
      assert_equal(byte_limit, File.size(@pstore_file))
      assert_received_data(@pstore_file, base_entries, deliveries, [0])
    end
  end

  def test_receive_deliveries_issues_no_receipt_when_store_already_exceeds_limit
    populate_store(@pstore_file, inventory_base_entries)
    before = File.binread(@pstore_file)

    receipt = @pstore.receive_deliveries(File.size(@pstore_file) - 1, inventory_deliveries)

    assert_nil(receipt)
    assert_equal(before, File.binread(@pstore_file))
  end

  def test_receive_deliveries_issues_no_receipt_when_write_fails
    return if /mswin|mingw|bccwin|wince/ =~ RUBY_PLATFORM

    populate_store(@pstore_file, inventory_base_entries)
    deliveries = inventory_deliveries
    byte_limit = File.size(@pstore_file) + 4096
    @pstore.ultra_safe = true

    original_new = File.method(:new)
    store_path = @pstore_file
    File.define_singleton_method(:new) do |path, **options|
      file = original_new.call(path, **options)
      if path.start_with?("#{store_path}.tmp.")
        file.define_singleton_method(:write) { |_data| raise Interrupt }
      end
      file
    end

    assert_raise(Interrupt) { @pstore.receive_deliveries(byte_limit, deliveries) }
    assert_equal([], Dir.glob("#{@pstore_file}.tmp.*"))
    assert_received_data(@pstore_file, inventory_base_entries, deliveries, [])
  ensure
    File.define_singleton_method(:new, original_new) if original_new
    Dir.glob("#{@pstore_file}.tmp.*").each { |path| File.unlink(path) rescue nil }
  end

  def test_receive_deliveries_rejects_more_than_ten_candidates
    deliveries = Array.new(11) do |index|
      {score: 1, entries: {"slip_#{index}".to_sym => index}}
    end
    assert_raise(PStore::Error) do
      @pstore.receive_deliveries(1 << 20, deliveries)
    end
  end
end
