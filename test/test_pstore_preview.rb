# frozen_string_literal: true
require 'test/unit'
require 'pstore'
require 'tmpdir'
require 'rbconfig'

class PStorePreviewTest < Test::Unit::TestCase
  def setup
    @pstore_file = File.join(Dir.tmpdir, "pstore.preview.tmp.#{Process.pid}")
    @pstore = PStore.new(@pstore_file)
  end

  def teardown
    File.unlink(@pstore_file) rescue nil
  end

  def order(shelf, pending, quantity)
    { shelf: shelf, pending: pending, quantity: quantity }
  end

  def seed_orders
    @pstore.transaction do
      @pstore[:A] = order("X", true, 1)
      @pstore[:B] = order("X", true, 2)
      @pstore[:C] = order("Y", true, 7)
      @pstore[:E] = order("X", false, 5)
    end
  end

  def shelf_x_pending_filter
    ->(_key, value) { value[:shelf] == "X" && value[:pending] }
  end

  # Signs (marks no longer pending) every order seen in the preview.
  def confirm(preview)
    @pstore.transaction(preview: preview) do
      preview.data.each_key { |key| @pstore[key][:pending] = false }
    end
  end

  def test_preview_returns_only_the_filtered_entries
    seed_orders
    preview = @pstore.preview(&shelf_x_pending_filter)

    assert_instance_of(PStore::Preview, preview)
    assert_equal([:A, :B], preview.data.keys.sort)
    assert_equal(order("X", true, 1), preview.data[:A])
  end

  def test_preview_does_not_keep_the_store_locked
    seed_orders
    @pstore.preview(&shelf_x_pending_filter)

    file = File.new(@pstore_file, File::RDWR | File::BINARY)
    # A non-blocking exclusive lock succeeds because the preview released
    # its lock instead of holding it for the whole review period.
    assert_nothing_raised(Errno::EWOULDBLOCK) do
      file.flock(File::LOCK_EX | File::LOCK_NB)
    end
  ensure
    file&.close
  end

  def test_change_outside_the_filter_keeps_the_confirmation_valid
    seed_orders
    preview = @pstore.preview(&shelf_x_pending_filter)

    # Someone else updates shelf Y's order C while the preview is held.
    @pstore.transaction { @pstore[:C][:quantity] = 42 }

    assert_nothing_raised(PStore::StalePreviewError) { confirm(preview) }

    @pstore.transaction(true) do
      assert_equal(false, @pstore[:A][:pending])
      assert_equal(false, @pstore[:B][:pending])
      assert_equal(42, @pstore[:C][:quantity])
    end
    assert_equal(false, preview.usable?)
  end

  def test_newly_matching_entry_makes_the_confirmation_stale
    seed_orders
    preview = @pstore.preview(&shelf_x_pending_filter)

    # A new pending order D for shelf X appears; A and B are untouched.
    new_order = order("X", true, 9)
    @pstore.transaction { @pstore[:D] = new_order }

    error = assert_raise(PStore::StalePreviewError) { confirm(preview) }
    assert_same(preview, error.preview)
    assert_equal([[:D, nil, new_order]], error.changes)

    # Nothing was signed: A and B are still pending.
    @pstore.transaction(true) do
      assert_equal(true, @pstore[:A][:pending])
      assert_equal(true, @pstore[:B][:pending])
    end
    # A rejected preview can be retried after taking a fresh one.
    assert_equal(true, preview.usable?)
    fresh_preview = @pstore.preview(&shelf_x_pending_filter)
    assert_nothing_raised(PStore::StalePreviewError) { confirm(fresh_preview) }
    assert_equal(false, @pstore.transaction(true) { @pstore[:A][:pending] })
  end

  def test_entry_turning_pending_makes_the_confirmation_stale
    seed_orders
    preview = @pstore.preview(&shelf_x_pending_filter)

    new_e = order("X", true, 5)
    @pstore.transaction { @pstore[:E][:pending] = true }

    error = assert_raise(PStore::StalePreviewError) { confirm(preview) }
    # E did not match the filter in the preview, so its snapshot value is nil.
    assert_equal([[:E, nil, new_e]], error.changes)
  end

  def test_reviewed_entry_that_stops_matching_is_reported
    seed_orders
    preview = @pstore.preview(&shelf_x_pending_filter)

    old_a = order("X", true, 1)
    @pstore.transaction { @pstore[:A][:pending] = false }

    error = assert_raise(PStore::StalePreviewError) { confirm(preview) }
    assert_equal([[:A, old_a, nil]], error.changes)
  end

  def test_modified_and_deleted_matching_entries_are_reported
    seed_orders
    preview = @pstore.preview(&shelf_x_pending_filter)
    old_a = order("X", true, 1)
    new_a = order("X", true, 11)
    @pstore.transaction do
      @pstore[:A][:quantity] = 11
      @pstore.delete(:B)
    end

    error = assert_raise(PStore::StalePreviewError) { confirm(preview) }
    assert_equal([[:A, old_a, new_a], [:B, order("X", true, 2), nil]],
                 error.changes.sort_by { |key, _old, _new| key.to_s })
  end

  def test_empty_preview_rejects_a_later_matching_entry
    preview = @pstore.preview(&shelf_x_pending_filter)
    assert_empty(preview.data)

    new_order = order("X", true, 3)
    @pstore.transaction { @pstore[:Z] = new_order }

    error = assert_raise(PStore::StalePreviewError) do
      @pstore.transaction(preview: preview) { flunk("block must not run") }
    end
    assert_equal([[:Z, nil, new_order]], error.changes)
  end

  def test_empty_preview_without_changes_can_still_confirm
    preview = @pstore.preview(&shelf_x_pending_filter)
    assert_empty(preview.data)

    ran = false
    @pstore.transaction(preview: preview) { ran = true }
    assert_equal(true, ran)
    assert_equal(false, preview.usable?)
  end

  def test_preview_can_only_be_confirmed_once
    seed_orders
    preview = @pstore.preview(&shelf_x_pending_filter)
    confirm(preview)

    error = assert_raise(PStore::Error) { confirm(preview) }
    assert_match(/already been confirmed/, error.message)
  end

  def test_failed_or_aborted_confirmation_keeps_the_preview_usable
    seed_orders
    preview = @pstore.preview(&shelf_x_pending_filter)

    assert_raise(RuntimeError) do
      @pstore.transaction(preview: preview) { raise "boom" }
    end
    @pstore.transaction(preview: preview) { @pstore.abort }

    assert_equal(true, preview.usable?)
    assert_nothing_raised(PStore::StalePreviewError) { confirm(preview) }
    assert_equal(false, @pstore.transaction(true) { @pstore[:A][:pending] })
  end

  def test_preview_data_is_an_independent_copy
    seed_orders
    preview = @pstore.preview(&shelf_x_pending_filter)
    preview.data[:A][:quantity] = 999

    assert_nothing_raised(PStore::StalePreviewError) { confirm(preview) }
    assert_equal(1, @pstore.transaction(true) { @pstore[:A][:quantity] })
  end

  def test_preview_inside_a_transaction_is_rejected
    seed_orders
    @pstore.transaction do
      assert_raise(PStore::Error) { @pstore.preview(&shelf_x_pending_filter) }
    end
  end

  def test_read_only_transaction_cannot_take_a_preview
    seed_orders
    preview = @pstore.preview(&shelf_x_pending_filter)

    assert_raise(PStore::Error) do
      @pstore.transaction(true, preview: preview) { }
    end
    assert_equal(true, preview.usable?)
  end

  def test_preview_from_another_store_is_rejected
    seed_orders
    preview = @pstore.preview(&shelf_x_pending_filter)
    other_file = File.join(Dir.tmpdir, "pstore.preview.other.#{Process.pid}")
    other = PStore.new(other_file)

    assert_raise(PStore::Error) do
      other.transaction(preview: preview) { }
    end
  ensure
    File.unlink(other_file) rescue nil
  end

  def test_changes_made_by_another_process_are_detected
    seed_orders
    preview = @pstore.preview(&shelf_x_pending_filter)

    script = <<~RUBY
      require "pstore"
      store = PStore.new(ARGV[0])
      store.transaction { store[:D] = { shelf: "X", pending: true, quantity: 9 } }
    RUBY
    system(RbConfig.ruby, "-I", File.expand_path("../lib", __dir__),
           "-e", script, @pstore_file) or flunk("subprocess failed")

    error = assert_raise(PStore::StalePreviewError) { confirm(preview) }
    assert_equal([:D], error.changes.map(&:first))
  end

  def test_unconditional_transactions_keep_working
    @pstore.transaction { @pstore[:foo] = "bar" }
    assert_equal("bar", @pstore.transaction(true) { @pstore[:foo] })
    @pstore.transaction { @pstore[:foo] = "baz" }
    assert_equal("baz", @pstore.transaction { @pstore[:foo] })
  end

  def test_preview_without_filter_covers_every_entry
    seed_orders
    preview = @pstore.preview
    assert_equal([:A, :B, :C, :E], preview.data.keys.sort)

    @pstore.transaction { @pstore[:C][:quantity] = 42 }
    assert_raise(PStore::StalePreviewError) { confirm(preview) }
  end
end
