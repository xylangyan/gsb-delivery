require "spec_helper"

RSpec.describe BatchLoader::Middleware do
  describe '#call' do
    it 'returns the result from the app' do
      app = ->(_env) { 1 }
      middleware = BatchLoader::Middleware.new(app)

      expect(middleware.call(nil)).to eq(1)
    end

    it 'clears the Executor' do
      app = ->(_) { nil }
      middleware = BatchLoader::Middleware.new(app)
      BatchLoader::Executor.ensure_current

      expect {
        middleware.call(nil)
      }.to change {
        BatchLoader::Executor.current
      }.to(nil)
    end

    it 'closes the current Review without touching other reviews' do
      app = ->(_) do
        BatchLoader::Review.open(:other, groups: [:device])
        BatchLoader::Review.open(:request, groups: [:device])
      end
      middleware = BatchLoader::Middleware.new(app)

      middleware.call(nil)

      expect(BatchLoader::Review.find(:request)).to be_nil
      expect(BatchLoader::Review.find(:other)).not_to be_nil
    ensure
      BatchLoader::Review.clear_registry!
    end
  end
end
