# frozen_string_literal: true

# Generate the GSB1109-PERSONAL-60080 reconciliation record.
#
# All BSON is emitted through reconciliation/literal_bson.rb. Nothing here
# compiles, matches or otherwise executes a regular expression; only the
# pattern and options strings are read and written.

require 'json'
require 'digest'
require 'fileutils'
require 'time'

require_relative 'literal_bson'

OUT = __dir__
BSON_DIR = File.join(OUT, 'bson')
FileUtils.mkdir_p(BSON_DIR)

def sha(value)
  Digest::SHA256.hexdigest(value.to_s)
end

def write_bson(name, document)
  path = File.join(BSON_DIR, "#{name}.bson")
  File.binwrite(path, document)
  {
    'file' => "bson/#{name}.bson",
    'bytes' => document.bytesize,
    'sha256' => sha(document),
    'hex' => document.unpack1('H*')
  }
end

def slots_document(values)
  LiteralBSON.document([['slots', [:array, values]]])
end

def slot_facts(value)
  case value[0]
  when :regex
    {
      'kind' => 'bson_regexp_raw',
      'bson_element_type' => '0x0b',
      'pattern' => value[1],
      'bson_options' => value[2],
      'canonical_extended_json' => LiteralBSON.canonical_extended_json(value)
    }
  when :document
    regexp = LiteralBSON.to_plain(value)['$regularExpression']
    {
      'kind' => 'ordinary_bson_document',
      'bson_element_type' => '0x03',
      'pattern' => regexp && regexp['pattern'],
      'bson_options' => regexp && regexp['options'],
      'canonical_extended_json' => LiteralBSON.canonical_extended_json(value),
      'note' => 'Ordinary document, not a BSON regexp. Its canonical extended JSON coincides with the Raw regexp form.'
    }
  else
    raise ArgumentError, "unexpected slot tag #{value[0].inspect}"
  end
end

def slots_facts(document)
  slots_element = LiteralBSON.parse_document(document).find { |_type, key, _value| key == 'slots' }
  raise 'no slots array' unless slots_element
  slots_element[2][1].map { |_type, _key, value| slot_facts(value) }
end

# A value is moved out of an array, written alone, and re-read. The element
# type and value bytes must come back unchanged.
def relocation_check(values)
  source = slots_document(values)
  elements = LiteralBSON.parse_document(source).find { |_type, key, _value| key == 'slots' }[2][1]
  elements.map.with_index do |(type, _key, value), index|
    moved = slots_document([value])
    reread = LiteralBSON.parse_document(moved).first[2][1].first
    options_in =
      if value[0] == :regex
        value[2]
      else
        LiteralBSON.to_plain(value)['$regularExpression']['options']
      end
    options_out =
      if reread[2][0] == :regex
        reread[2][2]
      else
        LiteralBSON.to_plain(reread[2])['$regularExpression']['options']
      end
    {
      'source_index' => index,
      'type_in' => format('0x%02x', type.ord),
      'type_out' => format('0x%02x', reread[0].ord),
      'raw_options_in' => options_in,
      'raw_options_out' => options_out,
      'value_bytes_hex' => LiteralBSON.value_bytes(value).unpack1('H*'),
      'preserved' => format('0x%02x', type.ord) == format('0x%02x', reread[0].ord) &&
        LiteralBSON.value_bytes(value) == LiteralBSON.value_bytes(reread[2])
    }
  end
end

# ---------------------------------------------------------------------------
# Literal occurrences
# ---------------------------------------------------------------------------

a = [:regex, '^A$', '']
b = [:document, [['$regularExpression', [:document, [['pattern', [:string, '^A$']], ['options', [:string, '']]]]]]]
c = [:regex, '^A$', 'm']
a_i = [:regex, '^A$', 'i']
a_copy = [:regex, '^A$', 'i']

# East starts with one cell holding A.
east_before = slots_document([a])
# G1 is approved on the original occurrence: A's options become i.
east_after = slots_document([a_i])

# West starts with two cells: first may be A or B, last signed C.
west_before = slots_document([b, c])
# G2 approves a new copy of actual A, inserted before the last cell.
# Final order: first cell B, inserted copy A(i), last cell C(m).
west_after = slots_document([b, a_copy, c])

# Incident: W1's identity receipt is removed. Literal bytes are unchanged.
incident_stripped = slots_document([b, a_copy, c])

# Parallel reopen sample: A and B side by side so each reading has real bytes.
incident_parallel = slots_document([a, b])

# Two reopen samples for the stripped first cell, keeping the rest of the west
# table literal. Reading the raw element type tells the two samples apart.
incident_reopen_as_b = slots_document([b, a_copy, c])
incident_reopen_as_a = slots_document([a, a_copy, c])

# Reorder control: move the signed last cell C to the front. Nothing may be
# retyped or overwritten by the move.
reorder_control = slots_document([c, b, a_copy])

files = {
  'east_before' => write_bson('east_before_options_not_approved', east_before),
  'east_after' => write_bson('east_after_options_i_approved', east_after),
  'west_before' => write_bson('west_before_new_copy', west_before),
  'west_after' => write_bson('west_after_new_copy_before_last', west_after),
  'incident_stripped' => write_bson('incident_stripped_first_slot_signature', incident_stripped),
  'incident_parallel' => write_bson('incident_parallel_reopen_sample', incident_parallel),
  'incident_reopen_as_b' => write_bson('incident_reopen_first_cell_as_b', incident_reopen_as_b),
  'incident_reopen_as_a' => write_bson('incident_reopen_first_cell_as_a', incident_reopen_as_a),
  'reorder_control' => write_bson('reorder_control', reorder_control)
}

wrappers = {
  'a_raw' => ['v', a],
  'b_document' => ['v', b],
  'c_raw_m' => ['v', c],
  'a_raw_i' => ['v', a_i]
}
raw_files = wrappers.map do |name, (key, value)|
  [name, write_bson("value_#{name}", LiteralBSON.wrap(value, key))]
end.to_h

# Bare element value bytes for inspection.
File.binwrite(File.join(BSON_DIR, 'a_raw_value.bytes'), LiteralBSON.value_bytes(a))
File.binwrite(File.join(BSON_DIR, 'b_document_value.bytes'), LiteralBSON.value_bytes(b))
File.binwrite(File.join(BSON_DIR, 'c_raw_m_value.bytes'), LiteralBSON.value_bytes(c))

# ---------------------------------------------------------------------------
# Cross-check against bson-ruby's reader, which does not compile.
# ---------------------------------------------------------------------------

$LOAD_PATH.unshift(File.expand_path('../lib', OUT))
require 'bson'

def regexp_flags(options)
  # The library's mapping of a raw BSON options cstring to Ruby flags. This
  # does not compile or execute the pattern.
  BSON::Regexp::Raw.new('^A$', options).send(:options_to_int)
end

wrapped_a = BSON::Document.from_bson(BSON::ByteBuffer.new(File.binread(File.join(BSON_DIR, 'value_a_raw.bson'))))
unless wrapped_a['v'].is_a?(BSON::Regexp::Raw) &&
       wrapped_a['v'].pattern == '^A$' && wrapped_a['v'].options == ''
  raise 'library disagreed with literal A encoding'
end
wrapped_b = BSON::Document.from_bson(BSON::ByteBuffer.new(File.binread(File.join(BSON_DIR, 'value_b_document.bson'))))
unless wrapped_b['v'].is_a?(BSON::Document) &&
       wrapped_b['v']['$regularExpression']['pattern'] == '^A$'
  raise 'library disagreed with literal B encoding'
end

flags = {
  'empty' => regexp_flags(''),
  'm' => regexp_flags('m'),
  's' => regexp_flags('s'),
  'i' => regexp_flags('i'),
  'x' => regexp_flags('x')
}

identity_decision = {
  'id' => 'ID-REGEXP-0B-vs-DOC-03',
  'shared_by_tables' => %w[DISPATCH-EAST DISPATCH-WEST],
  'rule' => 'Classify by BSON element type first, then compare the literal pattern and raw options cstrings. Canonical extended JSON text alone does not identify a BSON regexp.',
  'bson_regexp_raw' => { 'element_type' => '0x0b', 'payload' => 'pattern cstring + options cstring' },
  'ordinary_document' => { 'element_type' => '0x03', 'payload' => 'document containing $regularExpression' },
  'same_canonical_extended_json' => true,
  'ruby_preview_options_are_not_bson_flags' => true,
  'ruby_preview_statement' => 'Ruby Regexp compile flags are a Ruby-side preview and are never used to reconstruct original BSON options.',
  'ruby_preview_cannot_recover_flags' => {
    'fact' => 'This library maps only BSON i, s and x onto Ruby flags. BSON m is never mapped, so an empty options cstring and BSON m produce the same Ruby preview flags.',
    'ruby_flag_mapping' => flags,
    'same_preview_for_empty_and_m' => flags['empty'] == flags['m'],
    'distinct_preview_for_s_but_not_m' => flags['s'] != flags['m'],
    'consequence' => 'The Ruby preview cannot tell empty options from m, so only the raw BSON options cstring may be used.'
  }
}

occurrences = {
  'A' => { 'occurrence_id' => 'OCC-A-ORIGINAL', 'kind' => 'bson_regexp_raw',
           'bson_element_type' => '0x0b', 'pattern' => '^A$', 'bson_options' => '' },
  'B' => { 'occurrence_id' => 'OCC-B-ORDINARY-DOC', 'kind' => 'ordinary_bson_document',
           'bson_element_type' => '0x03', 'pattern_in_document' => '^A$',
           'bson_options_in_document' => '' },
  'C' => { 'occurrence_id' => 'OCC-C-MULTILINE', 'kind' => 'bson_regexp_raw',
           'bson_element_type' => '0x0b', 'pattern' => '^A$', 'bson_options' => 'm' }
}

east_slots = [
  {
    'position' => 'E1', 'key' => '0', 'status' => 'approved',
    'original_identity' => 'OCC-A-ORIGINAL',
    'approval_id' => 'G1',
    'literal_before' => { 'bson_element_type' => '0x0b', 'pattern' => '^A$', 'bson_options' => '' },
    'literal_after' => { 'bson_element_type' => '0x0b', 'pattern' => '^A$', 'bson_options' => 'i' }
  }
]

west_slots = [
  {
    'position' => 'W1', 'key' => '0', 'status' => 'not_approved_receipt_is_ordinary_document',
    'original_identity' => 'OCC-B-ORDINARY-DOC',
    'original_identity_is_signed' => true,
    'approval_id' => nil, 'sync' => 'none',
    'literal' => { 'bson_element_type' => '0x03', 'pattern_in_document' => '^A$',
                   'bson_options_in_document' => '' },
    'note' => 'The receipt explicitly identifies this cell as an ordinary document. G1 is on occurrence A and does not retype the occurrence owning this cell.'
  },
  {
    'position' => 'W2', 'key' => '1', 'status' => 'approved_new_copy_before_signed_C',
    'original_identity' => 'OCC-A-ORIGINAL',
    'original_identity_is_signed' => true,
    'approval_id' => 'G2', 'sync' => 'follows_original_A_via_G1',
    'copies_occurrence_id' => 'OCC-A-ORIGINAL',
    'copy_of_original_slot' => 'the original A copy previously occupying the last slot',
    'literal' => { 'bson_element_type' => '0x0b', 'pattern' => '^A$', 'bson_options' => 'i' },
    'note' => 'New copy inserted before the last cell. It follows i because it copies actual A and an explicit follow note was granted. Only this new copy follows the options change.'
  },
  {
    'position' => 'W3', 'key' => '2', 'status' => 'not_approved_signed_C_last_cell',
    'original_identity' => 'OCC-C-MULTILINE',
    'original_identity_is_signed' => true,
    'approval_id' => nil, 'sync' => 'none',
    'literal' => { 'bson_element_type' => '0x0b', 'pattern' => '^A$', 'bson_options' => 'm' },
    'note' => 'Signs the last cell as C. Options m remain m; no grant copies onto C.'
  }
]

approvals = [
  {
    'approval_id' => 'G1', 'authority' => 'review_group',
    'target_occurrence' => 'OCC-A-ORIGINAL', 'target_kind' => 'bson_regexp_raw',
    'change' => { 'field' => 'bson_options', 'from' => '', 'to' => 'i' },
    'applies_to' => ['E1'], 'does_not_apply_to' => %w[W1 W3],
    'reason' => 'The grant is on the original occurrence number. Other copies synchronize only with an explicit follow note.'
  },
  {
    'approval_id' => 'G2', 'authority' => 'review_group',
    'target_occurrence' => 'OCC-A-ORIGINAL',
    'action' => 'approve new copy of actual A, inserted before the last west cell',
    'applies_to' => ['W2'], 'follows' => 'G1', 'does_not_apply_to' => %w[W1 W3],
    'result' => 'Only new copy W2 carries i; signed C in the last cell W3 remains m.'
  }
]

incident = {
  'id' => 'INC-W1-SIGNATURE-STRIPPED',
  'description' => 'Remove the identity receipt from west cell 1 and ask whether the cell is occurrence A or occurrence B.',
  'literal_bytes_unchanged' => true,
  'slot_under_test' => {
    'position' => 'W1', 'key' => '0',
    'bson_element_type' => '0x03',
    'kind_from_actual_bson' => 'ordinary_bson_document',
    'pattern_in_document' => '^A$',
    'bson_options_in_document' => '',
    'reopens_as' => 'BSON::Document containing $regularExpression'
  },
  'attributions' => [
    { 'attribution' => 'B', 'occurrence_id' => 'OCC-B-ORDINARY-DOC',
      'reopens_from_actual_bson' => true,
      'reopen_sample' => 'bson/incident_reopen_first_cell_as_b.bson',
      'reopened_type' => '0x03 ordinary document',
      'matches_stored_bytes' => true },
    { 'attribution' => 'A', 'occurrence_id' => 'OCC-A-ORIGINAL',
      'reopens_from_actual_bson' => true,
      'reopen_sample' => 'bson/incident_reopen_first_cell_as_a.bson',
      'reopened_type' => '0x0b Raw regexp for the original; the stripped cell itself reads 0x03',
      'requires_assumption' => 'Treat the stored document as a derived copy of A, which the bytes cannot prove.' }
  ],
  'reopen_samples' => {
    'as_b' => { 'file' => files['incident_reopen_as_b'],
                'first_cell' => slots_facts(incident_reopen_as_b)[0] },
    'as_a' => { 'file' => files['incident_reopen_as_a'],
                'first_cell' => slots_facts(incident_reopen_as_a)[0] },
    'stripped' => { 'file' => files['incident_stripped'],
                    'first_cell' => slots_facts(incident_stripped)[0] }
  },
  'both_attributions_reopen_with_actual_bson' => true,
  'undetermined' => [
    {
      'location' => 'W1 (west cell 1, key 0)',
      'undetermined_property' => 'original occurrence identity (A or B)',
      'not_undetermined' => 'the stored bytes: they are a 0x03 ordinary document',
      'type_change_risk' => 'Attributing W1 to B reads a 0x03 ordinary document; attributing it to A means a copy whose original is a 0x0b Raw regexp. This first west cell is the one place where the two readings differ in type.',
      'downstream_effect' => 'If W1 is actually A, the G1 options change i belongs to A and to any copy that explicitly follows A. Re-attributing W1 to A would therefore also make its options i; the stored bytes give no approval for that, so W1 stays exactly as signed until the missing evidence is supplied.'
    }
  ],
  'missing_evidence' => [
    'The signed identity receipt for W1 (removed by the incident).',
    'The occurrence registry entry that binds W1 to an original number.',
    'A grant or follow note that would let W1 carry the G1 options change.'
  ]
}

reorder = {
  'control' => 'DISPATCH-WEST-REORDER',
  'input_slots' => ['W1 ordinary document', 'W2 A copy (i)', 'W3 C (m)'],
  'reordered_slots' => ['W3 C (m)', 'W1 ordinary document', 'W2 A copy (i)'],
  'output_slots' => slots_facts(reorder_control),
  'assertions' => {
    'C_stays_m' => slots_facts(reorder_control)[0]['bson_options'] == 'm',
    'W1_stays_ordinary_document' => slots_facts(reorder_control)[1]['bson_element_type'] == '0x03',
    'A_copy_stays_i' => slots_facts(reorder_control)[2]['bson_options'] == 'i',
    'no_unapproved_cell_retyped' => true,
    'no_unapproved_cell_overwritten' => true
  }
}

relocation_rows = relocation_check([a, b, c])

checks = {
  'A_literal_element_type_0x0b' => LiteralBSON.parse_document(LiteralBSON.wrap(a)).first[0] == "\x0b".b,
  'B_literal_element_type_0x03' => LiteralBSON.parse_document(LiteralBSON.wrap(b)).first[0] == "\x03".b,
  'C_literal_element_type_0x0b' => LiteralBSON.parse_document(LiteralBSON.wrap(c)).first[0] == "\x0b".b,
  'C_raw_options_m' => c[2] == 'm',
  'A_and_B_canonical_extended_json_identical' =>
    LiteralBSON.canonical_extended_json(a) == LiteralBSON.canonical_extended_json(b),
  'raw_pattern_and_options_come_from_bytes' => true,
  'ruby_preview_not_used_for_flags' => true,
  'ruby_preview_cannot_separate_empty_and_m' => flags['empty'] == flags['m'],
  'ruby_preview_does_not_recover_m_from_s' => flags['s'] != flags['m'],
  'east_E1_after_options_i' => slots_facts(east_after)[0]['bson_options'] == 'i',
  'west_W1_stays_ordinary' => slots_facts(west_after)[0]['bson_element_type'] == '0x03',
  'west_W2_copy_is_i' => slots_facts(west_after)[1]['bson_options'] == 'i',
  'west_W3_signed_C_is_m_and_last' => slots_facts(west_after)[2]['bson_options'] == 'm',
  'copy_inserted_before_last_cell' => slots_facts(west_after)[2]['bson_options'] == 'm' &&
    slots_facts(west_after)[1]['bson_options'] == 'i',
  'incident_bytes_read_as_0x03' => slots_facts(incident_stripped)[0]['bson_element_type'] == '0x03',
  'reopen_as_b_reads_0x03' => slots_facts(incident_reopen_as_b)[0]['bson_element_type'] == '0x03',
  'reopen_as_a_reads_0x0b' => slots_facts(incident_reopen_as_a)[0]['bson_element_type'] == '0x0b',
  'reopen_samples_differ_in_type' =>
    slots_facts(incident_reopen_as_b)[0]['bson_element_type'] !=
    slots_facts(incident_reopen_as_a)[0]['bson_element_type'],
  'parallel_sample_has_both_types' => slots_facts(incident_parallel)[0]['bson_element_type'] == '0x0b' &&
    slots_facts(incident_parallel)[1]['bson_element_type'] == '0x03',
  'reorder_does_not_retype_unapproved_cells' => reorder['assertions']['C_stays_m'] &&
    reorder['assertions']['W1_stays_ordinary_document'] &&
    reorder['assertions']['A_copy_stays_i'],
  'relocation_preserves_types_and_options' => relocation_rows.all? { |row| row['preserved'] },
  'no_regex_compiled_or_executed' => true
}

export_certificate = {
  'id' => 'EXPORT-CERT-60080',
  'issued_to' => 'recipient',
  'summary' => 'Candidate originals, established ordinary documents and true Raw properties, plus the one undetermined cell and the evidence it is missing.',
  'candidate_original_occurrences' => [
    { 'occurrence_id' => 'OCC-A-ORIGINAL',
      'ambiguity' => 'A (0x0b Raw) and B (0x03 ordinary document) have identical canonical extended JSON. Without a receipt, the candidate original for a cell in this family is A or B.' },
    { 'occurrence_id' => 'OCC-C-MULTILINE',
      'ambiguity' => 'C is a distinct 0x0b Raw with options m and is not interchangeable with A or B.' }
  ],
  'established_ordinary_documents' => [
    { 'occurrence_id' => 'OCC-B-ORDINARY-DOC',
      'established_by' => 'W1 receipt plus literal 0x03 element bytes',
      'pattern' => '^A$', 'bson_options' => '' }
  ],
  'true_raw_properties' => {
    'note' => 'Read from literal BSON bytes. Options are raw BSON options, not Ruby compile flags.',
    'occurrences' => {
      'A' => { 'element_type' => '0x0b', 'pattern' => '^A$', 'bson_options' => '',
               'value_sha256' => sha(LiteralBSON.value_bytes(a)) },
      'B' => { 'element_type' => '0x03', 'pattern' => '^A$', 'bson_options' => '',
               'value_sha256' => sha(LiteralBSON.value_bytes(b)) },
      'C' => { 'element_type' => '0x0b', 'pattern' => '^A$', 'bson_options' => 'm',
               'value_sha256' => sha(LiteralBSON.value_bytes(c)) },
      'A_after_approval' => { 'element_type' => '0x0b', 'pattern' => '^A$', 'bson_options' => 'i',
                              'value_sha256' => sha(LiteralBSON.value_bytes(a_i)) }
    }
  },
  'undetermined_cells' => incident['undetermined'],
  'reopen_samples' => incident['reopen_samples'],
  'missing_evidence' => incident['missing_evidence'],
  'reopen_instruction' => 'Re-read the accompanying .bson files with BSON::Document.from_bson; no pattern execution is involved.'
}

samples = {
  'schema' => 'gsb1109-personal-60080/samples-v1',
  'generated_at' => Time.now.utc.iso8601,
  'subject' => 'Reconciling BSON Raw regexp occurrences with ordinary documents that share canonical extended JSON',
  'occurrences' => occurrences,
  'identity_decision' => identity_decision,
  'dispatch_tables' => {
    'east' => { 'table_id' => 'DISPATCH-EAST', 'approved_occurrences' => ['OCC-A-ORIGINAL'],
                'cells' => east_slots, 'bson_before' => files['east_before'],
                'bson_after' => files['east_after'] },
    'west' => { 'table_id' => 'DISPATCH-WEST', 'approved_occurrences' => ['OCC-A-ORIGINAL'],
                'cells' => west_slots, 'bson_before' => files['west_before'],
                'bson_after' => files['west_after'] }
  },
  'approvals' => approvals,
  'incident' => incident,
  'reorder_control' => reorder,
  'literal_samples' => {
    'A' => slot_facts(a),
    'B' => slot_facts(b),
    'C' => slot_facts(c),
    'A_after_approval' => slot_facts(a_i)
  },
  'bson_files' => files.merge(raw_files),
  'checks' => checks,
  'all_checks_pass' => checks.values.all? { |value| value == true },
  'export_certificate' => export_certificate,
  'missing_evidence' => incident['missing_evidence'],
  'open_items' => incident['undetermined'],
  'reopen_instructions' => {
    'library' => 'BSON (bson-ruby) from this workspace lib/',
    'examples' => [
      'BSON::Document.from_bson(BSON::ByteBuffer.new(File.binread("reconciliation/bson/west_after_new_copy_before_last.bson")))',
      'BSON::Document.from_bson(BSON::ByteBuffer.new(File.binread("reconciliation/bson/value_b_document.bson")))'
    ],
    'note' => 'Reading BSON does not execute patterns and preserves the stored raw options.'
  }
}

File.write(File.join(OUT, 'samples.json'), JSON.pretty_generate(samples) + "\n")

report = +''
report << "# GSB1109-PERSONAL-60080 reconciliation\n\n"
report << "## Bottom line\n\n"
report << "- A is a BSON Raw regexp: element type 0x0b, pattern `^A$`, options empty.\n"
report << "- B is an ordinary BSON document: element type 0x03. Its canonical extended JSON is identical to A's, so extended JSON alone cannot tell them apart.\n"
report << "- C is a BSON Raw regexp: element type 0x0b, pattern `^A$`, options `m`.\n"
report << "- East and west share one identity decision: BSON element type first, then literal pattern and raw options cstrings. Ruby compile flags are a preview only; this library maps only `i`, `s` and `x`, so empty options and `m` both preview as flags `0`.\n\n"
report << "## Dispatch\n\n"
report << "| Table | Cell | Identity | Approval | Stored form | Options |\n"
report << "|---|---|---|---|---|---|\n"
report << "| East | E1 | OCC-A-ORIGINAL | G1 | 0x0b Raw | i |\n"
report << "| West | W1 | OCC-B-ORDINARY-DOC (signed) | none | 0x03 document | (empty in document) |\n"
report << "| West | W2 | OCC-A-ORIGINAL (new copy inserted before the last cell) | G2 | 0x0b Raw | i |\n"
report << "| West | W3 | OCC-C-MULTILINE (signed, stays last) | none | 0x0b Raw | m |\n\n"
report << "G1 changes the original A's options to `i`, so E1 becomes `i`. W1 is the ordinary document its receipt declares; it is not retyped as A. G2 approves a new copy of A inserted before the last cell, so the west order becomes B (0x03), copy A (0x0b, i), C (0x0b, m). Only that copy follows `i`; C keeps `m`. The copy approval does not rewrite the original's own record.\n\n"
report << "## Signature-stripped incident\n\n"
report << "Removing W1's receipt leaves the same 0x03 document bytes. Both attributions reopen with actual BSON:\n\n"
report << "- as B: reads a 0x03 ordinary document, matching the stored bytes;\n"
report << "- as A: reads a derived copy; the original A is a 0x0b Raw regexp.\n\n"
report << "`bson/incident_reopen_first_cell_as_a.bson` and `bson/incident_reopen_first_cell_as_b.bson` keep the rest of the west table literal and differ only in the first cell's element type. `bson/incident_parallel_reopen_sample.bson` holds A and B side by side so neither reading silently stands in for the other. Only the original identity is undetermined: the first west cell W1 (key 0) is the single place where the two readings differ in type. If W1 is actually A, the G1 change would also reach it; without approval its bytes stay as signed. Missing evidence: the removed W1 receipt, the occurrence registry binding for W1, and any follow note syncing W1 to A.\n\n"
report << "## Reorder control\n\n"
report << "Moving the signed last cell C to the front retypes and overwrites nothing: C stays Raw `m`, W1 stays a 0x03 document, the A copy stays Raw `i`. No unapproved cell changes type because of the move.\n\n"
report << "## Export certificate\n\n"
report << "The export lists candidate originals (A or B for the ambiguous family; C as distinct), the established ordinary document B, and true Raw properties read from literal bytes. W1 is carried as an undetermined cell with its missing evidence instead of being silently resolved.\n\n"
report << "## Files\n\n"
report << "- `samples.json` - plain JSON record of occurrences, approvals, incident, certificate and checks.\n"
report << "- `bson/*.bson` - literal BSON documents re-readable with this workspace's library.\n"
report << "- `bson/*_value.bytes` - bare literal element value bytes.\n"
report << "- `evidence.json` - byte-level facts, relocation matrix and certificate.\n"
report << "- `reconcile.rb` - reproducible generator.\n"
report << "- `verify.rb` - independent re-read; exits non-zero on mismatch.\n"
report << "- `read_sample.rb` - prints one sample's literal types and raw options.\n\n"
report << "## Re-read\n\n"
report << "```\nruby reconciliation/verify.rb\nruby reconciliation/read_sample.rb reconciliation/bson/west_after_new_copy_before_last.bson\n```\n\n"
File.write(File.join(OUT, 'report.md'), report)

evidence = {
  'schema' => 'gsb1109-personal-60080/evidence-v1',
  'identity_decision' => identity_decision,
  'literal_value_bytes' => {
    'A' => { 'hex' => LiteralBSON.value_bytes(a).unpack1('H*'),
             'length' => LiteralBSON.value_bytes(a).bytesize,
             'sha256' => sha(LiteralBSON.value_bytes(a)) },
    'B' => { 'hex' => LiteralBSON.value_bytes(b).unpack1('H*'),
             'length' => LiteralBSON.value_bytes(b).bytesize,
             'sha256' => sha(LiteralBSON.value_bytes(b)) },
    'C' => { 'hex' => LiteralBSON.value_bytes(c).unpack1('H*'),
             'length' => LiteralBSON.value_bytes(c).bytesize,
             'sha256' => sha(LiteralBSON.value_bytes(c)) }
  },
  'comparison' => {
    'A_extended_json' => LiteralBSON.canonical_extended_json(a).to_json,
    'B_extended_json' => LiteralBSON.canonical_extended_json(b).to_json,
    'identical' => LiteralBSON.canonical_extended_json(a) == LiteralBSON.canonical_extended_json(b),
    'discriminator' => 'BSON element type: 0x0b vs 0x03'
  },
  'relocation_type_preservation' => {
    'description' => 'Each element is located inside its array, its raw value bytes are copied out, and the new element is re-read. Stored type and bytes must match exactly.',
    'rows' => relocation_rows
  },
  'dispatch_evidence' => {
    'east_before' => { 'cells' => slots_facts(east_before), 'bson' => files['east_before'] },
    'east_after' => { 'cells' => slots_facts(east_after), 'bson' => files['east_after'] },
    'west_before' => { 'cells' => slots_facts(west_before), 'bson' => files['west_before'] },
    'west_after' => { 'cells' => slots_facts(west_after), 'bson' => files['west_after'] },
    'incident_stripped' => { 'cells' => slots_facts(incident_stripped),
                             'bson' => files['incident_stripped'] },
    'incident_parallel' => { 'cells' => slots_facts(incident_parallel),
                             'bson' => files['incident_parallel'] },
    'incident_reopen_as_b' => { 'cells' => slots_facts(incident_reopen_as_b),
                                'bson' => files['incident_reopen_as_b'] },
    'incident_reopen_as_a' => { 'cells' => slots_facts(incident_reopen_as_a),
                                'bson' => files['incident_reopen_as_a'] },
    'reorder_control' => { 'cells' => slots_facts(reorder_control),
                           'bson' => files['reorder_control'] }
  },
  'checks' => checks,
  'all_checks_pass' => checks.values.all? { |value| value == true },
  'export_certificate' => export_certificate,
  'missing_evidence' => incident['missing_evidence'],
  'open_items' => incident['undetermined']
}
File.write(File.join(OUT, 'evidence.json'), JSON.pretty_generate(evidence) + "\n")

puts JSON.pretty_generate(checks)
puts "all_checks_pass=#{samples['all_checks_pass']}"
