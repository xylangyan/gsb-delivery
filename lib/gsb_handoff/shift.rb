# frozen_string_literal: true

require 'json'
require 'fileutils'

module GsbHandoff
  SHIFTS_FORMAT = 'gsb-shifts/1'

  # A mid-shift work order that re-registers one scope through the
  # native CookieJar.  Same name/domain/path replacement and the
  # native sort rules apply unchanged.
  class WorkOrder
    attr_reader :id, :registration

    def initialize(id:, registration:)
      @id = id.to_s
      @registration = registration
    end

    def self.from_hash(h)
      new(id: h['id'], registration: h['register'] || h['registration'] || {})
    end

    # Registers the corrected cookie in +jar+ at the synthetic clock.
    def apply(jar, clock, default_at)
      r = @registration
      created_at = r['created_at'] || default_at
      cookie = HTTP::Cookie.new(
        r['name'],
        r['value'].to_s,
        domain: r['domain'],
        for_domain: r.fetch('for_domain', false),
        path: r.fetch('path', '/'),
        secure: r.fetch('secure', false),
        httponly: r.fetch('httponly', false)
      )
      cookie.created_at = clock.at(created_at)
      if r.key?('expires_at') && !r['expires_at'].nil?
        cookie.expires = clock.at(r['expires_at'])
      elsif r.key?('max_age') && !r['max_age'].nil?
        cookie.max_age = Integer(r['max_age'])
      end
      cookie.instance_variable_set(:@gsb_ref_key, "wo:#{@id}")
      cookie.instance_variable_set(:@gsb_work_order_id, @id)
      jar.add(cookie)
      cookie
    end

    def to_h
      { 'id' => @id, 'register' => @registration }
    end
  end

  # One checked visit: synthetic time, destination address, work orders
  # applied before selection, and the frozen complete expected order.
  class StepDefinition
    attr_reader :index, :at, :url, :work_orders, :expected_order

    def initialize(index:, at:, url:, work_orders:, expected_order:)
      @index = index
      @at = at.to_s
      @url = url
      @work_orders = work_orders
      @expected_order = expected_order
    end

    def self.from_hash(h, index)
      expected = Array(h.dig('expect', 'order') || h['expected_order'])
      wos = Array(h['work_orders']).map { |w| WorkOrder.from_hash(w) }
      new(
        index: index,
        at: h['at'],
        url: h['url'],
        work_orders: wos,
        expected_order: expected
      )
    end

    def to_h
      {
        'index' => @index,
        'at' => @at,
        'url' => @url,
        'work_orders' => @work_orders.map(&:to_h),
        'expect' => { 'order' => @expected_order },
      }
    end
  end

  # A shift: a sequence of visits over one handoff artifact.
  class ShiftDefinition
    attr_reader :id, :title, :artifact, :steps, :tags

    def initialize(id:, title:, artifact:, steps:, tags: [])
      @id = id.to_s
      @title = title
      @artifact = artifact
      @steps = steps
      @tags = tags
    end

    def self.from_hash(h)
      steps = Array(h['steps']).each_with_index.map { |s, i| StepDefinition.from_hash(s, i) }
      new(
        id: h['id'],
        title: h['title'],
        artifact: h['artifact'] || 'handoff/cookies.txt',
        steps: steps,
        tags: Array(h['tags'])
      )
    end

    def scale?
      @tags.include?('scale')
    end

    # Group shifts verify exact restored time fields; the bulk scale
    # shift verifies order/membership of uniquely named routine records.
    def strict_times?
      @tags.include?('strict-times')
    end

    def to_h
      {
        'id' => @id,
        'title' => @title,
        'artifact' => @artifact,
        'tags' => @tags,
        'steps' => @steps.map(&:to_h),
      }
    end
  end

  # The full shift suite attached to a fixture root.
  class ShiftSuite
    attr_reader :format, :clock_anchor_unix, :shifts, :base_dir

    def initialize(shifts, clock_anchor_unix:, base_dir:, format: SHIFTS_FORMAT)
      @shifts = shifts
      @clock_anchor_unix = clock_anchor_unix
      @base_dir = base_dir
      @format = format
    end

    def self.from_json(text, base_dir:)
      data = JSON.parse(text)
      raise ArgumentError, "unsupported shifts format: #{data['format'].inspect}" unless data['format'] == SHIFTS_FORMAT

      shifts = Array(data['shifts']).map { |h| ShiftDefinition.from_hash(h) }
      new(shifts, clock_anchor_unix: data['clock_anchor_unix'] || 1_893_456_000, base_dir: base_dir, format: data['format'])
    rescue JSON::ParserError => e
      raise ArgumentError, "invalid shifts JSON: #{e.message}"
    end

    def self.from_file(path)
      path = File.expand_path(path)
      from_json(File.binread(path), base_dir: File.dirname(path))
    end

    def find(id)
      @shifts.find { |s| s.id == id } || raise(KeyError, "unknown shift #{id.inspect}")
    end

    def to_h
      {
        'format' => @format,
        'clock_anchor_unix' => @clock_anchor_unix,
        'shifts' => @shifts.map(&:to_h),
      }
    end

    def to_json(*args)
      JSON.pretty_generate(to_h, *args) + "\n"
    end
  end

  # Immutable per-shift evidence.  Snapshots hold plain JSON-able refs;
  # later visits or later shifts can never mutate them.
  class ShiftReport
    attr_reader :shift_id, :title, :artifact, :step_reports

    def initialize(shift, step_reports)
      @shift_id = shift.id
      @title = shift.title
      @artifact = shift.artifact
      @step_reports = step_reports
    end

    def passed?
      @step_reports.all?(&:passed)
    end

    def first_failure
      @step_reports.find { |r| !r.passed }
    end

    def to_h
      {
        'shift_id' => @shift_id,
        'title' => @title,
        'artifact' => @artifact,
        'passed' => passed?,
        'steps' => @step_reports.map(&:to_h),
        'first_failure' => first_failure&.to_h,
      }
    end
  end

  # Runs shifts against handoff documents.  Every shift gets a fresh
  # native jar seeded from the same artifact bytes and the same
  # supplement/overrides; work-order mutations stay inside that jar.
  class Replay
    def initialize(clock: Clock.new(1_893_456_000), document_store: nil)
      @clock = clock
      @outbound = Outbound.new(clock)
      @diff = DiffEngine.new(clock)
      @documents = document_store || DocumentStore.new(clock: clock)
    end

    # Runs one shift with the given override map (see
    # HandoffDocument#jar_with_overrides).  +mode+ forces the
    # comparison mode: :full (identity/order plus precise time fields)
    # or :outbound (what the request carries).  When nil the shift's
    # own tag decides.
    def run_shift(shift, overrides = {}, mode: nil)
      document = @documents.for(shift.artifact, base_dir: @documents.base_dir)
      jar = document.jar_with_overrides(overrides)
      strict_times =
        case mode
        when :full then true
        when :outbound then false
        when nil then shift.strict_times?
        else raise ArgumentError, "unknown comparison mode #{mode.inspect}"
        end

      step_reports = shift.steps.map do |step|
        step.work_orders.each { |wo| wo.apply(jar, @clock, step.at) }
        actual_refs = @outbound.select_refs(jar, step.url, step.at)
        @diff.compare(step, actual_refs, jar: jar, document: document, strict_times: strict_times)
      end

      ShiftReport.new(shift, step_reports)
    end

    # Runs all shifts.  +skip_scale+ is used by the optimizer's
    # per-candidate gate: the thousands-of-routine-records scale shift
    # is invariant to the small conflict-group overrides and is
    # evaluated once by the final full verification.
    def run_suite(suite, overrides = {}, skip_scale: false, only: nil, mode: nil)
      shifts = suite.shifts
      shifts = shifts.reject(&:scale?) if skip_scale
      shifts = shifts.select { |s| only.include?(s.id) } if only
      shifts.map { |shift| run_shift(shift, overrides, mode: mode) }
    end

    def run_supplement(suite, supplement, skip_scale: false)
      overrides = supplement.override_map
      run_suite(suite, overrides, skip_scale: skip_scale)
    end
  end

  # Caches HandoffDocument instances by resolved artifact path.
  class DocumentStore
    attr_reader :base_dir, :clock

    def initialize(base_dir: nil, clock: Clock.new(1_893_456_000))
      @base_dir = base_dir
      @clock = clock
      @cache = {}
    end

    def base_dir=(dir)
      @base_dir = dir
      @cache.clear
    end

    def for(artifact, base_dir: nil)
      dir = base_dir || @base_dir
      path = if File.absolute_path?(artifact)
               artifact
             elsif dir
               File.join(dir, artifact)
             else
               File.expand_path(artifact)
             end
      @cache[path] ||= HandoffDocument.new(path, clock: @clock)
    end
  end
end
