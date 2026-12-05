# frozen_string_literal: true

# Print the literal element types and raw options in a sample BSON file.
# Uses bson-ruby's readers only; nothing is compiled or executed.

$LOAD_PATH.unshift(File.expand_path('../lib', __dir__))
require 'bson'

path = ARGV.fetch(0) do
  abort 'usage: ruby reconciliation/read_sample.rb reconciliation/bson/<file>.bson'
end

document = BSON::Document.from_bson(BSON::ByteBuffer.new(File.binread(path)))
puts "file: #{path}"

if document['slots']
  document['slots'].each_with_index do |value, index|
    if value.is_a?(BSON::Regexp::Raw)
      puts format('%d: 0x0b bson_regexp_raw pattern=%p options=%p',
                  index, value.pattern, value.options)
    else
      nested = value['$regularExpression']
      puts format('%d: 0x%02x ordinary_bson_document pattern=%p options=%p',
                  index, value.bson_type.ord, nested['pattern'], nested['options'])
    end
  end
elsif document['v']
  value = document['v']
  if value.is_a?(BSON::Regexp::Raw)
    puts format('v: 0x0b bson_regexp_raw pattern=%p options=%p', value.pattern, value.options)
  else
    nested = value['$regularExpression']
    puts format('v: 0x%02x ordinary_bson_document pattern=%p options=%p',
                value.bson_type.ord, nested['pattern'], nested['options'])
  end
else
  puts document.inspect
end
