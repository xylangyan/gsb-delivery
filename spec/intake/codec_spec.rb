# frozen_string_literal: true

require 'spec_helper'
require 'rsolr/intake'

RSpec.describe RSolr::Intake::Codec do
  describe '.encode' do
    it 'uses the same www-form encoding as RSolr::Uri' do
      pairs = [['fq', 'me and you'], ['cat', '图书'], ['tag', '重复'], ['tag', '重复']]
      encoded = described_class.encode(pairs)

      expect(encoded).to eq(RSolr::Uri.params_to_solr(pairs))
      expect(encoded).to include('fq=me+and+you')
      expect(encoded).to include('cat=%E5%9B%BE%E4%B9%A6')
      expect(encoded).to include('tag=%E9%87%8D%E5%A4%8D&tag=%E9%87%8D%E5%A4%8D')
    end

    it 'keeps repeated keys and their order' do
      pairs = [['tag', 'a'], ['kw', 'x'], ['tag', 'b'], ['tag', 'a']]
      decoded = URI.decode_www_form(described_class.encode(pairs))
      expect(decoded).to eq(pairs.map { |key, value| [key, value] })
    end
  end

  describe '.decode' do
    it 'restores spaces, Chinese characters and duplicate multiplicity' do
      wire = 'cat=%E6%96%87%E5%AD%A6+%E5%B0%8F%E8%AF%B4&tag=%E9%87%8D%E5%A4%8D&tag=%E9%87%8D%E5%A4%8D'
      expect(described_class.decode(wire)).to eq(
        [['cat', '文学 小说'], ['tag', '重复'], ['tag', '重复']]
      )
    end

    it 'round-trips an ordered interleaved stream byte-for-byte' do
      pairs = [
        ['kw', '带空格 的词'], ['cat', '汉字 分类'],
        ['tag', '重复'], ['tag', '重复'], ['tag', '重复']
      ]
      expect(described_class.decode(described_class.encode(pairs))).to eq(pairs)
    end
  end

  describe '.wire_bytes' do
    it 'counts actual UTF-8 percent-encoded wire bytes' do
      wire = described_class.encode([['cat', '图书']])
      expect(wire).to eq('cat=%E5%9B%BE%E4%B9%A6')
      expect(described_class.wire_bytes(wire)).to eq(wire.bytesize)
      expect(described_class.wire_bytes(wire)).to eq(22)
    end
  end

  describe '.key_counts' do
    it 'counts duplicates and preserves first-seen order' do
      counts = described_class.key_counts([['b', 1], ['a', 2], ['b', 3], ['b', 4]])
      expect(counts).to eq('b' => 3, 'a' => 1)
      expect(counts.keys).to eq(['b', 'a'])
    end
  end
end
