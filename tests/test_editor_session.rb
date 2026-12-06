require 'rspec'
require 'tempfile'
require_relative '../lib/parseconfig'
require_relative '../lib/parseconfig/editor'

module EditorSpecSupport
  def native_parse(text, separator: '=', comments: ParseConfig::Editor::DEFAULT_COMMENTS)
    ParseConfig::Editor.native_parse(text, separator: separator, comments: comments)
  end

  # Assert the session's current candidate is order/type/value identical to a
  # complete native ParseConfig re-read of the same buffer.
  def expect_native_parity(session)
    native = native_parse(session.text, separator: session.separator, comments: session.comments)
    issues = ParseConfig::Editor.discrepancies(session.current, native)
    expect(issues).to eq([]), -> { "incremental/native mismatch:\n#{issues.join("\n")}" }
  end

  def line_number(text, needle)
    text.each_line.with_index(1) { |line, index| return index if line.chomp == needle }
    raise "line not found: #{needle.inspect}"
  end

  def padded_repeat_doc
    padding = (1..40).map { |index| "# 设备模板填充注释行 #{index}" }
    body = [
      'app_name = device-gateway',
      'region = cn-east-1',
      '',
      '[sys]',
      'sys_log = /var/log/device',
      'sys_level = info',
      '',
      '[net]',
      'iface = eth0',
      'mtu = 1500',
      '',
      '[svc]',
      'host = 10.0.0.1',
      'port = 8080',
      'mode = auto',
      '',
      '[svc]',
      'host = 10.0.0.2',
      'weight = 5',
      '',
      '[tail]',
      'token = old-token',
      'note = old-note'
    ]
    (padding + body).join("\n") + "\n"
  end

  def late_conflict_doc
    padding = (1..40).map { |index| "# 基线填充注释 #{index}" }
    body = [
      '# reserved ledger slot',
      'app = gateway',
      '',
      '[sys]',
      'level = info',
      '',
      '[net]',
      'iface = eth0',
      '',
      '[diag]',
      'enabled = on',
      '',
      '[ledger]',
      'retention = 90',
      'path = /var/lib/ledger'
    ]
    (padding + body).join("\n") + "\n"
  end
end

RSpec.configure do |config|
  config.include EditorSpecSupport
end

describe ParseConfig::Editor do
  describe 'the original whole-file reader' do
    it 'still parses every shipped fixture exactly as before' do
      Dir[File.expand_path('files/*.conf', __dir__)].each do |config_file|
        expect { ParseConfig.new(config_file) }.not_to raise_error
      end
      groups = ParseConfig.new(File.expand_path('files/groups.conf', __dir__))
      expect(groups.groups).to eq(%w[group1 group2 group3 group4])
      demo = ParseConfig.new(File.expand_path('files/demo.conf', __dir__))
      expect(demo['no_value_option']).to eq(true)
      expect(demo['listen_port']).to eq('87345')
      expect(demo['group1']['user_name']).to eq('johnny')
      values = ParseConfig.new(File.expand_path('files/values.conf', __dir__))
      expect(values.params).to eq('foo' => 'bar', 'baz' => 'quux', '123' => '456')
    end

    it 'can seed a session by reading a complete file once' do
      path = File.expand_path('files/demo.conf', __dir__)
      session = ParseConfig::Editor.for_file(path)
      expect(session.current.ok?).to be(true)
      expect_native_parity(session)
      expect(session['listen_port']).to eq('87345')
      expect(session['no_value_option']).to eq(true)
    end
  end

  describe 'initial load' do
    it 'matches a native full re-read of the same text for the repeat fixture' do
      session = ParseConfig::Editor.new(padded_repeat_doc)
      expect(session.current.ok?).to be(true)
      expect_native_parity(session)

      expect(session.groups).to eq(%w[sys net svc tail])
      expect(session.params.keys).to include('app_name', 'region', 'sys', 'net', 'svc', 'tail')
      expect(session['svc']).to eq('host' => '10.0.0.2', 'port' => '8080',
                                  'mode' => 'auto', 'weight' => '5')
      expect(session['svc'].keys).to eq(%w[host port mode weight])
    end

    it 'matches native for every shipped .conf fixture text' do
      Dir[File.expand_path('files/*.conf', __dir__)].each do |config_file|
        text = File.read(config_file)
        session = ParseConfig::Editor.new(text)
        expect(session.current.ok?).to be(true), config_file
        expect_native_parity(session)
      end
    end
  end

  describe 'impact analysis for repeated same-name groups' do
    it 'reports the downstream-effective key edit and the unshadowed scope' do
      session = ParseConfig::Editor.new(padded_repeat_doc)
      port_line = line_number(session.text, 'port = 8080')
      first_svc_header = line_number(session.text, '[svc]')

      result = session.replace_line(port_line, 'port = 8081')

      expect(result.ok?).to be(true)
      expect_native_parity(session)
      expect(session['svc']['port']).to eq('8081')

      changed = result.report.declared_changes.find { |d| d[:key] == 'port' }
      expect(changed[:qualifier]).to eq(:group)
      expect(changed[:scope]).to eq('svc')
      expect(changed[:line]).to eq(port_line)
      expect(changed[:shadowed_by]).to eq([])
      expect(changed[:effective_value]).to eq('8081')
      expect(result.report.effective_changes).to include(
        a_hash_including(path: ['group', 'svc', 'port'], kind: :value_changed,
                         before: '8080', after: '8081')
      )

      reread = result.report.reread_segments
      expect(reread.size).to eq(1)
      expect(reread.map(&:scope)).to eq(['svc'])
      expect(reread.first.header_line).to eq(first_svc_header)
      expect(result.report.read_ledger[:lines_reread]).to eq(reread.first.line_count)
      expect(result.report.reused_segments.map(&:scope)).to include('svc')
    end

    it 'marks an early repeated key as shadowed by the later duplicate assignment' do
      session = ParseConfig::Editor.new(padded_repeat_doc)
      first_host_line = line_number(session.text, 'host = 10.0.0.1')
      second_host_line = line_number(session.text, 'host = 10.0.0.2')

      result = session.replace_line(first_host_line, 'host = 10.0.0.99')

      expect(result.ok?).to be(true)
      expect_native_parity(session)
      # The later [svc] block re-assigns host, so the edited value is masked.
      expect(session['svc']['host']).to eq('10.0.0.2')

      changed = result.report.declared_changes.find { |d| d[:line] == first_host_line }
      expect(changed[:declared_value]).to eq('10.0.0.99')
      expect(changed[:effective_value]).to eq('10.0.0.2')
      expect(changed[:later_declarations].size).to eq(1)
      expect(changed[:later_declarations].first[:line]).to eq(second_host_line)
      expect(changed[:later_declarations].first[:value]).to eq('10.0.0.2')
      expect(result.report.shadowed_changes.size).to eq(1)
      expect(result.report.effective_changes).to eq([])
    end

    it 'handles a bare flag overriding a same-named group while preserving group order' do
      session = ParseConfig::Editor.new(padded_repeat_doc)
      weight_line = line_number(session.text, 'weight = 5')
      bare_line = weight_line + 1

      result = session.insert_line_after(weight_line, 'svc')

      expect(result.ok?).to be(true)
      expect_native_parity(session)
      expect(session['svc']).to eq(true)
      expect(session.groups).to eq(%w[sys net svc tail])
      expect(session.groups.index('svc')).to eq(2)

      top_change = result.report.affected_top_level.find { |d| d[:key] == 'svc' }
      expect(top_change[:kind]).to eq(:bare_flag)
      expect(top_change[:declared_type]).to eq('TrueClass')
      expect(top_change[:effective_type]).to eq('TrueClass')
      expect(result.report.effective_changes).to include(
        a_hash_including(path: ['top', 'svc'], kind: :type_changed,
                         before: a_hash_including('host' => '10.0.0.2'), after: true)
      )
      # The accumulated members of the repeated group remain in the source map.
      expect(session.result_at(1).source_map[:group_members]['svc'].keys)
        .to eq(%w[host port mode weight])
      expect(session.result.source_map[:top_level]['svc'][:kind]).to eq(:bare_flag)
      expect(session.result.source_map[:top_level]['svc'][:line]).to eq(bare_line)
    end

    it 'rejects a later same-name group header with the exact native error and dependency' do
      session = ParseConfig::Editor.new(padded_repeat_doc)
      weight_line = line_number(session.text, 'weight = 5')
      bare_line = weight_line + 1
      session.insert_line_after(weight_line, 'svc')

      header_line = session.lines.size + 1
      session.append_line('[svc]')
      result = session.append_line('host = 10.0.0.3')

      expect(result.error?).to be(true)
      diagnostic = result.diagnostic
      expect(diagnostic.code).to eq(:type_conflict)
      expect(diagnostic.native_error_class).to eq('ArgumentError')
      expect(diagnostic.lineno).to eq(header_line)
      expect(diagnostic.source_line).to eq('[svc]')
      expect(diagnostic.message).to eq('svc already exists, and is of different type!')
      expect(diagnostic.depends_on.map(&:lineno)).to eq([bare_line])
      expect(diagnostic.depends_on.first.kind).to eq(:bare_flag)
      expect(diagnostic.depends_on.first.source_line).to eq('svc')
      expect(result.report.diagnostic_scope.scope).to eq('svc')
      expect(result.report.diagnostic_scope.start_line).to eq(header_line)

      # The native reader rejects the same complete buffer with the same error.
      expect { native_parse(session.text) }.to raise_error(
        ArgumentError, 'svc already exists, and is of different type!'
      )

      # The previous successful parse (bare-flag override version) stays viewable.
      expect(session.last_good.version).to eq(2)
      expect(session.last_good.ok?).to be(true)
      expect(session.last_good['svc']).to eq(true)
      expect(session.result_at(3).error?).to be(true)
      expect(session.result_at(3).diagnostic.source_location[:line]).to eq(header_line)
    end
  end

  describe 'tail edit locality' do
    it 're-parses only the tail segment for a separator/quote/comment modification' do
      session = ParseConfig::Editor.new(padded_repeat_doc)
      total_lines = session.lines.size
      tail_header = line_number(session.text, '[tail]')
      tail_size = total_lines - tail_header + 1
      note_line = line_number(session.text, 'note = old-note')

      result = session.replace_line(note_line, 'note = "k=v" # 尾注释')

      expect(result.ok?).to be(true)
      expect_native_parity(session)
      # Native keeps the trailing comment literally and does not strip the
      # outer quotes because the whole value is not quote-wrapped.
      expect(session['tail']['note']).to eq('"k=v" # 尾注释')

      ledger = result.report.read_ledger
      expect(ledger[:total_lines]).to eq(total_lines)
      expect(result.report.reread_segments.map(&:scope)).to eq(['tail'])
      expect(result.report.reread_segments.first.start_line).to eq(tail_header)
      expect(ledger[:lines_reread]).to eq(tail_size)
      expect(ledger[:lines_reused]).to eq(total_lines - tail_size)
      expect(result.report.reused_segments.map(&:scope)).to contain_exactly(
        nil, 'sys', 'net', 'svc', 'svc'
      )
    end

    it 'honors separator characters inside quoted values' do
      session = ParseConfig::Editor.new(padded_repeat_doc)
      token_line = line_number(session.text, 'token = old-token')

      result = session.replace_line(token_line, 'token = "a=b=c"')

      expect(result.ok?).to be(true)
      expect_native_parity(session)
      expect(session['tail']['token']).to eq('a=b=c')
      expect(result.report.reread_segments.map(&:scope)).to eq(['tail'])
    end
  end

  describe 'line syntactic identity changes' do
    it 'turns a group header into a bare flag and re-predicts the following scope' do
      text = <<~CONF
        [keep]
        a = 1
        [turn]
        b = 2
        c = 3
        [after]
        d = 4
      CONF
      session = ParseConfig::Editor.new(text)
      turn_line = line_number(session.text, '[turn]')

      result = session.replace_line(turn_line, 'turn')

      expect(result.ok?).to be(true)
      expect_native_parity(session)
      expect(session['turn']).to eq(true)
      expect(session.groups).to eq(%w[keep after])
      # The orphaned assignments now belong to the previous open scope [keep],
      # exactly as the native cursor behaves once the header disappears.
      expect(session['keep']).to eq('a' => '1', 'b' => '2', 'c' => '3')
      expect(session['after']).to eq('d' => '4')

      affected = result.report.affected_scopes.map { |s| [s.scope, s.start_line, s.end_line] }
      expect(affected).to include(['keep', 1, turn_line + 2])
    end

    it 'turns an assignment into a comment and removes the key on the next candidate' do
      text = "keep = 1\ngone = secret\n# other\n[g]\nx = 1\n"
      session = ParseConfig::Editor.new(text)
      gone_line = line_number(session.text, 'gone = secret')

      result = session.replace_line(gone_line, '# gone = secret')

      expect(result.ok?).to be(true)
      expect_native_parity(session)
      expect(session.params.key?('gone')).to be(false)
      expect(session['keep']).to eq('1')
      removed = result.report.effective_changes.find { |c| c[:path] == ['top', 'gone'] }
      expect(removed[:kind]).to eq(:key_removed)
    end

    it 'mirrors naive separator splitting for a custom separator with quotes' do
      text = "[dbg]\nurl = \"http://example\"\nclock = 12:30\n"
      session = ParseConfig::Editor.new(text, separator: ':')
      expect(session.current.ok?).to be(true)
      expect_native_parity(session)

      clock_line = line_number(session.text, 'clock = 12:30')
      session.replace_line(clock_line, 'clock = "12:30"')
      expect(session.current.ok?).to be(true)
      expect_native_parity(session)
      expect(session.report.reread_segments.map(&:scope)).to eq(['dbg'])
    end

    it 'supports custom comment markers' do
      text = "// line comment\nkey = value\n[g] // header comment\nx = 1\n"
      session = ParseConfig::Editor.new(text, comments: ['//', '#', ';'])
      expect(session.current.ok?).to be(true)
      expect_native_parity(session)
      expect(session['key']).to eq('value')
      expect(session['g']).to eq('x' => '1')
    end
  end

  describe 'late conflict, version review and undo' do
    it 'surfaces an early edit causing a very late type conflict and restores via undo' do
      session = ParseConfig::Editor.new(late_conflict_doc)
      comment_line = line_number(session.text, '# reserved ledger slot')
      ledger_header = line_number(session.text, '[ledger]')
      expect(session.result_at(1).ok?).to be(true)
      expect(session.result_at(1)['ledger'].keys).to eq(%w[retention path])

      conflict = session.replace_line(comment_line, 'ledger')
      expect(conflict.error?).to be(true)
      diagnostic = conflict.diagnostic
      expect(diagnostic.code).to eq(:type_conflict)
      expect(diagnostic.lineno).to eq(ledger_header)
      expect(diagnostic.source_line).to eq('[ledger]')
      expect(diagnostic.depends_on.map(&:lineno)).to eq([comment_line])
      expect(diagnostic.depends_on.first.source_line).to eq('ledger')
      expect(diagnostic.actual_type).to eq('TrueClass')
      expect(conflict.report.diagnostic_scope.label).to eq("[ledger]@L#{ledger_header}")

      expect { native_parse(session.text) }.to raise_error(ArgumentError, /different type/)
      expect(session.last_good.version).to eq(1)
      expect(session.result_at(2).diagnostic.to_h[:source]).to include(line: ledger_header)

      restored = session.undo
      expect(restored.version).to eq(3)
      expect(restored.ok?).to be(true)
      expect(restored.lines[comment_line - 1]).to eq('# reserved ledger slot')
      expect_native_parity(session)

      v1 = session.result_at(1)
      v3 = session.result_at(3)
      expect(v3.params).to eq(v1.params)
      expect(v3.groups).to eq(v1.groups)
      expect(v3.params.keys).to eq(v1.params.keys)
      expect(v3.source_map[:group_headers]['ledger'].first[:line]).to eq(ledger_header)
      expect(v3.source_map[:group_members]['ledger']['retention'][:line]).to eq(ledger_header + 1)

      versions = session.versions
      expect(versions.map { |v| [v[:version], v[:status]] }).to eq([[1, :ok], [2, :error], [3, :ok]])
      expect(versions[1][:diagnostic_line]).to eq(ledger_header)

      redone = session.redo
      expect(redone.version).to eq(4)
      expect(redone.error?).to be(true)
      expect(redone.diagnostic.lineno).to eq(ledger_header)
      undone_again = session.undo
      expect(undone_again.version).to eq(5)
      expect(undone_again.ok?).to be(true)
      expect_native_parity(session)
    end
  end

  describe 'insertion and scope reconnection' do
    it 'predicts new scope and remaps cached segment source positions after insertion' do
      text = "[alpha]\na = 1\n[beta]\nb = 2\n"
      session = ParseConfig::Editor.new(text)
      beta_header = line_number(session.text, '[beta]')

      result = session.insert_line_before(beta_header, '[gamma]')

      expect(result.ok?).to be(true)
      expect_native_parity(session)
      expect(session.groups).to eq(%w[alpha gamma beta])
      expect(session['alpha']).to eq('a' => '1')
      expect(session['gamma']).to eq({})
      expect(session['beta']).to eq('b' => '2')

      expect(result.report.reread_segments.map(&:scope)).to eq(['gamma'])
      beta_result = session.result.source_map[:group_members]['beta']
      expect(beta_result['b'][:line]).to eq(beta_header + 2)
      expect(session.result.source_map[:group_headers]['beta'].first[:line]).to eq(beta_header + 1)
    end

    it 'supports the whole-buffer update entry with diff-localized ranges' do
      session = ParseConfig::Editor.new("[g]\na = 1\n")
      new_text = "[g]\na = 2\nb = 3\n"
      result = session.update_text(new_text)
      expect(result.ok?).to be(true)
      expect_native_parity(session)
      expect(session['g']).to eq('a' => '2', 'b' => '3')
      expect(result.change.kind).to eq(:text)
    end
  end

  describe 'randomized differential fuzz' do
    it 'always matches a native full re-read or reproduces the native error' do
      rng = Random.new(20261207)
      base = <<~CONF
        # base template
        top_one = value-one
        top_two = value-two
        flaggy
        [sys]
        level = info
        [net]
        iface = eth0
        mtu = 1500
        [svc]
        host = 10.0.0.1
        port = 8080
        [svc]
        host = 10.0.0.2
        weight = 5
        svc
        [tail]
        note = "quoted=x"
      CONF
      session = ParseConfig::Editor.new(base)
      line_pool = [
        '# a comment', '; another comment', '', 'plain_bare_flag',
        'top_one = edited-value', 'top_new = fresh',
        '[sys]', '[svc]', '[newgroup]', 'svc', 'flaggy',
        'host = 10.0.0.9', 'port = 9090', 'weight = 9',
        'note = "a=b" # trailing', 'key-with-dash = v'
      ]

      80.times do |step|
        operation = rng.rand(4)
        current_size = session.lines.size
        anchor = rng.rand(1..current_size)

        case operation
        when 0
          session.replace_line(anchor, line_pool[rng.rand(line_pool.size)])
        when 1
          session.insert_line_after(anchor, line_pool[rng.rand(line_pool.size)])
        when 2
          session.delete_line(anchor) if current_size > 1
        when 3
          session.insert_line_before(anchor, line_pool[rng.rand(line_pool.size)])
        end

        text = session.text
        native_error = nil
        native = begin
          native_parse(text)
        rescue StandardError => error
          native_error = error
          nil
        end

        if native_error
          expect(session.current.error?).to be(true),
                                           "step #{step}: native #{native_error.class} but session ok"
          expect(session.diagnostic.message).to eq(native_error.message),
                                                 "step #{step}: message mismatch"
        else
          issues = ParseConfig::Editor.discrepancies(session.current, native)
          expect(issues).to eq([]), -> { "step #{step} op=#{operation} anchor=#{anchor}:\n#{issues.join("\n")}\nTEXT:\n#{text}" }
        end
      end
    end
  end
end
