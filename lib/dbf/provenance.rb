# frozen_string_literal: true

module DBF
  # DBF::Provenance reconstructs which original ledger record (原单) each row
  # of a packed (清档) xBase archive descends from.
  #
  # The evidence it works with:
  #
  # * the original DBF snapshots before and after each pack (Volumes, 卷),
  #   read-only — the original files are never written (原 DBF 不写);
  # * edit vouchers (交班单/更正单) carrying physical row numbers, each
  #   allowing one or more alternative courses of old operations;
  # * pack orders (清档单) that may cover two databases of the same batch,
  #   giving each database its own permitted actions while sharing one
  #   choice cell (签选格) that must take the same value in both places;
  # * genuine successful receipts (回执) recording operations that certainly
  #   happened, such as "modify original row 1 to Y".
  #
  # Row numbers are counted per volume from zero and a deletion flag still
  # occupies its row; only a pack removes the flagged rows, in current
  # order. A correction addressed by an old row number can recall a record
  # that is still present or modify its values, but a record already purged
  # by a pack can never be brought back or impersonated by writing the same
  # values again. Records appended later receive their own independent
  # occurrence numbers (发生号).
  #
  # Solving a Ledger yields every history (经过) that reads back all
  # volumes, and from those histories the established physical-row
  # correspondences, the originals established as removed, and the ranges
  # still pending verification (待核范围).
  module Provenance
  end
end

require 'dbf/provenance/identity'
require 'dbf/provenance/volume'
require 'dbf/provenance/ops'
require 'dbf/provenance/pack_voucher'
require 'dbf/provenance/ledger'
