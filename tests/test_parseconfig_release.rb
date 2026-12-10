require 'rspec'
require 'tmpdir'
require '../lib/parseconfig.rb'
require '../lib/parseconfig_release.rb'

describe 'ParseConfig BOM handling' do
  let(:tmp_dir) { File.join(__dir__, 'tmp').tap { |dir| Dir.mkdir(dir) unless Dir.exist?(dir) } }
  let(:bom) { ParseConfigRelease::BOM }

  def read(text, separator)
    path = File.join(tmp_dir, "bom-#{separator == '=' ? 'eq' : 'colon'}-#{object_id}.conf")
    File.write(path, text)
    ParseConfig.new(path, separator)
  ensure
    File.delete(path) if path && File.exist?(path)
  end

  it 'strips a UTF-8 BOM from a standalone material on both cabinets' do
    expect(read(bom + "a = 1\n", '=').params).to eq('a' => '1')
    expect(read(bom + "a: 1\n", ':').params).to eq('a' => '1')
  end

  it 'strips a BOM from a material embedded between release lines' do
    text = "head = 0\n" + bom + "a = 1\n[tail]\nk = v\n"
    expect(read(text, '=').params).to eq(
      'head' => '0', 'a' => '1', 'tail' => { 'k' => 'v' }
    )

    colon_text = "head: 0\n" + bom + "a: 1\n"
    expect(read(colon_text, ':').params).to eq('head' => '0', 'a' => '1')
  end

  it 'leaves the stored source bytes untouched' do
    path = File.join(tmp_dir, 'immutable.conf')
    File.write(path, bom + "a = 1\n")
    ParseConfig.new(path, '=')
    expect(File.binread(path).bytes.first(3)).to eq([0xEF, 0xBB, 0xBF])
  ensure
    File.delete(path) if path && File.exist?(path)
  end
end

describe ParseConfigRelease do
  let(:tmp_dir) { File.join(__dir__, 'tmp').tap { |dir| Dir.mkdir(dir) unless Dir.exist?(dir) } }
  let(:bom) { ParseConfigRelease::BOM }

  let(:materials) do
    {
      base:  ParseConfigRelease::Material.new(id: :base, raw: '[base]'),
      relay: ParseConfigRelease::Material.new(id: :relay, raw: '[relay]'),
      zone:  ParseConfigRelease::Material.new(id: :zone, raw: '[zone]'),
      rpk:   ParseConfigRelease::Material.new(id: :rpk, raw: 'rp = 1'),
      cpk:   ParseConfigRelease::Material.new(id: :cpk, raw: 'cp: 9'),
      alarm: ParseConfigRelease::Material.new(id: :alarm, raw: 'alarm: heat'),
      bom:   ParseConfigRelease::Material.new(id: :bom, raw: bom + 'sn = 42'),
    }
  end

  # relay opens a group for the '=' cabinet but stays inline for the ':' one.
  let(:release_a) do
    ParseConfigRelease::Release.new('rA', [
      ParseConfigRelease::Occurrence.new(:base, '=' => :header, ':' => :header),
      ParseConfigRelease::Occurrence.new(:relay, '=' => :header, ':' => :inline),
      ParseConfigRelease::Occurrence.new(:rpk),
      ParseConfigRelease::Occurrence.new(:cpk),
      ParseConfigRelease::Occurrence.new(:alarm),
      ParseConfigRelease::Occurrence.new(:bom),
    ])
  end

  # The same alarm material recurs here; sheet order differs from rA.
  let(:release_b) do
    ParseConfigRelease::Release.new('rB', [
      ParseConfigRelease::Occurrence.new(:base, '=' => :header, ':' => :header),
      ParseConfigRelease::Occurrence.new(:alarm),
      ParseConfigRelease::Occurrence.new(:zone, '=' => :header, ':' => :header),
    ])
  end

  describe ParseConfigRelease::Material do
    it 'exposes BOM and group-header identity from the raw bytes' do
      expect(materials[:bom].bom?).to be(true)
      expect(materials[:relay].header_like?).to be(true)
      expect(materials[:alarm].header_like?).to be(false)
    end
  end

  describe ParseConfigRelease::Manifest do
    it 'always approves the signed raw text and lists sheet alternatives' do
      manifest = ParseConfigRelease::Manifest.new(alarm: ['alarm'])
      expect(manifest.approved?(materials[:alarm], 'alarm: heat')).to be(true)
      expect(manifest.approved?(materials[:alarm], 'alarm')).to be(true)
      expect(manifest.approved?(materials[:alarm], 'alarm = heat')).to be(false)
      expect(manifest.options_for(materials[:alarm])).to eq(['alarm: heat', 'alarm'])
    end
  end

  describe 'real cabinet readbacks' do
    it 'reads the same source into different groups, pairs and bare alarms' do
      manifest = ParseConfigRelease::Manifest.new
      eq_reader = ParseConfigRelease::CabinetReader.new('=', dir: tmp_dir)
      colon_reader = ParseConfigRelease::CabinetReader.new(':', dir: tmp_dir)
      choices = materials.transform_values(&:raw)

      eq_back = eq_reader.read('rA', release_a.build_signed_text(materials, manifest, '=', choices))
      colon_back = colon_reader.read('rA', release_a.build_signed_text(materials, manifest, ':', choices))

      # '=' cabinet: relay opens a group, colon-style alarm stays a bare boolean.
      expect(eq_back.groups).to eq(['base', 'relay'])
      expect(eq_back.group_ownership['rp']).to eq('relay')
      expect(eq_back.bare_alarms).to include('alarm: heat', 'cp: 9')

      # ':' cabinet: relay stays inline, the signed '=' line becomes bare text
      # and the alarm becomes a key/value pair.
      expect(colon_back.groups).to eq(['base'])
      expect(colon_back.bare_alarms).to include('rp = 1', 'sn = 42')
      expect(colon_back.key_values).to include('alarm' => 'heat', 'cp' => '9')
    end
  end

  describe 'a common legal publication' do
    let(:manifest) do
      ParseConfigRelease::Manifest.new(
        { alarm: ['alarm = heat', 'alarm'] },
        '=' => { 'rA' => { bare: ['alarm'] }, 'rB' => { bare: ['alarm'] } },
        ':' => { 'rA' => { bare: ['alarm'] }, 'rB' => { bare: ['alarm'] } }
      )
    end
    let(:planner) { ParseConfigRelease::Planner.new(materials, [release_a, release_b], manifest, dir: tmp_dir) }

    it 'picks the minimum-quota publication and reports groups and alarm types' do
      result = planner.resolve
      expect(result[:status]).to eq(:common)
      expect(result[:choices][:alarm]).to eq('alarm')
      # One global alarm line edit, plus the relay seam deviating from the
      # signed inline seam on the ':' cabinet.
      expect(result[:quota]).to eq(2)

      result[:cabinets].each do |_cabinet, releases|
        releases.each { |summary| expect(summary[:bare_alarms]).to include('alarm') }
      end
    end

    it 'emits cabinet-independent bytes for a shared proposal' do
      proposal = ParseConfigRelease::Proposal.new(
        materials.transform_values(&:raw), ['rA', 1] => :header
      )
      bytes = planner.shared_bytes(proposal)
      expect(bytes['rA']).to include("[relay]\n")
      expect(bytes['rA']).to eq(release_a.build_text(
        materials, manifest, proposal.choices, { 1 => :header }
      ))
    end

    it 'charges one line edit even though the alarm occurs in two releases' do
      choices = materials.transform_values(&:raw).merge(alarm: 'alarm')
      expect(ParseConfigRelease::Proposal.new(choices).quota(materials, [release_a, release_b])).to eq(1)
    end

    it 'reflects a source edit in every occurrence that uses it' do
      choices = materials.transform_values(&:raw).merge(alarm: 'alarm')
      [release_a, release_b].each do |release|
        text = release.build_signed_text(materials, manifest, '=', choices)
        expect(text).to include("alarm\n")
      end
    end

    it 'rejects text that the manifest did not approve' do
      bad = materials.transform_values(&:raw).merge(alarm: 'alarm = sabotage')
      expect { release_a.build_text(materials, manifest, bad, { 1 => :header }) }
        .to raise_error(ParseConfigRelease::UnapprovedText)
    end
  end

  describe 'when no common publication exists' do
    let(:manifest) do
      ParseConfigRelease::Manifest.new(
        { alarm: ['alarm'] },
        '=' => { 'rA' => { own_groups: { 'rp' => 'relay' } } },
        ':' => { 'rA' => { own_groups: { 'cp' => 'base' } } }
      )
    end
    let(:planner) { ParseConfigRelease::Planner.new(materials, [release_a, release_b], manifest, dir: tmp_dir) }

    it 'names the source line, the seam conflict and the signed fields' do
      result = planner.resolve
      expect(result[:status]).to eq(:no_common)
      expect(result[:involved_materials]).to include(:alarm)
      expect(result[:seam_conflicts].first[:material_id]).to eq(:relay)
      expect(result[:affected_fields].map { |entry| entry[:cabinet] }).to eq(['=', ':'])
    end

    it 'keeps the previously legal releases readable on both cabinets' do
      result = planner.resolve
      expect(result[:still_readable]).to eq(
        '=' => ['rA', 'rB'],
        ':' => ['rA', 'rB']
      )
    end
  end

  describe 'shared publication seam side effects' do
    let(:small_materials) do
      {
        base:  ParseConfigRelease::Material.new(id: :base, raw: '[base]'),
        relay: ParseConfigRelease::Material.new(id: :relay, raw: '[relay]'),
        cpk:   ParseConfigRelease::Material.new(id: :cpk, raw: 'cp: 9'),
      }
    end
    let(:small_release) do
      ParseConfigRelease::Release.new('r', [
        ParseConfigRelease::Occurrence.new(:base, '=' => :header, ':' => :header),
        ParseConfigRelease::Occurrence.new(:relay, '=' => :header, ':' => :inline),
        ParseConfigRelease::Occurrence.new(:cpk),
      ])
    end

    it 'drops the shared bare alarm when the inline marker becomes a header' do
      manifest = ParseConfigRelease::Manifest.new
      choices = small_materials.transform_values(&:raw)
      reader = ParseConfigRelease::CabinetReader.new(':', dir: tmp_dir)

      signed = reader.read('r', small_release.build_signed_text(small_materials, manifest, ':', choices))
      expect(signed.bare_alarms).to include('relay')

      opened = reader.read('r', small_release.build_text(small_materials, manifest, choices, { 1 => :header }))
      expect(opened.bare_alarms).not_to include('relay')
      expect(opened.group_ownership['cp']).to eq('relay')
    end
  end

  describe 'incremental preview at scale' do
    it 're-reads only affected releases and stays under half the full re-issue work' do
      shared = ParseConfigRelease::Material.new(id: :shared, raw: 'shared = 1')
      big_manifest = ParseConfigRelease::Manifest.new(shared: ['shared: 1'])
      big_materials = { shared: shared }
      releases = Array.new(120) do |index|
        header = ParseConfigRelease::Material.new(id: "h#{index}".to_sym, raw: "[g#{index}]")
        key = ParseConfigRelease::Material.new(id: "k#{index}".to_sym, raw: "k#{index} = #{index}")
        big_materials[header.id] = header
        big_materials[key.id] = key
        occurrences = [
          ParseConfigRelease::Occurrence.new(header.id),
          ParseConfigRelease::Occurrence.new(key.id)
        ]
        occurrences << ParseConfigRelease::Occurrence.new(:shared) if index < 3
        ParseConfigRelease::Release.new("rel#{index}", occurrences)
      end

      planner = ParseConfigRelease::Planner.new(big_materials, releases, big_manifest, dir: tmp_dir)
      full = planner.full_read_cost
      incremental = planner.incremental_read_cost(:shared)

      expect(incremental * 2).to be < full

      before = planner.parse_count('=') + planner.parse_count(':')
      planner.incremental_read('=', :shared)
      planner.incremental_read(':', :shared)
      parses_done = planner.parse_count('=') + planner.parse_count(':') - before
      expect(parses_done).to eq(incremental)
      expect(releases.select { |release| release.includes?(:shared) }.size).to eq(3)
    end
  end
end
