# frozen_string_literal: true

# Runnable walkthrough of the length-only Base64 batching plan.
#
#   ruby -Ilib examples/length_plan_demo.rb
#
# The planner only ever receives byte lengths (the metadata available before
# upload). Real Base64 encoder output is printed alongside each prediction as
# the ground truth proving the arithmetic.
require "base64"
require "base64/length_plan"

LP = Base64::LengthPlan

def heading(title)
  puts "\n== #{title} =="
end

def check(label, predicted, actual)
  status = predicted == actual ? "ok" : "MISMATCH"
  printf "  %-42s predict=%-4d actual=%-4d [%s]\n",
         label, predicted, actual, status
end

heading "Short strings: one 6-byte image read as 1, 2, 3 byte fragments"
fragments = ["A".b, "BC".b, "DEF".b]
whole = fragments.join
fragments.each do |fragment|
  check "fragment #{fragment.bytesize}B separate (encode64)",
        LP.mime_length(fragment.bytesize),
        Base64.encode64(fragment).bytesize
end
check "fragments sized separately, summed",
      LP.mime_length(1) + LP.mime_length(2) + LP.mime_length(3),
      fragments.sum { |f| Base64.encode64(f).bytesize }
check "same image encoded as ONE attachment (6B)",
      LP.mime_length(whole.bytesize),
      Base64.encode64(whole).bytesize
puts "  separate=#{fragments.sum { |f| Base64.encode64(f).bytesize }} " \
     "vs whole=#{Base64.encode64(whole).bytesize} " \
     "(whole shares one wrapping + one final newline)"

heading "Attachment crossing the normal 60-char wrap boundary"
boundary = "\x00".b * 46
check "46B mime length (60+4 chars, 2 newlines)",
      LP.mime_length(46), Base64.encode64(boundary).bytesize
check "45B mime length (exactly one full line)",
      LP.mime_length(45), Base64.encode64("\x00".b * 45).bytesize
puts "  real 46B lines: #{Base64.encode64(boundary).split("\n").map(&:length).inspect}"

heading "Exact full line, then a new attachment starts fresh"
first = Base64.encode64("x".b * 45)   # 60 chars + newline
second = Base64.encode64("A".b)       # 4 chars + newline
check "first attachment 45B", LP.mime_length(45), first.bytesize
check "next attachment 1B", LP.mime_length(1), second.bytesize
check "concatenated total", LP.mime_length(45) + LP.mime_length(1),
      first.bytesize + second.bytesize

heading "URL field, unpadded: the one-byte tail"
one_byte = Base64.urlsafe_encode64("A".b, padding: false)
check "urlsafe unpadded 1B (#{one_byte.inspect})",
      LP.urlsafe_unpadded_length(1), one_byte.bytesize
[2, 3, 4, 5].each do |n|
  actual = Base64.urlsafe_encode64("z".b * n, padding: false).bytesize
  check "urlsafe unpadded #{n}B", LP.urlsafe_unpadded_length(n), actual
end

heading "Container plan: which attachment does not fit, and by how much"
attachments = [
  LP::Attachment.new(id: "invoice-A", fragment_lengths: [45]),
  LP::Attachment.new(id: "invoice-B", fragment_lengths: [20, 26]),
  LP::Attachment.new(id: "invoice-C", fragment_lengths: [1])
]
limit = 130
report = LP.plan_mime_batch(attachments, limit)
puts "  container byte limit=#{limit}"
report.items.each do |item|
  mark = item.fits? ? "fit " : "OVER"
  printf "  [%s] %-10s src=%-3d reads=%d encoded=%-3d cumulative=%-3d",
         mark, item.id, item.source_bytes, item.fragment_count,
         item.encoded_bytes, item.cumulative_bytes
  printf " shortfall=%d", item.shortfall unless item.fits?
  puts
end
puts "  used=#{report.used_bytes} limit=#{limit} " \
     "headroom=#{report.headroom} over_by=#{report.total_shortfall}"
puts "  does not fit: #{report.over_limit_items.map(&:id).inspect} " \
     "(needs #{report.over_limit_items.first.shortfall} more bytes)"
puts "  with limit=#{limit + report.total_shortfall} the batch fits: " \
     "#{LP.plan_mime_batch(attachments, limit + report.total_shortfall).fits?}"
