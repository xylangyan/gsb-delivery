# frozen_string_literal: true

# Released under the MIT License.
# Copyright, 2026, by the multipart-post contributors.

require 'multipart/post'
require 'net/http/post/multipart'
require 'stringio'
require 'tempfile'

module Multipart
	module Post
		RSpec.describe Manifest do
			def upload(name, content = "payload-#{name}", content_type = "text/plain")
				UploadIO.new(StringIO.new(content), content_type, name)
			end

			def entry(id, original, candidates, **extra)
				{id: id, original_filename: original, candidates: candidates, upload: upload(original)}.merge(extra)
			end

			def wire_body(result)
				result.body_stream.read.dup.force_encoding("UTF-8")
			end

			describe "entry validation" do
				it "accepts the approved ASCII slot alphabet and the 16 byte limit" do
					expect {
						Manifest.compile([entry("A", "a.txt", ["ok_01.txt", "x" * 16])])
					}.not_to raise_error
				end

				it "rejects slots with characters outside the approved alphabet" do
					expect {
						Manifest.compile([entry("A", "a.txt", ["bad name.txt"])])
					}.to raise_error(ArgumentError, /illegal slot/)
				end

				it "rejects slots longer than 16 bytes" do
					expect {
						Manifest.compile([entry("A", "a.txt", ["x" * 17])])
					}.to raise_error(ArgumentError, /illegal slot/)
				end

				it "folds candidates that only differ in case" do
					compiled = Manifest.compile([entry("A", "a.txt", ["Same.txt", "SAME.TXT"])])

					expect(compiled.assignments.values).to be == ["Same.txt"]
				end

				it "rejects duplicate original ids" do
					expect {
						Manifest.compile([entry("A", "a.txt", ["a.txt"]), entry("A", "b.txt", ["b.txt"])])
					}.to raise_error(ArgumentError, /duplicate original ids/)
				end

				it "rejects ambiguous original ids" do
					expect {
						Manifest.compile([entry('A"B', "a.txt", ["a.txt"])])
					}.to raise_error(ArgumentError, /entry id/)
				end

				it "rejects issued and occupied slots that are not legal cabinets" do
					expect {
						Manifest.compile([entry("A", "a.txt", ["a.txt"])], issued: {"A" => "nope!"})
					}.to raise_error(ArgumentError, /illegal issued slot/)

					expect {
						Manifest.compile([entry("A", "a.txt", ["a.txt"])], occupied: ["nope!"])
					}.to raise_error(ArgumentError, /illegal occupied slot/)
				end

				it "rejects issued slots pointing at unknown originals" do
					expect {
						Manifest.compile([entry("A", "a.txt", ["a.txt"])], issued: {"B" => "b.txt"})
					}.to raise_error(ArgumentError, /unknown original/)
				end
			end

			describe "planning" do
				it "assigns the first legal candidate to every original" do
					result = Manifest.compile([
						entry("A", "a.txt", ["a1.txt", "a2.txt"]),
						entry("B", "b.txt", ["b1.txt"])
					])

					expect(result.assignments).to be == {"A" => "a1.txt", "B" => "b1.txt"}
					expect(result).to be_complete
				end

				it "treats cabinets as case-insensitive and backtracks to a full plan" do
					result = Manifest.compile([
						entry("X-1", "x.txt", ["Abc.txt", "xyz.bin"]),
						entry("X-2", "y.txt", ["ABC.TXT"])
					])

					expect(result.assignments).to be == {"X-1" => "xyz.bin", "X-2" => "ABC.TXT"}
					expect(result).to be_complete
				end

				it "maximizes the number of dispatched preview slots" do
					result = Manifest.compile([
						entry("P-1", "p.txt", ["shared.txt", "p1.txt"]),
						entry("P-2", "q.txt", ["SHARED.TXT", "p2.txt"]),
						entry("P-3", "r.txt", ["p1.txt", "p3.txt"])
					])

					expect(result.assignments.size).to be == 3
					expect(result.assignments.values.map(&:downcase).uniq.size).to be == 3
				end

				it "never reuses a cabinet occupied by a parallel work order" do
					first = Manifest.compile([entry("W-1", "w.txt", ["cab1.txt", "cab2.txt"])])
					second = Manifest.compile(
						[entry("W-2", "v.txt", ["CAB1.TXT", "cab3.txt"])],
						occupied: first.assignments.values
					)

					expect(second.assignments["W-2"].downcase).to be == "cab3.txt"
					shared = first.assignments.values.map(&:downcase) & second.assignments.values.map(&:downcase)
					expect(shared).to be_empty
				end

				it "accepts occupied cabinets as a hash of work order assignments" do
					result = Manifest.compile(
						[entry("W-2", "v.txt", ["cab1.txt", "cab3.txt"])],
						occupied: {"other" => "CAB1.TXT"}
					)

					expect(result.assignments["W-2"]).to be == "cab3.txt"
				end

				it "retains already issued cabinets verbatim" do
					result = Manifest.compile(
						[
							entry("P-1", "p.txt", ["one.txt"]),
							entry("P-2", "q.txt", ["ONE.TXT"])
						],
						issued: {"P-1" => "one.txt"}
					)

					expect(result.assignments["P-1"]).to be == "one.txt"
					expect(result.issued).to be == {"P-1" => "one.txt"}
					expect(result.assignments).not_to have_key("P-2")
					expect(result.unassigned.map { |conflict| conflict[:id] }).to be == ["P-2"]
					expect(result.unassigned.first[:reason]).to be == :slot_collision
				end

				it "raises when an issued cabinet clashes with an occupied one" do
					expect {
						Manifest.compile(
							[entry("A", "a.txt", ["a.txt"])],
							issued: {"A" => "a.txt"},
							occupied: ["A.TXT"]
						)
					}.to raise_error(ArgumentError, /already reserved/)
				end

				it "reports originals without any approved slot as a conflict" do
					expect {
						Manifest.compile([entry("A", "a.txt", [])])
					}.to raise_error(Manifest::Conflict) do |error|
						expect(error.conflicts.first[:id]).to be == "A"
						expect(error.conflicts.first[:reason]).to be == :no_approved_slot
						expect(error.retained).to be_empty
					end
				end
			end

			describe "header budget" do
				it "measures header bytes from the first field through the last line ending" do
					result = Manifest.compile([entry("K-1", "k.txt", ["k.bin"])])
					body = wire_body(result)
					chunks = body.split(/^--#{Regexp.escape(result.boundary)}(?:--)?\r\n/)
					file_chunk = chunks.find { |chunk| chunk.include?("filename=") }
					section = file_chunk.split("\r\n\r\n", 2).first

					expect(result.header_bytes["K-1"]).to be == section.bytesize + 2
				end

				it "discards plans whose total header bytes exceed the receiver capacity" do
					entries = [
						entry("H-1", "h1.txt", ["a" * 12 + ".txt", "x.txt"]),
						entry("H-2", "h2.txt", ["b" * 12 + ".txt", "y.txt"])
					]
					unconstrained = Manifest.compile(entries)
					limit = unconstrained.header_bytes.values.sum - 1

					result = Manifest.compile(entries, header_limit: limit)

					expect(result.header_bytes.values.sum).to be <= limit
					expect(result.assignments.size).to be == 2
				end

				it "drops only as many originals as the budget requires" do
					entries = [
						entry("H-1", "h1.txt", ["longname1.txt"]),
						entry("H-2", "h2.txt", ["longname2.txt"]),
						entry("H-3", "h3.txt", ["z.txt"])
					]
					full = Manifest.compile(entries)
					limit = full.header_bytes.values.sum - 1

					result = Manifest.compile(entries, header_limit: limit)

					expect(result.assignments.size).to be == 2
					expect(result.header_bytes.values.sum).to be <= limit
				end

				it "raises Conflict retaining the issued volume when the budget cannot fit it" do
					expect {
						Manifest.compile(
							[entry("I-1", "i.txt", ["i.bin"])],
							issued: {"I-1" => "i.bin"},
							header_limit: 10
						)
					}.to raise_error(Manifest::Conflict) do |error|
						expect(error.retained).to be == [{id: "I-1", slot: "i.bin"}]
						expect(error.message).to include("receiver allows 10")
						conflict = error.conflicts.find { |item| item[:id] == "I-1" }
						expect(conflict[:reason]).to be == :header_budget
						expect(conflict[:legacy_visible]).to include("absent")
						expect(conflict[:modern_visible]).to include("receipt")
					end
				end
			end

			describe "the request body" do
				let(:quoted_name) { %Q{quote";semi.txt} }

				it "reconciles content length with the actual streamed bytes" do
					result = Manifest.compile([
						entry("A", "a.txt", ["a1.txt"]),
						entry("B", "b.txt", ["b1.txt"])
					])

					expect(wire_body(result).bytesize).to be == result.content_length
				end

				it "carries a UTF-8 receipt row with id, original name and slot" do
					result = Manifest.compile([entry("DOC-3", quoted_name, ["safe1.bin", "safe2.bin"])])

					expect(result.receipt).to be == "DOC-3\t#{quoted_name}\tsafe1.bin\n"
					expect(result.receipt.encoding).to be == Encoding::UTF_8
				end

				it "keeps quotes and semicolons out of the legacy filename parameter" do
					result = Manifest.compile([entry("DOC-3", quoted_name, ["safe1.bin"])])
					body = wire_body(result)
					filenames = body.scan(/filename="([^"]*)"/).flatten

					expect(filenames).to be == ["safe1.bin"]
					expect(filenames).to all(match(Manifest::SLOT_PATTERN))
					expect(body).to include(quoted_name)
				end

				it "keeps two visually identical but differently encoded names as separate originals" do
					nfc = "Café.txt".unicode_normalize(:nfc)
					nfd = "Café.txt".unicode_normalize(:nfd)
					expect(nfc).not_to be == nfd
					expect(nfc.unicode_normalize(:nfkc)).to be == nfd.unicode_normalize(:nfkc)

					result = Manifest.compile([
						entry("ORIG-1", nfc, ["c1.txt"]),
						entry("ORIG-2", nfd, ["c2.txt"])
					])
					body = wire_body(result)

					expect(result.receipt).to include(nfc).and include(nfd)
					expect(result.assignments.values.uniq.size).to be == 2
					expect(body).to include("payload-#{nfc}").and include("payload-#{nfd}")
				end

				it "only writes receipt rows for dispatched originals" do
					result = Manifest.compile(
						[
							entry("P-1", "p.txt", ["one.txt"]),
							entry("P-2", "q.txt", ["ONE.TXT"])
						],
						issued: {"P-1" => "one.txt"}
					)

					expect(result.receipt.lines.size).to be == 1
					expect(result.receipt).to start_with("P-1\t")
				end

				it "builds a real Net::HTTP request with matching length and body" do
					result = Manifest.compile([entry("Q-1", quoted_name, ["q1.bin"])])
					request = result.to_request(Net::HTTP::Post::Multipart, "/inbox")
					body = request.body_stream.read.dup.force_encoding("UTF-8")

					expect(request.content_length).to be == body.bytesize
					expect(request["content-type"]).to start_with("multipart/form-data; boundary=")
					expect(body).to include('name="receipt"')
					expect(body).to include('filename="q1.bin"')
					expect(body).to include(quoted_name)
				end
			end

			describe "conflicts" do
				it "raises Conflict with both desks' visible results when nothing can be dispatched" do
					expect {
						Manifest.compile(
							[entry("Z-1", "z.txt", ["only.txt"])],
							occupied: ["ONLY.TXT"]
						)
					}.to raise_error(Manifest::Conflict) do |error|
						expect(error.retained).to be_empty
						conflict = error.conflicts.first
						expect(conflict[:id]).to be == "Z-1"
						expect(conflict[:reason]).to be == :slot_collision
						expect(conflict[:legacy_visible]).to include("absent")
						expect(conflict[:modern_visible]).to include("receipt")
					end
				end
			end

			describe "streaming" do
				it "does not load large attachments into memory", if: ENV["RUN_SLOW_SPECS"] do
					require 'objspace'

					Tempfile.create("manifest-big") do |file|
						file.write("Z" * (60 * 1024 * 1024))
						file.flush

						upload = UploadIO.new(file.path, "application/octet-stream")
						result = Manifest.compile([entry("BIG-1", "big.bin", ["big.dat"], upload: upload)])
						GC.start
						before = ObjectSpace.memsize_of_all

						total = 0
						while chunk = result.body_stream.read(1024 * 1024)
							total += chunk.bytesize
						end

						expect(total).to be == result.content_length
						expect(ObjectSpace.memsize_of_all - before).to be < Manifest::MAX_PEAK_MEMORY
					end
				end

				it "exposes the 48 MiB peak memory allowance" do
					expect(Manifest::MAX_PEAK_MEMORY).to be == 48 * 1024 * 1024
				end

				it "streams payloads through a composite IO instead of a body string" do
					result = Manifest.compile([entry("S-1", "s.txt", ["s.dat"])])

					expect(result.body_stream).to be_a(CompositeReadIO)
				end
			end

			describe ".each_assignment" do
				it "returns an enumerator without a block and yields distinct legal plans" do
					entries = [
						Manifest::Entry.new(entry("A", "a.txt", ["a.txt", "b.txt"])),
						Manifest::Entry.new(entry("B", "b.txt", ["A.TXT"]))
					]

					plans = Manifest.each_assignment(entries, {}).to_a

					expect(plans).to include({"A" => "b.txt", "B" => "A.TXT"})
					expect(plans).to include({"A" => "a.txt"})
					expect(plans).to include({})
				end
			end
		end
	end
end
