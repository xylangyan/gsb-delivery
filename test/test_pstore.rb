# frozen_string_literal: true
require 'test/unit'
require 'pstore'
require 'tmpdir'
require 'pathname'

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

  def test_receipt_reports_committed_changes
    @pstore.transaction { @pstore[:kept] = nil; @pstore[:changed] = "old"; @pstore[:gone] = 1 }

    receipt = nil
    result = @pstore.transaction(receipt: ->(r) { receipt = r }) do
      @pstore[:kept] = 2
      @pstore[:changed] = "new"
      @pstore[:added] = ["x", { "n" => nil }]
      @pstore.delete(:gone)
      :block_value
    end

    assert_equal(:block_value, result)
    assert_equal(:committed, receipt.status)
    assert_true(receipt.committed?)
    assert_equal([:added], receipt.added_keys)
    assert_equal([:kept, :changed], receipt.modified_keys)
    assert_equal([:gone], receipt.removed_keys)
    assert_equal([:added, :kept, :changed, :gone], receipt.changed_keys)
    assert_equal([nil, 2], receipt.changes[:kept].to_ary)
    assert_equal(["old", "new"], receipt.changes[:changed].to_ary)
    assert_equal([nil, ["x", { "n" => nil }]], receipt.changes[:added].to_ary)
    assert_equal([1, nil], receipt.changes[:gone].to_ary)
  end

  def test_receipt_reports_cleanup_written_by_ensure_after_commit
    @pstore.transaction { @pstore[:value] = "old" }

    receipt = nil
    @pstore.transaction(receipt: ->(r) { receipt = r }) do
      @pstore[:value] = "new"
      begin
        @pstore.commit
      ensure
        @pstore[:cleanup] = true
      end
    end

    assert_equal(:committed, receipt.status)
    assert_equal([:cleanup, :value], receipt.changed_keys)
    assert_true(reading_native_table.key?(:cleanup))
    assert_equal(true, reading_native_table[:cleanup])
  end

  def test_receipt_reports_error_from_ensure_and_keeps_original_exception
    @pstore.transaction { @pstore[:value] = "old" }
    original_data = File.binread(@pstore_file)
    error = Class.new(StandardError)

    receipt = nil
    raised = assert_raise(error) do
      @pstore.transaction(receipt: ->(r) { receipt = r }) do
        @pstore[:value] = "new"
        begin
          @pstore.commit
        ensure
          raise error, "from ensure"
        end
      end
    end

    assert_equal("from ensure", raised.message)
    assert_equal(:error, receipt.status)
    assert_same(raised, receipt.error)
    assert_equal([], receipt.changed_keys)
    assert_equal(original_data, File.binread(@pstore_file))
  end

  def test_receipt_does_not_count_cleanup_written_after_abort
    @pstore.transaction { @pstore[:value] = "old" }
    original_data = File.binread(@pstore_file)

    receipt = nil
    @pstore.transaction(receipt: ->(r) { receipt = r }) do
      @pstore[:value] = "new"
      begin
        @pstore.abort
      ensure
        @pstore[:cleanup] = true
      end
    end

    assert_equal(:aborted, receipt.status)
    assert_true(receipt.aborted?)
    assert_equal([], receipt.changed_keys)
    assert_equal(original_data, File.binread(@pstore_file))
  end

  def test_receipt_distinguishes_unchanged_and_read_only
    @pstore.transaction { @pstore[:value] = 1 }

    unchanged = nil
    @pstore.transaction(receipt: ->(r) { unchanged = r }) do
      @pstore[:value] = 2
      @pstore[:value] = 1
    end
    read_only = nil
    @pstore.transaction(true, receipt: ->(r) { read_only = r }) do
      @pstore[:value]
    end

    assert_equal(:unchanged, unchanged.status)
    assert_true(unchanged.unchanged?)
    assert_equal([], unchanged.changed_keys)
    assert_equal(:read_only, read_only.status)
    assert_true(read_only.read_only?)
    assert_equal([], read_only.changed_keys)
  end

  def test_receipt_reports_no_commit_when_temporary_file_write_fails
    return if /mswin|mingw|bccwin|wince/ =~ RUBY_PLATFORM

    @pstore.transaction { @pstore[:foo] = "old" }
    @pstore.ultra_safe = true
    original_data = File.binread(@pstore_file)
    original_new = File.method(:new)
    store_path = @pstore_file
    EnvUtil.suppress_warning do
      File.define_singleton_method(:new) do |path, **options|
        file = original_new.call(path, **options)
        if path.to_s.start_with?("#{store_path}.tmp.")
          file.define_singleton_method(:write) { |_data| raise Interrupt }
        end
        file
      end
    end

    receipt = nil
    assert_raise(Interrupt) do
      @pstore.transaction(receipt: ->(r) { receipt = r }) { @pstore[:foo] = "new" }
    end

    assert_equal(:error, receipt.status)
    assert_equal([], receipt.changed_keys)
    assert_equal(original_data, File.binread(@pstore_file))
  ensure
    EnvUtil.suppress_warning do
      File.define_singleton_method(:new, original_new) if original_new
    end
    Dir.glob("#{@pstore_file}.tmp.*").each { |path| File.unlink(path) rescue nil }
  end

  def test_receipt_callback_can_commit_through_another_store
    @pstore.transaction { @pstore[:counter] = 1 }
    other = PStore.new(second_file)

    receipt = nil
    @pstore.transaction(receipt: ->(r) {
      receipt = r
      other.transaction { |store| store[:other] = 2 }
    }) do
      @pstore[:counter] = 2
    end

    assert_equal(:committed, receipt.status)
    assert_equal([:counter], receipt.changed_keys)
    assert_equal(2, other.transaction(true) { |store| store[:other] })
    assert_equal({ counter: 2 }, reading_native_table)
  ensure
    File.unlink(second_file) rescue nil
  end

  def test_receipt_through_separate_store_can_commit_immediately
    @pstore.transaction { @pstore[:outer] = 1 }
    other = PStore.new(@pstore_file)

    receipt = nil
    @pstore.transaction(receipt: ->(r) {
      receipt = r
      other.transaction { |store| store[:inner] = 2 }
    }) do
      @pstore[:outer] = 3
    end

    assert_equal(:committed, receipt.status)
    assert_equal([:outer], receipt.changed_keys)
    assert_equal({ outer: 3, inner: 2 }, reading_native_table)
  end

  def test_receipt_value_limited_to_plain_values
    original = [1, "two", nil, { "three" => [4] }]
    @pstore.transaction { @pstore[:list] = original }

    receipt = nil
    @pstore.transaction(receipt: ->(r) { receipt = r }) do
      @pstore[:list] = [1, "two", nil, { "three" => [4] }, 5]
    end

    assert_equal(:committed, receipt.status)
    assert_equal([:list], receipt.modified_keys)
    assert_equal([original, [1, "two", nil, { "three" => [4] }, 5]],
                 receipt.changes[:list].to_ary)
  end

  def reading_native_table
    Marshal.load(File.binread(@pstore_file))
  end
end
