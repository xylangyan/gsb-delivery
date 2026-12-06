# frozen_string_literal: true

module GsbHandoff
  # Selects the cookies that would be sent to a synthetic address at a
  # synthetic instant.
  #
  # Validity and URI matching use HTTP::Cookie's own predicates
  # (expired? with an explicit time, valid_for_uri?), and ordering uses
  # the native HTTP::Cookie#<=> rule (name, longer path first, older
  # creation first, then value).  The store is traversed directly so
  # HashStore's real-clock expiry purge (which belongs to live
  # browsing) never mutates a replay jar.
  class Outbound
    def initialize(clock)
      @clock = clock
    end

    # Returns the sorted array of native cookies for +url+ at +at+.
    def select(jar, url, at)
      time = @clock.at(at)
      uri = HTTP::Cookie::URIParser.parse(url)
      StoreSnapshot.for_uri(jar, uri).select do |cookie|
        !cookie.expired?(time) && cookie.valid_for_uri?(uri)
      end.sort
    end

    # Builds stable, JSON-serializable refs for an ordered cookie list.
    def refs(cookies)
      cookies.map { |cookie| RefBuilder.build(cookie, @clock) }
    end

    def select_refs(jar, url, at)
      refs(select(jar, url, at))
    end
  end

  # Reads cookie objects held by a HashStore backing a jar.
  class StoreSnapshot
    def self.root(jar)
      store = jar.respond_to?(:store) ? jar.store : jar
      store.instance_variable_get(:@jar)
    end

    def self.all_cookies(jar)
      root = root(jar)
      return [] unless root.is_a?(Hash)

      root.each_value.flat_map do |paths|
        paths.each_value.flat_map { |name_hash| name_hash.values }
      end
    end

    # Narrows the store to the domain/path buckets that can possibly
    # match +uri+ (host itself and every parent-domain bucket with a
    # path matching the request path).  The native
    # Cookie#valid_for_uri? predicate remains the authoritative gate.
    def self.for_uri(jar, uri)
      root = root(jar)
      return [] unless root.is_a?(Hash) && uri.respond_to?(:host) && uri.host

      candidates = []
      host_labels = uri.host.split('.')
      domain_buckets = host_labels.each_index.map { |i| host_labels[i..].join('.') }

      domain_buckets.each do |domain|
        paths = root[domain]
        next unless paths.is_a?(Hash)

        request_path = uri.path.to_s.empty? ? '/' : uri.path
        paths.each do |path, name_hash|
          next unless HTTP::Cookie.path_match?(path, request_path)
          candidates.concat(name_hash.values)
        end
      end
      candidates
    end
  end

  # Converts a native cookie into a stable reference carrying the
  # binding record number (for handoff records) or the work-order id
  # (for mid-shift re-registrations) and the exact synthetic fields.
  class RefBuilder
    def self.build(cookie, clock)
      record_no = cookie.instance_variable_get(:@gsb_record_no)
      custom_ref = cookie.instance_variable_get(:@gsb_ref_key)
      work_order_id = cookie.instance_variable_get(:@gsb_work_order_id)

      ref = custom_ref || (record_no ? "rec:#{record_no}" : "cookie:#{cookie.name}@#{cookie.domain}#{cookie.path}")

      expires = cookie.expires
      {
        'ref' => ref,
        'record_no' => record_no,
        'work_order_id' => work_order_id,
        'name' => cookie.name,
        'value' => cookie.value,
        'domain' => cookie.domain,
        'domain_field' => cookie.for_domain? ? ".#{cookie.domain}" : cookie.domain,
        'for_domain' => cookie.for_domain?,
        'path' => cookie.path,
        'secure' => cookie.secure?,
        'httponly' => cookie.httponly?,
        'created_at' => clock.decimal_of(cookie.created_at),
        'expires_at' => expires ? clock.decimal_of(expires) : nil,
      }
    end
  end
end
