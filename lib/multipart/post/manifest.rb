# frozen_string_literal: true

# Released under the MIT License.
# Copyright, 2026, by the multipart-post contributors.

require 'delegate'

require_relative 'parts'
require_relative 'composite_read_io'
require_relative 'upload_io'
require_relative 'multipartable'

module Multipart
	module Post
		# Plans and builds multipart requests that reconcile two receiving desks.
		#
		# The legacy desk indexes every attachment solely by the ASCII-safe
		# +filename+ parameter of its part: only the letters, digits, dots and
		# underscores approved on the dispatch note are accepted, each name is at
		# most {SLOT_MAX_BYTES} bytes long and two names differing only in case
		# denote the same cabinet. The modern desk keeps the original UTF-8
		# filenames as they were signed and reads the {RECEIPT_FIELD} form field,
		# one tab-separated row per dispatched original containing its original id,
		# its original filename and the slot (the +filename+ actually carried in
		# the request) where the attachment can be found.
		#
		# Each entry describes one original attachment:
		#
		#   {
		#     id: "DOC-1",
		#     original_filename: %Q{quote";semi.txt},
		#     candidates: ["slot1.txt", "SLOT1.TXT", "backup.bin"],
		#     upload: UploadIO.new(file, "text/plain", %Q{quote";semi.txt})
		#   }
		#
		# Already published cabinet numbers are passed as +issued:+ and are always
		# retained. Cabinet numbers occupied by work orders submitted in parallel
		# are passed as +occupied:+. The planner keeps the largest possible number
		# of not-yet-published preview slots, never hands the same cabinet to two
		# different originals and, when +header_limit:+ is given, discards plans
		# whose attachment header bytes exceed the receiver's capacity.
		module Manifest
			# The only bytes allowed inside an approved legacy slot.
			SLOT_PATTERN = /\A[A-Za-z0-9._]{1,16}\z/.freeze

			# Maximum byte length of an approved legacy slot.
			SLOT_MAX_BYTES = 16

			# Name of the form field carrying the UTF-8 dispatch receipt.
			RECEIPT_FIELD = "receipt"

			# Extra peak memory allowed while emitting a large attachment.
			MAX_PEAK_MEMORY = 48 * 1024 * 1024

			# Characters that would make an original id ambiguous in the receipt or
			# in a quoted header parameter.
			UNSAFE_ID = /[\t\r\n"\\]/.freeze

			# Characters that would break the tab-separated receipt rows.
			UNSAFE_RECEIPT_TEXT = /[\t\r\n]/.freeze

			# Raised when no attachment can be dispatched legally. Already issued
			# volumes are retained on the raised object and every conflicting
			# original is described together with what each desk can observe.
			class Conflict < StandardError
				# @return [Array<Hash>] the retained issued assignments, if any.
				attr_reader :retained

				# @return [Array<Hash>] the conflicting originals with both desks'
				#   visible results.
				attr_reader :conflicts

				def initialize(message, retained:, conflicts:)
					super(message)

					@retained = retained
					@conflicts = conflicts
				end
			end

			# The compiled, streamable result of a planning run.
			class Result
				# @return [String] the multipart boundary.
				attr_reader :boundary

				# @return [String] the multipart content type, including the boundary.
				attr_reader :content_type

				# @return [Integer] the exact byte length of the whole request body.
				attr_reader :content_length

				# @return [CompositeReadIO] the request body as a readable stream.
				attr_reader :body_stream

				# @return [String] the UTF-8 receipt text carried in the request.
				attr_reader :receipt

				# @return [Hash{String => String}] original id to the slot used for the
				#   attachment actually present in the request.
				attr_reader :assignments

				# @return [Hash{String => String}] original id to its retained issued
				#   slot.
				attr_reader :issued

				# @return [Array<Hash>] originals that could not be dispatched, with
				#   the reason and what each desk can observe.
				attr_reader :unassigned

				# @return [Hash{String => Integer}] original id to its header bytes.
				attr_reader :header_bytes

				# @return [Hash{String => SlottedIO}] original id to the upload as it
				#   is carried in the request, presenting the planned slot.
				attr_reader :slotted_uploads

				def initialize(boundary:, content_type:, content_length:, body_stream:, receipt:, assignments:, issued:, unassigned:, header_bytes:, slotted_uploads:)
					@boundary = boundary
					@content_type = content_type
					@content_length = content_length
					@body_stream = body_stream
					@receipt = receipt
					@assignments = assignments
					@issued = issued
					@unassigned = unassigned
					@header_bytes = header_bytes
					@slotted_uploads = slotted_uploads
				end

				# Builds a concrete Net::HTTP request from the compiled plan. The
				# planned slots and the receipt are preserved; the request class
				# regenerates the boundary and the content length using the same
				# streamy construction, so a plain single-part work order keeps its
				# existing reading path while planned orders flow through here.
				#
				# @param request_class [Class] e.g. +Net::HTTP::Post::Multipart+.
				# @param path [String] the request path.
				# @param headers [Hash] additional request headers.
				# @return [Net::HTTPGenericRequest]
				def to_request(request_class, path, headers = {})
					params = {RECEIPT_FIELD => @receipt}

					@assignments.each_key do |id|
						params[id] = @slotted_uploads.fetch(id)
					end

					request_class.new(path, params, headers)
				end

				# @return [Array<Hash>] alias of {#unassigned} for callers that think
				#   in terms of conflicts.
				def conflicts
					@unassigned
				end

				# @return [Boolean] whether every original was assigned a slot.
				def complete?
					@unassigned.empty?
				end
			end

			# Upload wrapper that presents the planned slot as the filename while
			# delegating every other call to the wrapped upload. The payload itself
			# is never loaded into memory.
			class SlottedIO < SimpleDelegator
				def initialize(upload, filename)
					super(upload)

					@filename = filename
				end

				attr_reader :filename

				def original_filename
					@filename
				end
			end

			# A single original attachment offered to the planner.
			class Entry
				# @return [String] the original id printed in the receipt.
				attr_reader :id

				# @return [String] the original UTF-8 filename, kept verbatim.
				attr_reader :original_filename

				# @return [Array<String>] the approved short names for this original.
				attr_reader :candidates

				# @return [UploadIO, #read] the attachment payload.
				attr_reader :upload

				# @return [Hash] extra per-part headers.
				attr_reader :part_headers

				def initialize(hash)
					@id = hash.fetch(:id).to_s
					if @id.empty? || @id.match?(UNSAFE_ID)
						raise ArgumentError, "entry id must be a non-empty token without quotes, backslashes or line breaks: #{@id.inspect}"
					end

					@original_filename = hash.fetch(:original_filename).to_s
					if @original_filename.empty? || @original_filename.match?(UNSAFE_RECEIPT_TEXT)
						raise ArgumentError, "entry #{@id.inspect} has an invalid original filename: #{@original_filename.inspect}"
					end

					@candidates = Array(hash[:candidates]).map(&:to_s)
					@candidates.each do |candidate|
						unless candidate.match?(SLOT_PATTERN)
							raise ArgumentError, "entry #{@id.inspect} offers an illegal slot #{candidate.inspect}: only ASCII letters, digits, dot and underscore, up to #{SLOT_MAX_BYTES} bytes"
						end
					end
					# Case-insensitive cabinets: fold names that only differ in case.
					@candidates = @candidates.uniq { |candidate| candidate.downcase }

					@upload = hash[:upload]
					if @upload.nil? && hash[:io]
						@upload = UploadIO.new(hash[:io], hash.fetch(:content_type), @original_filename)
					end

					unless @upload.respond_to?(:read) && @upload.respond_to?(:content_type) && @upload.respond_to?(:original_filename)
						raise ArgumentError, "entry #{@id.inspect} needs an :upload (or :io plus :content_type) responding to #read, #content_type and #original_filename"
					end

					@part_headers = hash[:part_headers] || hash[:headers] || {}
				end
			end

			class << self
				# Compiles a plan and builds the streamable request body.
				#
				# @param entries [Array<Hash>, Hash{String => Hash}] the originals.
				# @param issued [Hash{String => String}] originals with an already
				#   published slot, which is retained verbatim.
				# @param occupied [Array<String>, Hash{String => String}] slots
				#   reserved by work orders running in parallel; they can never be
				#   reused.
				# @param header_limit [Integer, nil] maximum total bytes allowed for
				#   the attachment header fields, measured from the first header field
				#   line through the line ending of the last header field.
				# @return [Result]
				# @raise [Conflict] when no attachment can be dispatched legally.
				def compile(entries, issued: {}, occupied: [], header_limit: nil)
					entries = normalize_entries(entries)
					ids = entries.map(&:id)
					duplicate = ids.group_by(&:itself).select { |_, group| group.size > 1 }.keys
					unless duplicate.empty?
						raise ArgumentError, "duplicate original ids: #{duplicate.join(', ')}"
					end

					issued = normalize_slot_map(issued, "issued")
					issued.each_key do |id|
						unless ids.include?(id)
							raise ArgumentError, "issued slot refers to unknown original #{id.inspect}"
						end
					end

					occupied_slots = normalize_occupied(occupied)
					used = build_used_map(issued, occupied_slots)

					boundary = Multipartable.secure_boundary
					pending = entries.reject { |entry| issued.key?(entry.id) }
					best = plan(pending, entries, issued, used, header_limit, boundary)
					unassigned = reject_reasons(pending, best, used, header_limit)
					assignments = issued.merge(best)

					build(entries, assignments, issued, unassigned, header_limit, boundary)
				end

				# Enumerates every legal assignment of the given entries. Each entry
				# may take one of its candidates or stay unassigned; a cabinet already
				# present in +used+ can never be handed out. Solutions are yielded
				# deterministically, with earlier entries and earlier candidates
				# preferred.
				#
				# @param entries [Array<Entry>] the entries to assign.
				# @param used [Hash{String => Symbol, String}] downcased slots already
				#   taken, mapped to their owner.
				# @yield [Hash{String => String}] original id to chosen slot.
				def each_assignment(entries, used, &block)
					return enum_for(:each_assignment, entries, used) unless block

					search = lambda do |index, chosen, local_used|
						if index == entries.size
							yield chosen.dup
							return
						end

						entry = entries[index]

						entry.candidates.each do |slot|
							key = slot.downcase
							next if local_used.key?(key)

							local_used[key] = entry.id
							chosen[entry.id] = slot
							search.call(index + 1, chosen, local_used)
							chosen.delete(entry.id)
							local_used.delete(key)
						end

						# Leaving this original unassigned stays a legal partial plan.
						search.call(index + 1, chosen, local_used)
					end

					search.call(0, {}, used.dup)
				end

				# @return [Integer] the header bytes an attachment occupies when it is
				#   sent under the given slot, measured from the first header field
				#   through the line ending of the last header field.
				def header_bytes(boundary, entry, slot)
					head = build_head(boundary, entry, slot)
					boundary_prefix = "--#{boundary}\r\n"

					head.bytesize - boundary_prefix.bytesize - "\r\n".bytesize
				end

				# @return [Integer] the payload length reported by an upload without
				#   reading its contents.
				def file_length(upload)
					if upload.respond_to?(:length)
						upload.length
					else
						File.size(upload.local_path)
					end
				end

				private

				def normalize_entries(entries)
					case entries
					when Hash
						entries.map { |id, hash| Entry.new(hash.merge(id: id)) }
					else
						entries.map { |hash| Entry.new(hash) }
					end
				end

				def normalize_slot_map(map, label)
					map.each_with_object({}) do |(id, slot), result|
						slot = slot.to_s
						unless slot.match?(SLOT_PATTERN)
							raise ArgumentError, "illegal #{label} slot #{slot.inspect} for #{id.inspect}"
						end

						result[id.to_s] = slot
					end
				end

				def normalize_occupied(occupied)
					slots =
						case occupied
						when Hash
							occupied.values
						else
							Array(occupied)
						end

					slots.map(&:to_s).each do |slot|
						unless slot.match?(SLOT_PATTERN)
							raise ArgumentError, "illegal occupied slot: #{slot.inspect}"
						end
					end
				end

				def build_used_map(issued, occupied_slots)
					used = {}

					occupied_slots.each do |slot|
						key = slot.downcase
						if used.key?(key)
							raise ArgumentError, "occupied cabinets collide on #{slot.inspect}"
						end

						used[key] = :occupied
					end

					issued.each do |id, slot|
						key = slot.downcase
						if used.key?(key)
							raise ArgumentError, "issued slot #{slot.inspect} for #{id.inspect} is already reserved"
						end

						used[key] = id
					end

					used
				end

				def plan(pending, entries, issued, used, header_limit, boundary)
					costs = build_costs(entries, issued, pending, boundary)
					fixed_cost = issued.sum { |id, _slot| costs.fetch(id).fetch(issued.fetch(id).downcase) }

					seed = greedy_assignment(pending, used, costs, fixed_cost, header_limit)
					best = {assignment: seed, size: seed.size}
					min_costs = pending.each_with_object({}) do |entry, memo|
						memo[entry.id] = entry.candidates.map { |slot| costs.fetch(entry.id).fetch(slot.downcase) }.min
					end

					search = lambda do |index, chosen, local_used, spent|
						upper = chosen.size + remaining_bound(pending, index, local_used)
						if header_limit
							budget = header_limit - fixed_cost - spent
							fillable = budget_fillable(pending, index, min_costs, budget)
							upper = [upper, chosen.size + fillable].min
						end
						# An equal-sized plan adds nothing; the first solution found is
						# the deterministic one we keep.
						return if upper <= best[:size]

						if index == pending.size
							best[:assignment] = chosen.dup
							best[:size] = chosen.size
							return
						end

						entry = pending[index]

						entry.candidates.each do |slot|
							key = slot.downcase
							next if local_used.key?(key)

							next_spent = spent + costs.fetch(entry.id).fetch(key)
							next if header_limit && fixed_cost + next_spent > header_limit

							local_used[key] = entry.id
							chosen[entry.id] = slot
							search.call(index + 1, chosen, local_used, next_spent)
							chosen.delete(entry.id)
							local_used.delete(key)
						end

						# Leaving this original unassigned stays a legal partial plan.
						search.call(index + 1, chosen, local_used, spent)
					end

					search.call(0, {}, used.dup, 0)
					best[:assignment]
				end

				# A fast incumbent: take the first free, budget-legal candidate of
				# every entry in order.
				def greedy_assignment(pending, used, costs, fixed_cost, header_limit)
					chosen = {}
					local_used = used.dup
					spent = 0

					pending.each do |entry|
						entry.candidates.each do |slot|
							key = slot.downcase
							next if local_used.key?(key)

							cost = costs.fetch(entry.id).fetch(key)
							next if header_limit && fixed_cost + spent + cost > header_limit

							local_used[key] = entry.id
							chosen[entry.id] = slot
							spent += cost
							break
						end
					end

					chosen
				end

				# Upper bound on how many of the remaining entries can still be
				# assigned: at most one per entry and at most one per free cabinet.
				def remaining_bound(pending, index, local_used)
					free_cabinets = {}

					pending[index..].each do |entry|
						entry.candidates.each do |slot|
							key = slot.downcase
							free_cabinets[key] = true unless local_used.key?(key)
						end
					end

					remaining = pending.size - index
					[remaining, free_cabinets.size].min
				end

				# Optimistic count of remaining entries whose cheapest slot fits the
				# budget. Cabinet conflicts are ignored, so the result stays an upper
				# bound rather than an exact count.
				def budget_fillable(pending, index, min_costs, budget)
					return pending.size - index if budget.nil? || budget < 0

					costs = pending[index..].map { |entry| min_costs.fetch(entry.id) }.compact.sort
					spent = 0
					count = 0

					costs.each do |cost|
						break if spent + cost > budget

						spent += cost
						count += 1
					end

					count
				end

				def build_costs(entries, issued, pending, boundary)
					entries.each_with_object({}) do |entry, costs|
						slots =
							if issued.key?(entry.id)
								[issued.fetch(entry.id)]
							else
								entry.candidates
							end

						costs[entry.id] = slots.each_with_object({}) do |slot, by_slot|
							by_slot[slot.downcase] = header_bytes(boundary, entry, slot)
						end
					end
				end

				def reject_reasons(pending, chosen, used, header_limit)
					final_used = used.dup
					chosen.each_value { |slot| final_used[slot.downcase] = :chosen }

					pending.reject { |entry| chosen.key?(entry.id) }.map do |entry|
						reason =
							if entry.candidates.empty?
								:no_approved_slot
							elsif entry.candidates.all? { |slot| final_used.key?(slot.downcase) }
								:slot_collision
							else
								header_limit ? :header_budget : :no_feasible_plan
							end

						conflict_report(entry, reason)
					end
				end

				def conflict_report(entry, reason)
					{
						id: entry.id,
						original_filename: entry.original_filename,
						candidates: entry.candidates.dup,
						reason: reason,
						legacy_visible: "absent from the request: its raw filename is not an approved cabinet and every approved slot is taken or rejected",
						modern_visible: "absent from the request and has no #{RECEIPT_FIELD.inspect} row; no other original reuses its filename"
					}
				end

				def build(entries, assignments, issued, unassigned, header_limit, boundary)
					if assignments.empty?
						raise Conflict.new(
							"no legal dispatch exists for #{unassigned.size} original(s)",
							retained: [],
							conflicts: unassigned
						)
					end

					parts = []
					header_bytes = {}
					slotted_uploads = {}

					entries.each do |entry|
						slot = assignments[entry.id]
						next unless slot

						upload = SlottedIO.new(entry.upload, slot)
						slotted_uploads[entry.id] = upload
						header_bytes[entry.id] = self.header_bytes(boundary, entry, slot)
						parts << Parts::FilePart.new(boundary, entry.id, upload, entry.part_headers)
					end

					total = header_bytes.values.sum
					if header_limit && total > header_limit
						blocked = entries.select { |entry| assignments.key?(entry.id) }
						budget_conflicts = blocked.map { |entry| conflict_report(entry, :header_budget) }

						raise Conflict.new(
							"attachment headers need #{total} bytes but the receiver allows #{header_limit}",
							retained: issued.map { |id, slot| {id: id, slot: slot} },
							conflicts: unassigned + budget_conflicts
						)
					end

					receipt = build_receipt(entries, assignments)
					receipt_part = Parts::ParamPart.new(
						boundary,
						RECEIPT_FIELD,
						receipt,
						{"Content-Type" => "text/tab-separated-values; charset=UTF-8"}
					)

					ordered_parts = [receipt_part, *parts, Parts::EpiloguePart.new(boundary)]
					body_stream = CompositeReadIO.new(*ordered_parts.map(&:to_io))
					content_length = ordered_parts.sum(&:length)

					Result.new(
						boundary: boundary,
						content_type: "multipart/form-data; boundary=#{boundary}",
						content_length: content_length,
						body_stream: body_stream,
						receipt: receipt,
						assignments: assignments,
						issued: issued,
						unassigned: unassigned,
						header_bytes: header_bytes,
						slotted_uploads: slotted_uploads
					)
				end

				def build_head(boundary, entry, slot)
					opts = entry.upload.respond_to?(:opts) ? entry.upload.opts.merge(entry.part_headers) : entry.part_headers

					Parts::FilePart.allocate.build_head(
						boundary,
						entry.id,
						slot,
						entry.upload.content_type,
						file_length(entry.upload),
						opts
					)
				end

				def build_receipt(entries, assignments)
					rows = entries.map do |entry|
						slot = assignments[entry.id]
						"#{entry.id}\t#{entry.original_filename}\t#{slot}" if slot
					end.compact

					"#{rows.join("\n")}\n"
				end
			end
		end
	end
end
