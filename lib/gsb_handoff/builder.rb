# frozen_string_literal: true

require 'fileutils'
require 'json'

module GsbHandoff
  BINDINGS_FORMAT = 'gsb-cookiestxt-bindings/1'
  FIXTURE_DIR = File.expand_path('../../fixtures/gsb-handoff', __dir__)

  # Generates the self-contained synthetic fixture package:
  #
  #   <root>/handoff/cookies.txt            standard native cookies.txt
  #   <root>/handoff/cookies.unvisited.txt  byte-identical pristine copy
  #   <root>/bindings.json                  occurrence/byte binding manifest
  #   <root>/permissions.json               two-layer permit registry
  #   <root>/shifts.json                    shifts with native-derived expectations
  #   <root>/scenario.json                  narrative constants and counts
  class Builder
    attr_reader :root, :clock

    def initialize(root = FIXTURE_DIR)
      @root = File.expand_path(root)
      @clock = Clock.new(Scenario::CLOCK_ANCHOR_UNIX)
    end

    def build
      FileUtils.mkdir_p(File.join(@root, 'handoff'))
      FileUtils.mkdir_p(File.join(@root, 'out'))

      cookies_path = File.join(@root, 'handoff', 'cookies.txt')
      unvisited_path = File.join(@root, 'handoff', 'cookies.unvisited.txt')

      jar = build_ground_truth_jar
      jar.save(cookies_path, :cookiestxt)
      FileUtils.cp(cookies_path, unvisited_path)

      document = HandoffDocument.new(cookies_path, clock: @clock)
      scan = document.scan
      emitted = jar.each.to_a
      if emitted.size != scan.size
        raise "record count mismatch: file has #{scan.size} records, jar emitted #{emitted.size}"
      end

      id_to_record = {}
      binding_records = scan.records.each_with_index.map do |binding, index|
        cookie = emitted[index]
        fixture_id = cookie.instance_variable_get(:@gsb_fixture_id)
        id_to_record[fixture_id] = binding.record_no
        spec = Scenario.record_by_id(fixture_id)
        binding.to_h.merge(
          'fixture_id' => fixture_id,
          'precise' => precise_truth(spec, cookie)
        )
      end

      write_json(File.join(@root, 'bindings.json'), {
        'format' => BINDINGS_FORMAT,
        'standard_file' => 'handoff/cookies.txt',
        'unvisited_copy' => 'handoff/cookies.unvisited.txt',
        'file_sha256' => scan.file_sha256,
        'file_bytes' => scan.file_bytes,
        'clock_anchor_unix' => Scenario::CLOCK_ANCHOR_UNIX,
        'record_count' => scan.size,
        'records' => binding_records,
      })

      write_json(File.join(@root, 'permissions.json'), build_permissions(id_to_record))
      write_json(File.join(@root, 'shifts.json'), build_shifts(id_to_record))
      write_json(File.join(@root, 'scenario.json'), build_scenario_metadata(scan.size))

      {
        root: @root,
        records: scan.size,
        permits: Scenario.permit_specs.size,
        shifts: Scenario.shift_specs.size,
        cookies: cookies_path,
      }
    end

    private

    def build_ground_truth_jar
      jar = HTTP::CookieJar.new(store: :hash, gc_threshold: HandoffDocument::GC_THRESHOLD)
      Scenario.records.each do |spec|
        jar.add(cookie_for(spec))
      end
      jar
    end

    def cookie_for(spec)
      cookie = HTTP::Cookie.new(
        spec[:name],
        spec[:value],
        domain: spec[:domain],
        for_domain: spec[:for_domain],
        path: spec[:path],
        secure: spec.fetch(:secure, false),
        httponly: spec.fetch(:httponly, false)
      )
      cookie.created_at = @clock.at(spec[:created_at])
      if spec[:expires_at]
        cookie.expires = @clock.at(spec[:expires_at])
      elsif spec[:max_age]
        cookie.max_age = Integer(spec[:max_age])
      end
      cookie.instance_variable_set(:@gsb_fixture_id, spec[:id])
      cookie
    end

    def precise_truth(spec, cookie)
      truth = { 'created_at' => spec[:created_at] }
      truth['max_age'] = spec[:max_age] if spec[:max_age]
      truth['expires_at'] = @clock.decimal_of(cookie.expires) if cookie.expires
      truth
    end

    def build_permissions(id_to_record)
      permits = Scenario.permit_specs.map.with_index do |spec, seq_index|
        entries = spec[:entries].map do |entry|
          {
            'record_no' => id_to_record.fetch(entry[:ref]),
            'field' => entry[:field],
            'value' => entry[:value],
          }
        end
        permit = {
          'seq' => seq_index + 1,
          'id' => spec[:id],
          'kind' => spec[:kind],
          'cost' => spec[:cost],
          'entries' => entries,
        }
        permit['note'] = spec[:note] if spec[:note]
        permit
      end
      {
        'format' => PERMISSIONS_FORMAT,
        'clock_anchor_unix' => Scenario::CLOCK_ANCHOR_UNIX,
        'registration_order' => 'array order; seq is 1-based',
        'permits' => permits,
      }
    end

    def build_shifts(id_to_record)
      truth_overrides = {}
      Scenario.records.each do |spec|
        record_no = id_to_record.fetch(spec[:id])
        truth_overrides[[record_no, 'created_at']] = spec[:created_at]
        cookie = cookie_for(spec)
        if cookie.expires
          truth_overrides[[record_no, 'expires_at']] = @clock.decimal_of(cookie.expires)
        end
      end

      store = DocumentStore.new(base_dir: @root, clock: @clock)
      replay = Replay.new(clock: @clock, document_store: store)

      shifts = Scenario.shift_specs.map do |spec_hash|
        shift_def = ShiftDefinition.from_hash(spec_hash)
        report = replay.run_shift(shift_def, truth_overrides)

        steps = spec_hash['steps'].each_with_index.map do |step_hash, index|
          refs = report.step_reports[index].actual_refs
          step = step_hash.dup
          step['expect'] = { 'order' => refs }
          step
        end

        spec_hash.merge('steps' => steps)
      end

      {
        'format' => SHIFTS_FORMAT,
        'clock_anchor_unix' => Scenario::CLOCK_ANCHOR_UNIX,
        'shifts' => shifts,
      }
    end

    def build_scenario_metadata(record_count)
      {
        'question_id' => 'GSB1109-PERSONAL-60100',
        'description' => 'Synthetic offline CookieJar cookies.txt handoff and multi-shift outbound audit',
        'clock_anchor_unix' => Scenario::CLOCK_ANCHOR_UNIX,
        'record_count' => record_count,
        'permit_count' => Scenario.permit_specs.size,
        'routine_record_count' => Scenario.routine_records.size,
        'revocation_permit' => Scenario::REVOCATION_PERMIT,
        'canonical' => {
          'A' => {
            'fixture_id' => Scenario::A_ID,
            'created_at' => '100.5',
            'max_age' => 3,
            'true_expires_at' => '103.5',
            'file_expires_integer_offset' => '103',
            'scope' => { 'name' => 'pair', 'domain' => 'g1-parent.gsb', 'for_domain' => true, 'path' => '/' },
          },
          'B' => {
            'fixture_id' => Scenario::B_ID,
            'created_at' => '101.5',
            'value_sorts_before_A' => true,
            'scope' => { 'name' => 'pair', 'domain' => 'child.g1-parent.gsb', 'for_domain' => false, 'path' => '/' },
          },
          'acceptance' => [
            { 'at' => '102.00', 'url' => Scenario::G1_CHILD_URL, 'expected_order_ids' => %w[A B] },
            { 'at' => '103.25', 'url' => Scenario::G1_CHILD_URL, 'A_present' => true },
            { 'at' => '103.50', 'url' => Scenario::G1_CHILD_URL, 'A_present' => false },
          ],
        },
      }
    end

    def write_json(path, data)
      File.write(path, JSON.pretty_generate(data) + "\n", encoding: 'utf-8')
    end
  end
end
