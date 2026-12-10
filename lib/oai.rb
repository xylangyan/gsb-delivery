require 'rubygems'
require 'date'

# Sub projects (client, provider) require their own libraries so the user
# can selectively load them.
require 'oai/client'
require 'oai/provider'

# Batch harvesting ledger: independent dispatch/page/retry records, per-batch
# resumption scope, day/second date semantics and downstream receipt recovery.
require 'oai/batch_harvest'

