# Destination that acquires a real (fake) volume during construction and
# registers a revocable resource ticket for it with the active managed run.
# It can be configured to raise from the constructor (after registering) or
# from close, to exercise rollback and acknowledgement behaviour.
class ManagedTicketDestination
  attr_reader :name, :ticket_key, :written_rows, :close_calls

  def initialize(name, store, options = {})
    @name = name
    @store = store
    @ticket_key = options.fetch(:ticket, name).to_sym
    @written_rows = []
    @close_calls = 0
    @fail_close = options.fetch(:fail_close, false)

    @store.acquire(@ticket_key)
    Kiba::Managed.register(
      @ticket_key,
      @store.revoker_for(@ticket_key),
      depends_on: options[:depends_on]
    )

    raise options[:constructor_message] if options[:fail_in_constructor]
  end

  def write(row)
    @written_rows << row
  end

  def close
    @close_calls += 1
    raise "destination #{@name} close failed" if @fail_close
  end
end
