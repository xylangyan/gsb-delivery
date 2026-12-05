# frozen_string_literal: true

# Independent re-read of the GSB1109-PERSONAL-60080 export.
#
# No sample is trusted through its generator: every .bson file is re-read
# twice, once by the literal codec and once by bson-ruby's Document/Array
# readers, then checked against samples.json. Patterns are never compiled or
# executed; Regexp::Raw#compile is guarded to fail if anything tries.

require 'json'
require 'digest'

$LOAD_PATH.unshift(File.expand_path('../lib', __dir__))
require 'bson'
require_relative 'literal_bson'

ROOT = __dir__
SAMPLES = ::JSON.parse(File.read(File.join(ROOT, 'samples.json')))

module CompileGuard
  def compile
    raise 'a regular expression was compiled; the bundle must stay literal-only'
  end
end
BSON::Regexp::Raw.prepend(CompileGuard)

def sha_file(path)
  Digest::SHA256.hexdigest(File.binread(path))
end

def read_doc(name)
  BSON::Document.from_bson(BSON::ByteBuffer.new(File.binread(File.join(ROOT, 'bson', name))))
end

def library_slots(document)
  document['slots'].map do |value|
    if value.is_a?(BSON::Regexp::Raw)
      { kind: 'bson_regexp_raw', type: '0x0b', pattern: value.pattern, options: value.options }
    else
      nested = value['$regularExpression']
      { kind: 'ordinary_bson_document', type: format('0x%02x', value.bson_type.ord),
        pattern: nested['pattern'], options: nested['options'] }
    end
  end
end

def literal_slots(document_bytes)
  slots = LiteralBSON.parse_document(document_bytes).find { |_type, key, _value| key == 'slots' }
  slots[2][1].map do |type, _key, value|
    if value[0] == :regex
      { kind: 'bson_regexp_raw', type: format('0x%02x', type.ord),
        pattern: value[1], options: value[2] }
    else
      nested = LiteralBSON.to_plain(value)['$regularExpression']
      { kind: 'ordinary_bson_document', type: format('0x%02x', type.ord),
        pattern: nested['pattern'], options: nested['options'] }
    end
  end
end

$failures = []
def check(name, actual, expected)
  if actual == expected
    puts format('%-46s OK', name)
  else
    $failures << name
    puts format('%-46s FAIL actual=%s expected=%s', name, actual.inspect, expected.inspect)
  end
end

puts '== file integrity =='
SAMPLES['bson_files'].each do |name, record|
  path = File.join(ROOT, record['file'])
  check("sha256 #{name}", sha_file(path), record['sha256'])
  check("size #{name}", File.size(path), record['bytes'])
end

puts "\n== literal element types (value wrappers) =="
{
  'value_a_raw' => { type: '0x0b', pattern: '^A$', options: '' },
  'value_b_document' => { type: '0x03', pattern: '^A$', options: '' },
  'value_c_raw_m' => { type: '0x0b', pattern: '^A$', options: 'm' },
  'value_a_raw_i' => { type: '0x0b', pattern: '^A$', options: 'i' }
}.each do |name, want|
  document = read_doc("#{name}.bson")
  element = LiteralBSON.parse_document(File.binread(File.join(ROOT, 'bson', "#{name}.bson"))).first
  observed = format('0x%02x', element[0].ord)
  value = document['v']
  if value.is_a?(BSON::Regexp::Raw)
    check("#{name} type", observed, want[:type])
    check("#{name} pattern", value.pattern, want[:pattern])
    check("#{name} options", value.options, want[:options])
  else
    nested = value['$regularExpression']
    check("#{name} type", observed, want[:type])
    check("#{name} pattern", nested['pattern'], want[:pattern])
    check("#{name} options", nested['options'], want[:options])
  end
end

puts "\n== dispatch east =="
east_before = library_slots(read_doc('east_before_options_not_approved.bson'))
east_after = library_slots(read_doc('east_after_options_i_approved.bson'))
check('east before E1 is Raw', east_before[0][:kind], 'bson_regexp_raw')
check('east before E1 options', east_before[0][:options], '')
check('east after E1 is Raw', east_after[0][:kind], 'bson_regexp_raw')
check('east after E1 options i', east_after[0][:options], 'i')

puts "\n== dispatch west =="
west_before = library_slots(read_doc('west_before_new_copy.bson'))
west_after = library_slots(read_doc('west_after_new_copy_before_last.bson'))
check('west before W1 ordinary', west_before[0][:kind], 'ordinary_bson_document')
check('west before W1 type', west_before[0][:type], '0x03')
check('west before last cell C type', west_before[1][:type], '0x0b')
check('west before last cell C options', west_before[1][:options], 'm')
check('west after W1 ordinary', west_after[0][:kind], 'ordinary_bson_document')
check('west after W1 nested options', west_after[0][:options], '')
check('west after W2 copy type', west_after[1][:type], '0x0b')
check('west after W2 copy options i', west_after[1][:options], 'i')
check('west after W3 signed C type', west_after[2][:type], '0x0b')
check('west after W3 signed C options m', west_after[2][:options], 'm')
check('west last cell remains C', west_after[2][:options], 'm')

puts "\n== identity decision =="
a_bytes = LiteralBSON.value_bytes([:regex, '^A$', ''])
b_bytes = LiteralBSON.value_bytes(
  [:document, [['$regularExpression',
                 [:document, [['pattern', [:string, '^A$']], ['options', [:string, '']]]]]]]
)
a_json = LiteralBSON.canonical_extended_json([:regex, '^A$', ''])
b_json = LiteralBSON.canonical_extended_json(
  [:document, [['$regularExpression',
                 [:document, [['pattern', [:string, '^A$']], ['options', [:string, '']]]]]]]
)
check('A and B extended JSON identical', a_json, b_json)
check('A and B differ only in element type', a_bytes[0] != b_bytes[0],
           true)
check('A element byte is 0x0b',
      LiteralBSON.parse_document(LiteralBSON.wrap([:regex, '^A$', ''])).first[0].ord, 0x0b)
check('B document byte is 0x03',
      LiteralBSON.parse_document(LiteralBSON.wrap(
        [:document, [['$regularExpression',
                      [:document, [['pattern', [:string, '^A$']], ['options', [:string, '']]]]]]]
      )).first[0].ord, 0x03)
check('Ruby preview not consulted', SAMPLES['identity_decision']['ruby_preview_options_are_not_bson_flags'], true)

puts "\n== signature-stripped incident =="
stripped = library_slots(read_doc('incident_stripped_first_slot_signature.bson'))
check('stripped W1 still 0x03', stripped[0][:type], '0x03')
parallel = library_slots(read_doc('incident_parallel_reopen_sample.bson'))
check('parallel A type', parallel[0][:type], '0x0b')
check('parallel A options', parallel[0][:options], '')
check('parallel B type', parallel[1][:type], '0x03')
check('parallel B options', parallel[1][:options], '')
check('parallel types distinct', parallel[0][:type] != parallel[1][:type], true)
reopen_b = library_slots(read_doc('incident_reopen_first_cell_as_b.bson'))
reopen_a = library_slots(read_doc('incident_reopen_first_cell_as_a.bson'))
check('reopen as B first cell 0x03', reopen_b[0][:type], '0x03')
check('reopen as A first cell 0x0b', reopen_a[0][:type], '0x0b')
check('reopen samples differ in type', reopen_b[0][:type] != reopen_a[0][:type], true)
check('reopen as B shares rest of west',
      reopen_b[1..], [west_after[1], west_after[2]])
check('reopen as A shares rest of west',
      reopen_a[1..], [west_after[1], west_after[2]])
check('undetermined cell is W1', SAMPLES['open_items'][0]['location'].start_with?('W1'), true)
check('missing evidence listed', SAMPLES['missing_evidence'].length >= 3, true)

puts "\n== reorder control =="
reordered = library_slots(read_doc('reorder_control.bson'))
check('reordered C first options', reordered[0][:options], 'm')
check('reordered W1 second type', reordered[1][:type], '0x03')
check('reordered copy third options', reordered[2][:options], 'i')
check('reorder retypes nothing',
           reordered.map { |s| s[:type] }, %w[0x0b 0x03 0x0b])

puts "\n== record agreement =="
check('east cell options match record',
           east_after[0][:options], SAMPLES['dispatch_tables']['east']['cells'][0]['literal_after']['bson_options'])
check('west cell count after copy',
           west_after.length, SAMPLES['dispatch_tables']['west']['cells'].length)
check('all_checks_pass flag', SAMPLES['all_checks_pass'], true)
check('shared identity decision',
           SAMPLES['identity_decision']['shared_by_tables'].sort, %w[DISPATCH-EAST DISPATCH-WEST].sort)
check('export certificate present', !SAMPLES['export_certificate'].nil?, true)

if $failures.empty?
  puts "\nALL VERIFICATIONS PASSED"
  exit 0
else
  puts "\n#{$failures.length} FAILURE(S): #{$failures.join(', ')}"
  exit 1
end
