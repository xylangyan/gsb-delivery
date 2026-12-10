require "spec_helper"

RSpec.describe "GraphQL review integration" do
  DeviceRecord = Struct.new(:id)

  class ReviewGraphqlDeviceBackend
    attr_reader :call_count

    def initialize(data)
      @data = data
      @call_count = 0
      @mutex = Mutex.new
    end

    def fetch(ids)
      @mutex.synchronize { @call_count += 1 }
      ids.filter_map { |id| [id, DeviceRecord.new(id)] if @data.key?(id) }
    end
  end

  class ReviewGraphqlUnitBackend
    attr_reader :call_count

    def initialize(data, failure: nil)
      @data = data
      @failure = failure
      @call_count = 0
      @mutex = Mutex.new
    end

    def fetch(ids)
      @mutex.synchronize { @call_count += 1 }
      raise @failure if @failure

      ids.filter_map { |id| [id, @data[id]] if @data.key?(id) }
    end
  end

  let(:device_backend) { ReviewGraphqlDeviceBackend.new({"d1" => true}) }
  let(:unit_backend) { ReviewGraphqlUnitBackend.new({"u1" => "UNIT1"}) }

  def build_schema(device_backend: nil, unit_backend: nil)
    device_backend ||= self.device_backend
    unit_backend ||= self.unit_backend

    device_type = Class.new(GraphQL::Schema::Object) do
      graphql_name "ReviewDevice"
      field :id, GraphQL::Types::ID, null: false
    end

    query_type = Class.new(GraphQL::Schema::Object) do
      graphql_name "ReviewQuery"

      field :device, device_type, null: false
      field :unit, String, null: true

      define_method(:device) do
        BatchLoader::GraphQL.for("d1").batch(
          key: :review_gql_device, review_group: :device,
          depends_on: [{group: :unit, item: "u1"}]
        ) do |ids, loader|
          device_backend.fetch(ids).each { |id, record| loader.call(id, record) }
        end
      end

      define_method(:unit) do
        BatchLoader::GraphQL.for("u1").batch(key: :review_gql_unit, review_group: :unit) do |ids, loader|
          unit_backend.fetch(ids).each { |id, value| loader.call(id, value) }
        end
      end
    end

    Class.new(GraphQL::Schema) do
      query query_type
      use BatchLoader::GraphQL
    end
  end

  after do
    BatchLoader::Review.clear_registry!
  end

  it "commits a two-column query only after both groups settle and fetches each source once" do
    schema = build_schema
    result = nil
    review = BatchLoader::Review.open(:graphql, groups: [:device, :unit]) do |rev|
      result = schema.execute("{ device { id } unit }")
      rev.commit!
      rev
    end

    expect(result.to_h["data"]).to eq("device" => {"id" => "d1"}, "unit" => "UNIT1")
    expect(review).to be_committed
    expect(review.group_effective?(:device)).to eq(true)
    expect(review.group_effective?(:unit)).to eq(true)
    expect(device_backend.call_count).to eq(1)
    expect(unit_backend.call_count).to eq(1)
  end

  it "keeps the device column readable but not effective when the unit group fails" do
    failing_unit = ReviewGraphqlUnitBackend.new({}, failure: RuntimeError.new("unit down"))
    schema = build_schema(unit_backend: failing_unit)
    review = nil
    result = nil

    surfaced_error = nil
    review = BatchLoader::Review.open(:graphql_fail, groups: [:device, :unit]) do |rev|
      begin
        schema.execute("{ device { id } unit }")
      rescue RuntimeError => error
        surfaced_error = error
      end
      rev.commit!
      rev
    end

    expect(surfaced_error.message).to eq("unit down")

    device_term = review.terms_for_group(:device).find { |term| term.item == "d1" }
    expect(device_term.status).to eq(:delivered)
    expect(device_term.value).to be_a(DeviceRecord)
    expect(review).to be_failed
    expect(review).not_to be_committed
    expect(review.group_effective?(:unit)).to eq(false)
    expect(device_backend.call_count).to eq(1)
    expect(failing_unit.call_count).to eq(1)

    expect(review.dependency_chain_for(device_term.batch_key, "d1").map(&:last)).to include("u1")
  end
end
