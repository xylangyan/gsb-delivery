require_relative 'parseconfig'
require 'tmpdir'

# ParseConfigRelease models the two collection cabinets that share one set of
# collection rules but read different separators: the '=' cabinet and the ':'
# cabinet.
#
# Vocabulary used here maps to the shop-floor terms:
#
#   Material  - one immutable raw source line. Its bytes (including any UTF-8
#               BOM) are queryable and are never rewritten on disk.
#   Manifest  - the signed sheet. It lists, for every editable splice
#               boundary, the exact alternative texts that are approved, and
#               the per-cabinet group-seam decision signed for each
#               occurrence. Unapproved positions keep their signed raw text.
#   Release   - an ordered publication made of occurrences of materials. A
#               material may occur in several releases; the order in each is
#               decided by the signed sheet.
#   Readback  - what a real cabinet reports when it reads a built release,
#               obtained through ParseConfig with the cabinet's separator.
#
# All legality decisions are taken from real cabinet readbacks, never from a
# hand-rolled second parser.
module ParseConfigRelease
  BOM = "\uFEFF"
  CABINETS = ['=', ':'].freeze

  class Error < StandardError; end
  class UnapprovedText < Error; end

  # A single immutable source line. Only the manifest may approve alternative
  # texts for it; the raw bytes never change.
  Material = Struct.new(:id, :raw, keyword_init: true) do
    def bom?
      raw.start_with?(BOM)
    end

    def header_like?
      raw.match?(/\A\s*\[.+\]\s*\z/)
    end
  end

  # One placement of a material in a release. Each cabinet signed its own
  # seam for this occurrence: :header opens a group, :inline keeps the current
  # group. A shared publication must emit identical bytes to both cabinets, so
  # at issue time one seam is chosen for the occurrence; when the two signed
  # seams disagree, no single text can satisfy both.
  class Occurrence
    attr_reader :material_id, :signed

    def initialize(material_id, seams = {})
      @material_id = material_id
      @signed = CABINETS.each_with_object({}) do |cabinet, table|
        table[cabinet] = seams.fetch(cabinet, :header)
      end
    end

    def signed_seam(cabinet)
      @signed.fetch(cabinet, :header)
    end
  end

  # A cabinet-independent ordered list of occurrences. One material can occur
  # in several releases; ordering is fixed by the signed sheet.
  class Release
    attr_reader :name, :occurrences

    def initialize(name, occurrences)
      @name = name
      @occurrences = occurrences
    end

    def occurrence_ids
      @occurrences.map(&:material_id)
    end

    def includes?(material_id)
      occurrence_ids.include?(material_id)
    end

    # Signed seam for one cabinet at one occurrence index.
    def signed_seam(cabinet, index)
      @occurrences[index].signed_seam(cabinet)
    end

    # Header-like occurrence positions, the only positions where a seam change
    # is an admissible edit.
    def seam_positions(materials)
      @occurrences.each_index.select do |index|
        materials[@occurrences[index].material_id].header_like?
      end
    end

    # Occurrences whose two cabinets signed different seams. A shared
    # publication emits identical bytes, so each of these is a forced edit and
    # a potential conflict point.
    def seam_conflicts(materials)
      seam_positions(materials).each_with_object([]) do |index, out|
        occurrence = @occurrences[index]
        next if occurrence.signed.values.uniq.size == 1

        out << {
          release: name,
          index: index,
          material_id: occurrence.material_id,
          signed: occurrence.signed.dup
        }
      end
    end

    # Renders the concrete bytes both cabinets read. `choices` maps material
    # id to the text currently selected; `seam_overrides` maps occurrence
    # index to the one globally chosen :header/:inline seam. The manifest
    # gates every text. Identical bytes are emitted regardless of cabinet.
    def build_text(materials, manifest, choices, seam_overrides = {})
      @occurrences.each_with_index.map do |occurrence, index|
        material = materials.fetch(occurrence.material_id)
        text = choices.fetch(material.id, material.raw)
        unless manifest.approved?(material, text)
          raise UnapprovedText, "#{text.inspect} is not approved for #{material.id}"
        end

        seam = seam_overrides.fetch(index) do
          chosen = occurrence.signed.values.uniq
          raise Error, "occurrence #{index} has disagreeing signed seams; a shared " \
                       "publication needs one explicit seam override" if chosen.size > 1

          chosen.first
        end
        render(text, material, seam)
      end.join("\n") + "\n"
    end

    # Renders this cabinet's own signed bytes, used only to prove the
    # previously legal publication stays readable. This is intentionally
    # cabinet-specific; a shared publication goes through build_text.
    def build_signed_text(materials, manifest, cabinet, choices)
      @occurrences.map do |occurrence|
        material = materials.fetch(occurrence.material_id)
        text = choices.fetch(material.id, material.raw)
        unless manifest.approved?(material, text)
          raise UnapprovedText, "#{text.inspect} is not approved for #{material.id}"
        end

        render(text, material, occurrence.signed_seam(cabinet))
      end.join("\n") + "\n"
    end

    private

    def render(text, material, seam)
      return text unless material.header_like?

      case seam
      when :header then text
      when :inline then text.gsub(/\A\s*\[|\]\s*\z/, '').strip
      else raise Error, "unknown seam #{seam.inspect}"
      end
    end
  end

  # What one cabinet reported for one release.
  Readback = Struct.new(:cabinet, :release_name, :params, :groups, keyword_init: true) do
    def key_values
      collect_pairs(params)
    end

    def bare_alarms
      params.select { |_key, value| value == true }.keys
    end

    # key name => group that currently owns it.
    def group_ownership
      owners = {}
      groups.each do |group|
        next unless params[group].is_a?(Hash)

        params[group].each_key { |key| owners[key] = group }
      end
      owners
    end

    private

    def collect_pairs(hash)
      hash.each_with_object({}) do |(key, value), out|
        if value.is_a?(Hash)
          out.merge!(collect_pairs(value))
        elsif value.is_a?(String)
          out[key] = value
        end
      end
    end
  end

  # The signed sheet.
  #
  # allowed_texts - material id => every alternative text approved at that
  #                 material's splice boundary. The signed raw text is always
  #                 approved even when absent from this list.
  # contracts     - cabinet => release name => requirements hash:
  #                    :own_groups  key => group the key must belong to
  #                    :bare        keys that must stay bare boolean alarms
  #                    :key_values  key => value the key must hold as a
  #                                 key/value pair (never a bare alarm)
  class Manifest
    attr_reader :allowed_texts, :contracts

    def initialize(allowed_texts = {}, contracts = {})
      @allowed_texts = allowed_texts.transform_values { |texts| Array(texts) }
      @contracts = contracts
    end

    def approved?(material, text)
      options_for(material).include?(text)
    end

    # Every text the sheet permits for one material, signed raw text first.
    def options_for(material)
      [material.raw, *@allowed_texts[material.id]].uniq
    end

    def legal?(cabinet, release, readback)
      requirements = @contracts.dig(cabinet, release.name) || {}
      owners = readback.group_ownership
      return false unless (requirements[:own_groups] || {}).all? do |key, group|
        owners[key] == group
      end
      return false unless (requirements[:bare] || []).all? do |key|
        readback.bare_alarms.include?(key)
      end
      return false unless (requirements[:key_values] || {}).all? do |key, value|
        readback.key_values[key] == value
      end

      true
    end

    def requirements_for(cabinet, release_name)
      @contracts.dig(cabinet, release_name) || {}
    end
  end

  # Drives the real ParseConfig class for one cabinet and counts parses, so
  # incremental previews can prove they do less work than a full re-issue.
  class CabinetReader
    attr_reader :parse_count, :cabinet

    def initialize(cabinet, dir: Dir.tmpdir)
      raise ArgumentError, "unknown cabinet #{cabinet}" unless CABINETS.include?(cabinet)

      @cabinet = cabinet
      @dir = dir
      @parse_count = 0
    end

    def read(release_name, text)
      @parse_count += 1
      path = File.join(@dir, "release-#{cabinet_tag}-#{object_id}-#{@parse_count}.conf")
      File.write(path, text)
      config = ParseConfig.new(path, @cabinet)
      Readback.new(
        cabinet: @cabinet,
        release_name: release_name,
        params: deep_copy(config.params),
        groups: config.groups.dup
      )
    ensure
      File.delete(path) if path && File.exist?(path)
    end

    private

    def cabinet_tag
      @cabinet == '=' ? 'eq' : 'colon'
    end

    def deep_copy(value)
      case value
      when Hash then value.transform_values { |item| deep_copy(item) }
      when Array then value.map { |item| deep_copy(item) }
      else value.dup rescue value
      end
    end
  end

  # One concrete proposal: a global per-material text choice plus, per release
  # and occurrence, the single seam the shared publication emits. A material
  # text change is global because one source edit must reflect in every
  # occurrence that uses that source.
  class Proposal
    attr_reader :choices, :seam_overrides

    def initialize(choices, seam_overrides = {})
      @choices = choices
      @seam_overrides = seam_overrides
    end

    # One line edit counts once even if the material recurs in both releases.
    # A seam change is charged per cabinet whose signed seam differs from the
    # seam the shared publication actually emits.
    def quota(materials, releases)
      line_edits = @choices.count { |id, text| materials[id].raw != text }
      seam_edits = @seam_overrides.sum do |(release_name, index), chosen|
        release = releases.find { |item| item.name == release_name }
        CABINETS.count { |cabinet| release.signed_seam(cabinet, index) != chosen }
      end
      line_edits + seam_edits
    end
  end

  # Chooses the common legal publication. Candidate texts are restricted to
  # manifest-approved options; legality is judged separately by each real
  # cabinet.
  class Planner
    def initialize(materials, releases, manifest, dir: Dir.tmpdir)
      @materials = materials
      @releases = releases
      @manifest = manifest
      @dir = dir
      @readers = CABINETS.to_h { |cabinet| [cabinet, CabinetReader.new(cabinet, dir: dir)] }
    end

    def materials
      @materials
    end

    def parse_count(cabinet)
      @readers[cabinet].parse_count
    end

    def signed_choices
      @materials.transform_values(&:raw)
    end

    # Every admissible proposal, cheapest first. Text options come from the
    # manifest and are global per material; each header-like occurrence keeps
    # its signed seam when both cabinets agree, otherwise one shared seam is
    # selected explicitly.
    def candidate_proposals
      ids = @materials.keys
      text_options = ids.map { |id| @manifest.options_for(@materials[id]) }
      text_combos = cartesian(text_options).map { |combo| ids.zip(combo).to_h }

      seam_options = @releases.flat_map do |release|
        release.seam_positions(@materials).map do |index|
          key = [release.name, index]
          [[key, :header], [key, :inline]]
        end
      end

      seam_combos = cartesian(seam_options).map(&:to_h)

      text_combos.product(seam_combos).map do |choices, overrides|
        Proposal.new(choices, overrides)
      end.sort_by { |proposal| proposal.quota(@materials, @releases) }
    end

    # Returns the minimum-quota common legal publication, or a structured
    # explanation when no common publication exists.
    def resolve
      candidate_proposals.each do |proposal|
        per_cabinet = evaluate(proposal)
        next unless per_cabinet.values.all? { |entry| entry[:legal] }

        return {
          status: :common,
          choices: proposal.choices,
          seam_overrides: proposal.seam_overrides,
          quota: proposal.quota(@materials, @releases),
          cabinets: summarize(per_cabinet)
        }
      end

      explain_failure
    end

    # Rebuilds and reads every release for one cabinet, the full-cost path.
    def full_read(cabinet, proposal = Proposal.new(signed_choices))
      reader = @readers[cabinet]
      @releases.map do |release|
        reader.read(release.name, readable_text(release, cabinet, proposal))
      end
    end

    # Re-reads only the releases containing `changed_material_id`. A material
    # edit therefore costs one parse per affected release rather than a full
    # re-issue of every release.
    def incremental_read(cabinet, changed_material_id, proposal = Proposal.new(signed_choices))
      reader = @readers[cabinet]
      @releases.select { |release| release.includes?(changed_material_id) }.map do |release|
        reader.read(release.name, readable_text(release, cabinet, proposal))
      end
    end

    # Full re-issue work across both cabinets, measured in real cabinet parses.
    def full_read_cost
      @releases.size * CABINETS.size
    end

    # Incremental preview work for one material across both cabinets.
    def incremental_read_cost(changed_material_id)
      @releases.count { |release| release.includes?(changed_material_id) } * CABINETS.size
    end

    # The exact bytes a shared publication emits, per release. These do not
    # depend on the cabinet, which is what makes the publication shared.
    def shared_bytes(proposal)
      @releases.to_h do |release|
        overrides = shared_overrides(proposal, release)
        [release.name, release.build_text(@materials, @manifest, proposal.choices, overrides)]
      end
    end

    private

    def evaluate(proposal)
      CABINETS.each_with_object({}) do |cabinet, result|
        readbacks = full_read(cabinet, proposal)
        legal = readbacks.zip(@releases).all? do |readback, release|
          @manifest.legal?(cabinet, release, readback)
        end
        result[cabinet] = { legal: legal, readbacks: readbacks }
      end
    end

    def shared_overrides(proposal, release)
      proposal.seam_overrides.each_with_object({}) do |((release_name, index), seam), table|
        table[index] = seam if release_name == release.name
      end
    end

    # Shared candidates carry explicit global seams and emit identical bytes.
    # The empty proposal is the signed baseline, whose seams differ per
    # cabinet, so it is rendered through each cabinet's own signed bytes.
    def readable_text(release, cabinet, proposal)
      if proposal.seam_overrides.empty?
        release.build_signed_text(@materials, @manifest, cabinet, proposal.choices)
      else
        release.build_text(@materials, @manifest, proposal.choices, shared_overrides(proposal, release))
      end
    end

    def summarize(per_cabinet)
      per_cabinet.transform_values do |entry|
        entry[:readbacks].map do |readback|
          {
            release: readback.release_name,
            groups: readback.groups,
            key_values: readback.key_values,
            bare_alarms: readback.bare_alarms
          }
        end
      end
    end

    def explain_failure
      involved = @materials.keys.select { |id| @manifest.allowed_texts.key?(id) }
      seam_conflicts = @releases.flat_map { |release| release.seam_conflicts(@materials) }
      affected_fields = CABINETS.flat_map do |cabinet|
        @releases.map do |release|
          {
            cabinet: cabinet,
            release: release.name,
            requirements: @manifest.requirements_for(cabinet, release.name)
          }
        end
      end.reject { |entry| entry[:requirements].empty? }

      # Previously legal releases stay readable: prove the signed sheet still
      # parses on every cabinet.
      baseline = CABINETS.to_h do |cabinet|
        [cabinet, full_read(cabinet).map(&:release_name)]
      end

      {
        status: :no_common,
        involved_materials: involved,
        seam_conflicts: seam_conflicts,
        affected_fields: affected_fields,
        still_readable: baseline
      }
    end

    def cartesian(lists)
      return [[]] if lists.empty?

      lists.reduce([[]]) do |acc, list|
        acc.flat_map { |prefix| list.map { |option| prefix + [option] } }
      end
    end
  end
end
