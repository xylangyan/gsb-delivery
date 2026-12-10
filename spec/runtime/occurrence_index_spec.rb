require 'spec_helper'

module OccurrenceIndexSpec
  # Explicitly marks the zero-width default nodes produced by r0.
  module Default; end
end

describe Treetop::Runtime::OccurrenceIndex do
  describe "a grammar reusing one marked empty rule through shared references" do
    testing_grammar(%{
      grammar Test
        rule main
          '甲' r2 '乙'
        end
        rule r0
          '' <OccurrenceIndexSpec::Default>
        end
        rule r1
          r0 r0
        end
        rule r2
          r1 r1
        end
      end
    }.tabto(0))

    let(:result) { parse('甲乙') }
    let(:index) { described_class.new(result, OccurrenceIndexSpec::Default) }

    it "counts each marked node once per referencing position" do
      index.size.should == 4
      index.count.should == 4
      index.total.should == 4
    end

    it "locates occurrences by zero-based preorder index" do
      [[1, 0, 0], [1, 0, 1], [1, 1, 0], [1, 1, 1]].each_with_index do |path, i|
        occurrence = index.occurrence_at(i)
        occurrence.path.should == path
        occurrence.text.should == ''
        occurrence.byte_interval.should == (3...3)
      end
      index[2].path.should == [1, 1, 0]
    end

    it "raises IndexError outside the occurrence range" do
      lambda { index.occurrence_at(-1) }.should raise_error(IndexError)
      lambda { index.occurrence_at(4) }.should raise_error(IndexError)
    end

    it "lets each returned path be walked from the root along elements" do
      occurrence = index.occurrence_at(3)
      node = result
      occurrence.path.each { |child_index| node = node.elements[child_index] }
      node.should be_a_kind_of(OccurrenceIndexSpec::Default)
      node.should be_empty
      index.byte_interval(node).should == (3...3)
    end

    it "verifies lazy character elements in bytes, charging the following real character only what it consumed" do
      index.occurrence_at(0) # force lazy element instantiation along the way
      first, last = result.elements[0], result.elements[2]
      first.text_value.should == '甲'
      index.byte_interval(first).should == (0...3)
      last.text_value.should == '乙'
      index.byte_interval(last).should == (3...6)
    end

    it "keeps a held result queryable while other parses proceed, even on the same parser" do
      parser = parser_class_under_test.new
      first_result = parser.parse('甲乙')
      first_index = described_class.new(first_result, OccurrenceIndexSpec::Default)

      parser.parse('甲乙') # another ticket, resetting the parser's node cache
      parser_class_under_test.new.parse('甲乙')

      first_index.size.should == 4
      first_index.occurrence_at(3).path.should == [1, 1, 1]
      first_index.occurrence_at(3).byte_interval.should == (3...3)
    end
  end

  describe "an accepted tree whose failed alternative also built marked nodes" do
    testing_grammar(%{
      grammar Test
        rule main
          '甲' r0 '丙' / '甲' r2 '乙'
        end
        rule r0
          '' <OccurrenceIndexSpec::Default>
        end
        rule r1
          r0 r0
        end
        rule r2
          r1 r1
        end
      end
    }.tabto(0))

    it "does not count nodes only tried by the failed branch" do
      index = described_class.new(parse('甲乙'), OccurrenceIndexSpec::Default)
      index.size.should == 4
    end
  end

  describe "a template doubling the marked rule thirty times" do
    rules = ["rule r0\n  '' <OccurrenceIndexSpec::Default>\nend"]
    1.upto(30) do |i|
      rules << "rule r#{i}\n  r#{i - 1} r#{i - 1}\nend"
    end
    testing_grammar(%{
      grammar Test
        rule main
          '甲' r30 '乙'
        end
        #{rules.join("\n")}
      end
    }.tabto(0))

    let(:index) { described_class.new(parse('甲乙'), OccurrenceIndexSpec::Default) }

    it "counts 2**30 occurrences without expanding the index" do
      index.size.should == 2**30
      # One entry per distinct node that actually exists: the root, the two
      # lazy character elements, and r0..r30.
      index.instance_variable_get(:@occurrence_counts).size.should be < 100
    end

    it "locates the first, middle, and last occurrences directly" do
      first = index.occurrence_at(0)
      first.path.should == [1] + [0] * 30
      first.byte_interval.should == (3...3)
      first.text.should == ''

      middle = index.occurrence_at(2**29)
      middle.path.should == [1, 1] + [0] * 29
      middle.byte_interval.should == (3...3)

      last = index.occurrence_at(2**30 - 1)
      last.path.should == [1] + [1] * 30
      last.byte_interval.should == (3...3)
    end
  end
end
