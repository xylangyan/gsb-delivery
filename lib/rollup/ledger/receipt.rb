class Rollup
  module Ledger
    class Coverage
      attr_reader :window, :constraints, :label

      def initialize(window, constraints = [], label: nil)
        @window = TimeWindow.from(window)
        @constraints = Constraint.coerce_all(constraints)
        @label = label
      end

      def self.coerce(spec)
        return spec if spec.is_a?(Coverage)
        if spec.is_a?(Hash)
          h = spec.transform_keys(&:to_sym)
          window = h[:window] || h[:interval] || h[:time_window]
          if window.nil?
            window = {
              start: h[:start] || h[:start_at],
              end: h[:end] || h[:end_at],
              date: h[:date] || h[:day],
              start_hour: h[:start_hour],
              end_hour: h[:end_hour]
            }
          end
          constraints = h[:constraints]
          constraints ||= Constraint.from_totals(
            count: h[:count], amount: h[:amount],
            count_range: h[:count_range], amount_range: h[:amount_range],
            count_min: h[:count_min], count_max: h[:count_max],
            amount_min: h[:amount_min], amount_max: h[:amount_max],
            null: h[:null] || h[:explicit_null]
          )
          new(window, constraints, label: h[:label] || h[:name])
        else
          new(spec)
        end
      end

      def null_declaration?
        @constraints.any?(&:null?)
      end

      def to_h
        {window: @window.to_h, constraints: @constraints.map(&:to_h), label: @label}
      end

      def as_json(*)
        Support.canonical_hash(to_h)
      end
    end

    class Receipt
      KINDS = %i[slice correction historical].freeze

      attr_reader :id, :zone, :kind, :signer, :issued_at,
                  :coverages, :ticket_ids, :explicit_null, :metadata, :payload

      attr_accessor :signature, :revoked, :revocation_id

      def initialize(id:, coverages:, zone: "inventory", kind: :slice, signer: "ledger",
                     signature: nil, issued_at: nil, ticket_ids: [], explicit_null: false,
                     revoked: false, revocation_id: nil, metadata: {}, payload: nil)
        @id = id.to_s
        @zone = zone.to_s
        @kind = kind.to_sym
        unless KINDS.include?(@kind)
          raise ArgumentError, "Unknown receipt kind: #{kind.inspect}"
        end
        @coverages = Array(coverages).map { |c| Coverage.coerce(c) }
        raise ArgumentError, "Receipt #{@id} needs at least one coverage" if @coverages.empty?
        @signer = signer.to_s
        @signature = signature
        @issued_at = Support.coerce_time(issued_at) if issued_at
        @issued_at ||= Time.now.utc
        @ticket_ids = Array(ticket_ids).map(&:to_s)
        @explicit_null = explicit_null || @coverages.any?(&:null_declaration?)
        @revoked = revoked
        @revocation_id = revocation_id
        @metadata = metadata || {}
        @payload = payload
      end

      class << self
        def build(hash)
          h = hash.transform_keys(&:to_sym)
          coverages = h[:coverages] || h[:segments] || h[:slices]
          if coverages.nil?
            window = h[:window] || h[:interval] || h[:time_window]
            coverages = [Coverage.coerce(
              window ? {window: window, constraints: h[:constraints],
                        count: h[:count], amount: h[:amount],
                        count_range: h[:count_range], amount_range: h[:amount_range],
                        count_min: h[:count_min], count_max: h[:count_max],
                        amount_min: h[:amount_min], amount_max: h[:amount_max],
                        null: h[:null] || h[:explicit_null],
                        date: h[:date] || h[:day],
                        start: h[:start] || h[:start_at],
                        end: h[:end] || h[:end_at],
                        start_hour: h[:start_hour], end_hour: h[:end_hour],
                        label: h[:label] || h[:name]}
                   : h)]
          end
          new(
            id: h[:id] || h[:receipt_id] || h[:code],
            coverages: coverages,
            zone: h[:zone] || h[:area] || "inventory",
            kind: h[:kind] || h[:type] || :slice,
            signer: h[:signer] || h[:signed_by] || "ledger",
            signature: h[:signature] || h[:sig],
            issued_at: h[:issued_at] || h[:signed_at] || h[:created_at],
            ticket_ids: h[:ticket_ids] || h[:tickets] || h[:named_tickets] || [],
            explicit_null: h[:explicit_null] || h[:null] || false,
            revoked: h[:revoked] || false,
            revocation_id: h[:revocation_id],
            metadata: h[:metadata] || {},
            payload: h[:payload]
          )
        end
        alias from_hash build

        def issue(id:, secret: nil, **attrs)
          receipt = new(id: id, **attrs)
          receipt.sign!(secret)
          receipt
        end

        def slice(id:, date:, start_hour: nil, end_hour: nil, start_at: nil, end_at: nil,
                  kind: :slice, secret: nil, **opts)
          window =
            if start_at || end_at
              TimeWindow.new(start_at || Time.utc(date.year, date.month, date.day),
                             end_at || Time.utc(date.year, date.month, date.day) + 86_400)
            elsif start_hour && end_hour
              TimeWindow.hour_slice(date, start_hour, end_hour)
            else
              TimeWindow.day(date)
            end
          coverage = Coverage.new(window, Constraint.from_totals(**slice_constraint_opts(opts)),
                                  label: opts[:label])
          issue(id: id, kind: kind, coverages: [coverage],
                ticket_ids: opts[:ticket_ids] || [], zone: opts[:zone] || "inventory",
                signer: opts[:signer] || "signed-slip", metadata: opts[:metadata] || {},
                secret: secret)
        end

        def correction(id:, segments:, **opts)
          coverages = segments.map { |seg| Coverage.coerce(seg) }
          issue(id: id, kind: :correction, coverages: coverages,
                ticket_ids: opts[:ticket_ids] || [], zone: opts[:zone] || "inventory",
                signer: opts[:signer] || "correction-authority", metadata: opts[:metadata] || {},
                secret: opts[:secret])
        end

        def historical(id:, date:, secret: nil, **opts)
          slice(id: id, date: date, kind: :historical, secret: secret, **opts)
        end

        def null_day(id:, date:, secret: nil, **opts)
          coverage = Coverage.new(TimeWindow.day(date),
                                  [Constraint.new(metric: :amount, null: true),
                                   Constraint.new(metric: :count, null: true)])
          issue(id: id, kind: opts.delete(:kind) || :slice, coverages: [coverage],
                explicit_null: true, zone: opts[:zone] || "inventory",
                signer: opts[:signer] || "signed-slip", secret: secret)
        end

        private

        def slice_constraint_opts(opts)
          opts.slice(:count, :amount, :count_range, :amount_range,
                     :count_min, :count_max, :amount_min, :amount_max, :null)
        end
      end

      def revoked?
        @revoked
      end

      def signed?
        !@signature.nil? && valid_signature?
      end

      def signature_payload
        {
          id: @id, zone: @zone, kind: @kind, signer: @signer,
          issued_at: @issued_at.utc.iso8601,
          coverages: @coverages.map(&:to_h),
          ticket_ids: @ticket_ids.sort,
          explicit_null: @explicit_null
        }
      end

      def sign!(secret = nil)
        @signature = Support.sign_payload(signature_payload, secret)
        self
      end

      def signature_for(secret = nil)
        Support.sign_payload(signature_payload, secret)
      end

      def valid_signature?(secret = nil)
        return false if @signature.nil?
        Support.secure_equal?(@signature, signature_for(secret))
      end

      def verify!(secret = nil)
        unless valid_signature?(secret)
          raise InvalidSignature, "Receipt #{@id} has an invalid signature"
        end
        true
      end

      def fingerprint
        Support.fingerprint(signature_payload)
      end

      def dates
        @coverages.flat_map { |c| coverage_dates(c.window) }.uniq.sort
      end

      def intersects_day?(date)
        day = TimeWindow.day(date)
        @coverages.any? { |c| c.window.intersection(day) }
      end

      def revoke!(revocation_id)
        @revoked = true
        @revocation_id = revocation_id.to_s
      end

      def to_h
        {
          id: @id, zone: @zone, kind: @kind, signer: @signer, signature: @signature,
          issued_at: @issued_at.utc.iso8601, coverages: @coverages.map(&:to_h),
          ticket_ids: @ticket_ids, explicit_null: @explicit_null, revoked: @revoked,
          revocation_id: @revocation_id, metadata: @metadata
        }
      end

      def as_json(*)
        Support.canonical_hash(to_h)
      end

      private

      def coverage_dates(window)
        first = window.start.utc.to_date
        last = (window.end.utc - 1).to_date
        dates = []
        d = first
        while d <= last
          dates << d
          d += 1
        end
        dates
      end
    end
  end
end
