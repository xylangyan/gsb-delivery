# frozen_string_literal: true

module DBF
  module Provenance
    # Operations an edit voucher (交班单/更正单) or a receipt (回执) may
    # perform on the rows of one volume, in the volume's current physical
    # order, before the pack runs.
    module Ops
      # Undelete the record at physical row +at+ (唤回一条仍在场的旧单).
      Recall = Data.define(:at)

      # Mark the record at physical row +at+ as deleted; it keeps occupying
      # its row until the pack removes it.
      Delete = Data.define(:at)

      # Overwrite the field bytes of the record at physical row +at+.
      Modify = Data.define(:at, :to)

      # Overwrite the field bytes of the record that sat at physical +row+
      # of an earlier +volume+ — a correction addressed by the old volume's
      # original row number (旧卷原行号). The record must still be present:
      # a record already purged by a pack can never be rewritten, and
      # writing the same values onto a new row does not bring it back
      # (清掉后的旧单不能通过写同值再冒充).
      ModifyRef = Data.define(:volume, :row, :to)

      # Append a brand-new record; it receives its own independent
      # occurrence number (发生号) and never shares an identity with any
      # original record.
      Append = Data.define(:signature)
    end
  end
end
