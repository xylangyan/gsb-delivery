# frozen_string_literal: true

require "test/unit"
require_relative "../lib/tempfile"

class TestTempfileBorrow < Test::Unit::TestCase
  def test_abcdef_interleaving_with_review_returned_first
    Dir.mktmpdir do |dir|
      tempfile = Tempfile.new("upload-queue", dir)
      path = tempfile.path
      tempfile.write("abcdef")
      tempfile.flush

      upload = tempfile.borrow
      review = tempfile.borrow

      assert_kind_of(File, upload)
      assert_kind_of(File, review)
      assert_respond_to(upload, :seek)
      assert_respond_to(review, :rewind)

      # Upload side takes "ab" and suspends at offset 2.
      assert_equal "ab", upload.read(2)
      assert_equal 2, upload.pos

      # Review side jumps to offset 3 and takes "de".
      review.seek(3)
      assert_equal 3, review.pos
      assert_equal "de", review.read(2)

      # Review then reads "a" from the beginning of the same bytes.
      review.rewind
      assert_equal 0, review.pos
      assert_equal "a", review.read(1)

      # The review side's movement must not disturb the upload position.
      assert_equal 2, upload.pos

      # The submitter finishes (closes its staging handle) first.
      tempfile.close
      assert_raise(Tempfile::BorrowError) { tempfile.borrow }

      # The resumed upload must continue exactly at "c".
      assert_equal "cdef", upload.read
      assert_equal 6, upload.pos

      # Review returns first: the upload lease still keeps the session alive.
      review.close
      assert_predicate(review, :closed?)
      assert File.exist?(path), "staging entry must remain while upload is borrowed"

      # Repeated returns do not trigger another cleanup.
      assert_nothing_raised { review.close }

      # The last reader returns: this session's temporary entry is released.
      upload.close
      assert !File.exist?(path), "last return must release the staged temp file"

      assert_nothing_raised { upload.close }
      assert !File.exist?(path)
    end
  end

  def test_abcdef_interleaving_with_upload_returned_first
    Dir.mktmpdir do |dir|
      tempfile = Tempfile.new("upload-queue", dir)
      path = tempfile.path
      tempfile.write("abcdef")
      tempfile.flush

      upload = tempfile.borrow
      review = tempfile.borrow

      assert_equal "ab", upload.read(2)
      review.seek(3)
      assert_equal "de", review.read(2)
      review.rewind
      assert_equal "a", review.read(1)
      assert_equal 2, upload.pos

      tempfile.close
      assert_equal "cdef", upload.read

      # Upload returns first; review still holds a lease.
      upload.close
      assert File.exist?(path), "staging entry must remain while review is borrowed"
      assert_nothing_raised { upload.close }

      # Review returns last.
      review.close
      assert !File.exist?(path), "last return must release the staged temp file"
      assert_nothing_raised { review.close }
      assert !File.exist?(path)
    end
  end

  def test_lease_refcount_releases_only_on_last_return
    Dir.mktmpdir do |dir|
      tempfile = Tempfile.new("refcount", dir)
      path = tempfile.path
      tempfile.write("abcdef")
      tempfile.flush

      manager = tempfile.send(:borrow_manager)
      upload = tempfile.borrow
      review = tempfile.borrow

      assert_equal 2, manager.active_lease_count
      assert !manager.released?

      tempfile.close
      assert !manager.released?

      review.close
      assert_equal 1, manager.active_lease_count
      assert !manager.released?
      assert File.exist?(path)

      upload.close
      assert_equal 0, manager.active_lease_count
      assert manager.released?
      assert !File.exist?(path)

      # Duplicate returns are accounted nowhere and change nothing.
      review.close
      upload.close
      assert_equal 0, manager.active_lease_count
      assert manager.released?
      assert !File.exist?(path)
    end
  end

  def test_borrowed_readers_are_read_only
    Dir.mktmpdir do |dir|
      tempfile = Tempfile.new("readonly", dir)
      tempfile.write("abcdef")
      tempfile.flush

      reader = tempfile.borrow
      assert_equal "abcdef", reader.read
      assert_raise(IOError) { reader.write("x") }
      assert_raise(IOError) { reader.puts("x") }

      reader.close
      tempfile.close!
    end
  end

  def test_archiver_rotation_keeps_old_readers_and_protects_replacement
    Dir.mktmpdir do |dir|
      tempfile = Tempfile.new("archive-queue", dir)
      path = tempfile.path
      tempfile.write("abcdef")
      tempfile.flush

      upload = tempfile.borrow
      review = tempfile.borrow

      # The archiver moves the old directory entry away, then immediately
      # creates another file under the original name.
      archived_path = File.join(dir, "archived-" + File.basename(path))
      File.rename(path, archived_path)
      replacement_bytes = "new-submission-bytes-001"
      File.write(path, replacement_bytes)

      # Both already-borrowed readers keep reading the original inode.
      upload.rewind
      assert_equal "abcdef", upload.read
      review.rewind
      assert_equal "abcdef", review.read

      # Submitter finishes; cleanup runs only as leases are returned.
      tempfile.close
      review.close
      upload.close

      # The replacement file's bytes and directory entry are untouched.
      assert File.exist?(path), "replacement entry must survive cleanup"
      assert_equal replacement_bytes, File.read(path)

      # The moved-away old entry is the archived artifact with abcdef.
      assert File.exist?(archived_path)
      assert_equal "abcdef", File.read(archived_path)

      # Repeated returns must not make the cleanup touch the new file.
      assert_nothing_raised { review.close }
      assert_nothing_raised { upload.close }
      assert_equal replacement_bytes, File.read(path)
      assert File.exist?(path)
    end
  end

  def test_rotation_is_safe_when_owner_unlink_is_deferred
    Dir.mktmpdir do |dir|
      tempfile = Tempfile.new("archive-queue", dir)
      path = tempfile.path
      tempfile.write("abcdef")
      tempfile.flush

      upload = tempfile.borrow
      review = tempfile.borrow

      archived_path = path + ".archived"
      File.rename(path, archived_path)
      File.write(path, "replacement-after-rotation")

      # The owner asks to unlink while borrows are outstanding: the removal
      # is deferred, so the rotated path (now the replacement) is not cut.
      tempfile.unlink

      upload.rewind
      assert_equal "abcdef", upload.read
      review.rewind
      assert_equal "abcdef", review.read

      upload.close
      assert_equal "replacement-after-rotation", File.read(path)

      review.close
      assert File.exist?(path)
      assert_equal "replacement-after-rotation", File.read(path)
      assert_equal "abcdef", File.read(archived_path)
    end
  end

  def test_outstanding_borrows_survive_owner_close_bang
    Dir.mktmpdir do |dir|
      tempfile = Tempfile.new("teardown", dir)
      path = tempfile.path
      tempfile.write("abcdef")
      tempfile.flush

      upload = tempfile.borrow
      review = tempfile.borrow

      # close! closes the owner handle and requests removal; leases defer it.
      tempfile.close!
      assert File.exist?(path)

      upload.rewind
      assert_equal "abcdef", upload.read
      review.rewind
      assert_equal "abcdef", review.read

      upload.close
      assert File.exist?(path)
      review.close
      assert !File.exist?(path)
    end
  end

  def test_borrow_rejected_after_close
    Dir.mktmpdir do |dir|
      tempfile = Tempfile.new("finished", dir)
      tempfile.write("abcdef")
      tempfile.flush
      tempfile.close

      assert_raise(Tempfile::BorrowError) { tempfile.borrow }
      assert(Tempfile::BorrowError < RuntimeError)
    end
  end

  def test_borrow_rejected_after_close_bang_and_unlink
    Dir.mktmpdir do |dir|
      closed_bang = Tempfile.new("finished", dir)
      closed_bang.write("abcdef")
      closed_bang.flush
      closed_bang.close!
      assert_raise(Tempfile::BorrowError) { closed_bang.borrow }

      unlinked = Tempfile.new("finished", dir)
      unlinked.write("abcdef")
      unlinked.flush
      unlinked.unlink
      assert_raise(Tempfile::BorrowError) { unlinked.borrow }
    end
  end

  def test_borrow_rejected_after_tempfile_open_block_exits
    Dir.mktmpdir do |dir|
      captured = nil
      Tempfile.open("finished-block", dir) do |tempfile|
        captured = tempfile
        tempfile.write("abcdef")
        tempfile.flush

        inside = tempfile.borrow
        assert_equal "abcdef", inside.read
        inside.close
      end

      assert_raise(Tempfile::BorrowError) { captured.borrow }
    end
  end

  def test_borrow_block_form_returns_reader_automatically
    Dir.mktmpdir do |dir|
      tempfile = Tempfile.new("block-borrow", dir)
      path = tempfile.path
      tempfile.write("abcdef")
      tempfile.flush

      block_value = tempfile.borrow do |reader|
        assert_kind_of(File, reader)
        reader.read(3)
      end
      assert_equal "abc", block_value

      # The lease is returned but the submitter is still active.
      assert File.exist?(path)
      tempfile.close
      assert !File.exist?(path)
    end
  end

  def test_borrow_aliases_and_return_aliases
    Dir.mktmpdir do |dir|
      tempfile = Tempfile.new("aliases", dir)
      path = tempfile.path
      tempfile.write("abcdef")
      tempfile.flush

      %i[borrow_reader borrow_file borrow_read open_borrow open_reader
         reader lease loan checkout share share_reader].each do |name|
        reader = tempfile.send(name)
        assert_equal "abc", reader.read(3), "alias #{name} must lend a reader"
        reader.release
        assert_predicate(reader, :closed?)
      end

      returned = tempfile.borrow
      assert_equal "abcdef", returned.read
      returned.return
      assert_predicate(returned, :closed?)

      via_owner = tempfile.borrow
      tempfile.return_borrow(via_owner)
      assert_predicate(via_owner, :closed?)

      via_return_keyword = tempfile.borrow
      tempfile.return(via_return_keyword)
      assert_predicate(via_return_keyword, :closed?)

      tempfile.close
      assert !File.exist?(path)
    end
  end

  def test_finish_marks_submitter_done_and_rejects_new_borrows
    Dir.mktmpdir do |dir|
      tempfile = Tempfile.new("finish", dir)
      path = tempfile.path
      tempfile.write("abcdef")
      tempfile.flush

      upload = tempfile.borrow
      tempfile.finish

      assert_raise(Tempfile::BorrowError) { tempfile.borrow }
      assert_equal "abcdef", upload.read

      upload.close
      assert !File.exist?(path)
    end
  end

  def test_legacy_direct_open_close_unlink_behavior_unchanged
    Dir.mktmpdir do |dir|
      tempfile = Tempfile.new("legacy", dir)
      path = tempfile.path
      tempfile.write("hello")
      tempfile.close

      assert_equal path, tempfile.path
      assert File.exist?(path)

      tempfile.unlink
      assert !File.exist?(path)
      assert_nil tempfile.path
      assert_nothing_raised { tempfile.unlink }

      bang = Tempfile.new("legacy-bang", dir)
      path_bang = bang.path
      bang.write("world")
      bang.close!
      assert !File.exist?(path_bang)
      assert_nil bang.path

      block_path = nil
      Tempfile.open("legacy-block", dir) do |file|
        block_path = file.path
        file.write("block")
        file.flush
        assert_equal "block", File.read(block_path)
      end
      # Tempfile.open's block only closes; it does not unlink.
      assert File.exist?(block_path)
      File.unlink(block_path)

      reopened = Tempfile.new("legacy-reopen", dir)
      reopen_path = reopened.path
      reopened.write("abcdef")
      reopened.flush
      handle = reopened.open
      assert_kind_of(File, handle)
      assert_equal "abcdef", handle.read
      reopened.close!
      assert !File.exist?(reopen_path)
    end
  end

  def test_no_borrow_keeps_legacy_teardown_path
    Dir.mktmpdir do |dir|
      tempfile = Tempfile.new("no-borrow", dir)
      path = tempfile.path
      manager = tempfile.send(:borrow_manager)

      assert !manager.borrow_used?
      assert_equal 0, manager.active_lease_count

      tempfile.write("legacy")
      tempfile.close!

      assert !File.exist?(path)
      assert_nil tempfile.path
    end
  end
end
