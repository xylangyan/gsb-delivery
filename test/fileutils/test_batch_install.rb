# frozen_string_literal: true

require 'fileutils'
require 'test/unit'
require 'tmpdir'

class TestFileUtilsBatchInstall < Test::Unit::TestCase
  def setup
    @prevdir = Dir.pwd
    @root = Dir.mktmpdir('fileutils-batch-install')
    Dir.chdir(@root)
  end

  def teardown
    Dir.chdir(@prevdir)
    FileUtils.rm_rf(@root)
  end

  def write_file(path, content, mode: nil, mtime: nil)
    File.write(path, content)
    File.chmod(mode, path) if mode
    if mtime
      time = mtime.is_a?(Time) ? mtime : Time.at(mtime)
      File.utime(time, time, path)
    end
    path
  end

  def mode_of(path)
    File.stat(path).mode & 0o7777
  end

  def install_batch(items, **options)
    FileUtils.install_batch(items, **options)
  end

  def test_receipts_distinguish_three_outcomes_and_are_idempotent
    write_file('same-src', 'same-bytes' + "\n")
    write_file('same-dst', 'same-bytes' + "\n", mode: 0o644)

    receipts = install_batch([{ src: 'same-src', dest: 'same-dst', mode: 0o640 }])
    assert_equal 1, receipts.size
    receipt = receipts.first
    assert_equal :attributes_updated, receipt.status
    assert_equal 'attributes_updated', receipt.status_name
    assert receipt.attributes_updated?
    assert receipt.changed?
    assert_equal :attributes_updated, receipt[:status]
    assert_equal :attributes_updated, receipt['status']
    assert_equal 'same-dst', receipt[:target]
    assert_equal 0o640, mode_of('same-dst')
    old_ino = File.stat('same-dst').ino

    again = install_batch([{ src: 'same-src', dest: 'same-dst', mode: 0o640 }])
    assert_equal [:unchanged], again.map(&:status)
    assert again.first.unchanged?
    assert_equal old_ino, File.stat('same-dst').ino, 'unchanged order must not rewrite inode'

    write_file('new-src', 'fresh-bytes' + "\n", mtime: 1_500_000_000)
    write_file('new-dst', 'stale-bytes' + "\n", mode: 0o644)
    new_ino_before = File.stat('new-dst').ino
    copy_started = Time.now
    updated = install_batch([{ src: 'new-src', dest: 'new-dst', mode: 0o600 }])
    assert_equal :content_updated, updated.first.status
    assert updated.first.content_updated?
    assert_equal 'fresh-bytes' + "\n", File.read('new-dst')
    assert_equal 0o600, mode_of('new-dst')
    assert_not_equal new_ino_before, File.stat('new-dst').ino,
                     'content install uses the copy convention and a fresh inode'
    assert File.mtime('new-dst') >= copy_started - 1,
           'content install mtime follows copy time'

    missing = install_batch([['new-src', 'missing-dst', 0o640]])
    assert_equal :content_updated, missing.first.status
    assert_equal 'fresh-bytes' + "\n", File.read('missing-dst')
    assert_equal 0o640, mode_of('missing-dst')
  end

  def test_same_content_never_rewrites_and_open_handle_keeps_inode
    write_file('src', 'locked-bytes' + "\n")
    write_file('dst', 'locked-bytes' + "\n", mode: 0o644)
    handle = File.open('dst', 'rb')
    begin
      inode_before = handle.stat.ino
      receipts = install_batch([{ src: 'src', dest: 'dst', mode: 0o640 }])
      assert_equal :attributes_updated, receipts.first.status
      assert_equal inode_before, handle.stat.ino
      assert_equal inode_before, File.stat('dst').ino
      handle.rewind
      assert_equal 'locked-bytes' + "\n", handle.read
    ensure
      handle.close
    end
    assert_equal 0o640, mode_of('dst')
  end

  def test_mtime_changes_only_when_source_time_is_approved
    source_time = Time.at(1_500_000_000)
    write_file('src', 'x' + "\n", mtime: source_time)
    write_file('dst', 'x' + "\n", mode: 0o644, mtime: Time.at(1_700_000_000))
    mtime_before = File.mtime('dst')

    plain = install_batch([{ src: 'src', dest: 'dst', mode: 0o644 }])
    assert_equal :unchanged, plain.first.status
    assert_equal mtime_before, File.mtime('dst'), 'no preserve: mtime must stay'

    mode_only = install_batch([{ src: 'src', dest: 'dst', mode: 0o640 }])
    assert_equal :attributes_updated, mode_only.first.status
    assert_equal mtime_before, File.mtime('dst'), 'chmod must not touch mtime'
    assert_equal 0o640, mode_of('dst')

    preserved = install_batch([{ src: 'src', dest: 'dst', mode: 0o640, preserve: true }])
    assert_equal :attributes_updated, preserved.first.status
    assert_equal source_time.to_i, File.mtime('dst').to_i
    assert preserved.first.preserve_source_time

    repeated = install_batch([{ src: 'src', dest: 'dst', mode: 0o640, preserve: true }])
    assert_equal :unchanged, repeated.first.status

    absolute = install_batch([
      { src: 'src', dest: 'dst', mode: 0o640, source_time: Time.at(1_600_000_000) }
    ])
    assert_equal :attributes_updated, absolute.first.status
    assert_equal 1_600_000_000, File.mtime('dst').to_i
  end

  def test_content_install_keeps_copy_time_convention_unless_preserved
    write_file('src', 'changed' + "\n", mtime: 1_500_000_000)
    write_file('dst', 'original' + "\n", mode: 0o644, mtime: 1_700_000_000)
    started = Time.now

    receipts = install_batch([{ src: 'src', dest: 'dst', mode: 0o600 }])
    assert_equal :content_updated, receipts.first.status
    assert_equal 'changed' + "\n", File.read('dst')
    assert_equal 0o600, mode_of('dst')
    assert File.mtime('dst') >= started - 1, 'content install mtime follows copy time'
    assert File.mtime('dst').to_i > 1_600_000_000

    write_file('src2', 'changed2' + "\n", mtime: 1_500_000_000)
    write_file('dst2', 'original2' + "\n")
    preserved = install_batch([{ src: 'src2', dest: 'dst2', preserve: true }])
    assert_equal :content_updated, preserved.first.status
    assert_equal 1_500_000_000, File.mtime('dst2').to_i
  end

  def test_hardlink_conflicting_modes_rejects_whole_batch_without_changes
    write_file('original', 'release-bytes' + "\n")
    File.link('original', 'A')
    File.link('original', 'B')
    write_file('src-a', 'release-bytes' + "\n")
    write_file('src-b', 'release-bytes' + "\n")

    a_ino = File.stat('A').ino
    b_ino = File.stat('B').ino
    shared = a_ino == b_ino
    assert shared, 'fixture requires A and B to be hard links of one inode'
    a_mode = mode_of('A')
    b_mode = mode_of('B')
    File.utime(Time.at(1_000_000_000), Time.at(1_000_000_000), 'A')
    a_mtime = File.mtime('A')
    bytes_a = File.read('A')
    bytes_b = File.read('B')

    items = [
      { src: 'src-a', dest: 'A', mode: 0o640 },
      { src: 'src-b', dest: 'B', mode: 0o600 }
    ]

    error = assert_raise(FileUtils::BatchInstallConflict) do
      install_batch(items)
    end
    assert_equal :shared_inode, error.kind
    assert_include error.message, 'A'
    assert_include error.message, 'B'
    assert_include error.paths, 'A'
    assert_include error.paths, 'B'
    assert_empty error.changed_paths
    assert_equal a_ino, File.stat('A').ino
    assert_equal b_ino, File.stat('B').ino
    assert_equal a_ino, File.stat('B').ino
    assert_equal a_mode, mode_of('A')
    assert_equal b_mode, mode_of('B')
    assert_equal a_mtime, File.mtime('A')
    assert_equal bytes_a, File.read('A')
    assert_equal bytes_b, File.read('B')

    swapped = assert_raise(FileUtils::BatchInstallConflict) do
      install_batch(items.reverse)
    end
    assert_equal :shared_inode, swapped.kind
    assert_include swapped.message, 'A'
    assert_include swapped.message, 'B'
    assert_equal a_ino, File.stat('A').ino
    assert_equal a_mode, mode_of('A')
    assert_equal bytes_a, File.read('A')
  end

  def test_hardlink_split_after_one_source_changes_is_order_independent
    [['AB', %w[A B]], ['BA', %w[B A]]].each do |tag, order|
      dir = "case-#{tag}"
      Dir.mkdir(dir)
      Dir.chdir(dir) do
        write_file('old', 'old-bytes-0001' + "\n")
        File.link('old', 'A')
        File.link('old', 'B')
        write_file('src-a', 'old-bytes-0001' + "\n")
        write_file('src-b', 'NEW-bytes-aaaaaaaa' + "\n")

        handle_a = File.open('A', 'rb')
        handle_b = File.open('B', 'rb')
        begin
          a_ino = File.stat('A').ino
          b_ino = File.stat('B').ino
          a_mtime = File.mtime('A')
          started = Time.now

          items = order.map do |name|
            {
              src: name == 'A' ? 'src-a' : 'src-b',
              dest: name,
              mode: name == 'A' ? 0o640 : 0o600
            }
          end

          receipts = install_batch(items)
          by_path = receipts.to_h { |receipt| [receipt.dest, receipt] }
          assert_equal :attributes_updated, by_path['A'].status, "#{tag}: A receipt"
          assert_equal :content_updated, by_path['B'].status, "#{tag}: B receipt"

          assert_equal a_ino, handle_a.stat.ino, "#{tag}: pre-open A handle stays on old inode"
          assert_equal b_ino, handle_b.stat.ino, "#{tag}: pre-open B handle stays on old shared inode"
          handle_a.rewind
          assert_equal 'old-bytes-0001' + "\n", handle_a.read, "#{tag}: A handle bytes"
          handle_b.rewind
          assert_equal 'old-bytes-0001' + "\n", handle_b.read, "#{tag}: B handle bytes"
        ensure
          handle_a.close
          handle_b.close
        end

        assert_equal a_ino, File.stat('A').ino, "#{tag}: A keeps original inode"
        assert_not_equal b_ino, File.stat('B').ino, "#{tag}: B gets a fresh inode"
        assert_not_equal File.stat('A').ino, File.stat('B').ino, "#{tag}: hard link split"
        assert_equal 'old-bytes-0001' + "\n", File.read('A'), "#{tag}: A bytes"
        assert_equal 'NEW-bytes-aaaaaaaa' + "\n", File.read('B'), "#{tag}: B bytes"
        assert_equal 0o640, mode_of('A'), "#{tag}: A mode"
        assert_equal 0o600, mode_of('B'), "#{tag}: B mode"
        assert_equal a_mtime, File.mtime('A'), "#{tag}: A mtime untouched by chmod"
        assert File.mtime('B') >= started - 1, "#{tag}: B follows copy time"

        repeat = install_batch(items)
        assert_equal [:unchanged, :unchanged], repeat.map(&:status), "#{tag}: resubmit"
        assert_equal a_ino, File.stat('A').ino
        assert_equal 0o640, mode_of('A')
        assert_equal 0o600, mode_of('B')
        assert_equal 'old-bytes-0001' + "\n", File.read('A')
        assert_equal 'NEW-bytes-aaaaaaaa' + "\n", File.read('B')
      end
    end
  end

  def test_path_rotation_after_read_aborts_and_retry_converges
    write_file('src', 'same-bytes' + "\n")
    write_file('target', 'same-bytes' + "\n")
    write_file('rotator', 'rotated-inode-bytes' + "\n", mode: 0o644)

    handle = File.open('target', 'rb')
    old_ino = File.stat('target').ino
    rotator_ino = File.stat('rotator').ino

    singleton = FileUtils.singleton_class
    original_compare_file = singleton.instance_method(:compare_file)
    singleton.define_method(:compare_file) do |src, dest|
      result = original_compare_file.bind_call(self, src, dest)
      if dest.to_s == 'target' && File.exist?('rotator') && File.stat('target').ino == old_ino
        File.rename('rotator', 'target')
      end
      result
    end

    error =
      begin
        install_batch([{ src: 'src', dest: 'target', mode: 0o640 }])
        nil
      rescue FileUtils::BatchInstallConflict => e
        e
      ensure
        singleton.define_method(:compare_file, original_compare_file)
      end

    assert_not_nil error, 'rotation must abort the batch'
    assert_equal :path_rotation, error.kind
    assert_equal ['target'], error.changed_paths
    assert_equal ['target'], error.paths
    assert_include error.message, 'target'

    handle.rewind
    assert_equal 'same-bytes' + "\n", handle.read, 'pre-open handle keeps old inode bytes'
    handle.close

    assert_equal rotator_ino, File.stat('target').ino, 'rotated inode now owns the name'
    assert_equal 'rotated-inode-bytes' + "\n", File.read('target'),
                 'stale comparison must not overwrite the rotated file'
    assert_equal 0o644, mode_of('target'), 'rotated occupant must not get approved attrs'

    receipts = install_batch([{ src: 'src', dest: 'target', mode: 0o640 }])
    assert_equal :content_updated, receipts.first.status, 'same order retried after stabilization'
    assert_equal 'same-bytes' + "\n", File.read('target')
    assert_equal 0o640, mode_of('target')

    assert_equal true, FileUtils.respond_to?(:compare_file)
    assert_equal true, FileUtils.compare_file('src', 'target')
  end

  def test_item_forms_aliases_and_noop
    write_file('src', 'form-bytes' + "\n")

    array_receipts = FileUtils.install_batch([['src', 'array-dst', 0o640]])
    assert_equal :content_updated, array_receipts.first.status
    assert_equal 0o640, mode_of('array-dst')

    string_key_receipts = FileUtils.batch_install([
      { 'source' => 'src', 'destination' => 'hash-dst', 'mode' => 0o600 }
    ])
    assert_equal :content_updated, string_key_receipts.first.status
    assert_equal 0o600, mode_of('hash-dst')

    oo_receipts = FileUtils::BatchInstall.call([
      { src: 'src', dest: 'oo-dst', mode: 0o644 }
    ])
    assert_equal :content_updated, oo_receipts.first.status
    assert_equal FileUtils::InstallReceipt, oo_receipts.first.class

    installer = FileUtils::BatchInstaller.new([{ src: 'src', dest: 'oo2-dst', mode: 0o644 }])
    assert_equal :content_updated, installer.call.first.status
    assert_equal :unchanged, installer.run.first.status, 'run is an alias for call and stays idempotent'

    noop = FileUtils.install_batch([{ src: 'src', dest: 'noop-dst', mode: 0o640 }], noop: true)
    assert_equal :content_updated, noop.first.status
    assert !File.exist?('noop-dst')

    no_write = FileUtils::NoWrite.install_batch([{ src: 'src', dest: 'nowrite-dst', mode: 0o640 }])
    assert_equal :content_updated, no_write.first.status
    assert !File.exist?('nowrite-dst')
  end

  def test_plain_install_still_works_with_content_skip_and_mode
    write_file('a', 'aaa' + "\n")
    write_file('b', 'bbb' + "\n")
    FileUtils.install('a', 'b', mode: 0o600)
    assert_equal 'aaa' + "\n", File.read('b')
    assert_equal 0o600, mode_of('b')

    mtime = File.mtime('b')
    FileUtils.install('a', 'b')
    assert_equal 'aaa' + "\n", File.read('b')
    assert_equal 0o600, mode_of('b'), 'repeat plain install keeps approved mode when content matches'
    assert_equal mtime, File.mtime('b')
  end
end
