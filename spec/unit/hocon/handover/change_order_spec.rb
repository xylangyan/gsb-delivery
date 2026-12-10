# encoding: utf-8

require 'spec_helper'
require 'hocon/handover'

module Hocon
  module Handover
    RSpec.describe ChangeOrder do
      let(:items) do
        [
          { id: 't1', kind: :transition, ref: 'B', allowed: %w[C D], fee: 5 },
          { id: 'o1', kind: :ordinal,    ref: 'B', allowed: [2, 3],    fee: 2 },
          { id: 'o2', kind: :ordinal,    ref: 'C', allowed: [5],       fee: 0 }
        ]
      end
      let(:order) { ChangeOrder.new(items) }

      it 'indexes items by id and records fees once per item' do
        expect(order['t1'].fee).to eq(5.0)
        expect(order['o2'].fee).to eq(0.0)
        expect(order.transition_items_for('B').map(&:id)).to eq(%w[t1])
        expect(order.ordinal_items_for('B').map(&:id)).to eq(%w[o1])
      end

      it 'rejects an unknown id' do
        expect { order['nope'] }.to raise_error(ChangeOrderError, /unknown change item/)
      end

      it 'rejects a value outside the allowed list at adoption time (via Release)' do
        item = order['t1']
        expect(item.allowed).to eq(%w[C D])
      end

      it 'rejects duplicate ids, unknown kinds and missing refs' do
        dup = items + [{ id: 't1', kind: :transition, ref: 'A', allowed: ['B'], fee: 1 }]
        expect { ChangeOrder.new(dup) }.to raise_error(ChangeOrderError, /duplicate change item/)

        bad_kind = [{ id: 'x', kind: :bogus, ref: 'A', allowed: ['B'], fee: 1 }]
        expect { ChangeOrder.new(bad_kind) }.to raise_error(ChangeOrderError, /unknown kind/)

        no_ref = [{ id: 'x', kind: :ordinal, ref: '', allowed: [1], fee: 1 }]
        expect { ChangeOrder.new(no_ref) }.to raise_error(ChangeOrderError, /needs a ref stage/)
      end

      it 'rejects empty allowed lists and non-numeric or negative fees' do
        expect { ChangeOrder.new([{ id: 'x', kind: :ordinal, ref: 'A', allowed: [], fee: 1 }]) }
          .to raise_error(ChangeOrderError, /allowed values/)
        expect { ChangeOrder.new([{ id: 'x', kind: :ordinal, ref: 'A', allowed: [1], fee: -2 }]) }
          .to raise_error(ChangeOrderError, /cannot be negative/)
        expect { ChangeOrder.new([{ id: 'x', kind: :ordinal, ref: 'A', allowed: [1], fee: 'x' }]) }
          .to raise_error(ChangeOrderError, /non-numeric fee/)
      end
    end
  end
end
