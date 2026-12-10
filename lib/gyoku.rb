require "gyoku/version"
require "gyoku/namespace"
require "gyoku/namespaced_hash"
require "gyoku/hash"

module Gyoku
  # Converts a given Hash +key+ with +options+ into an XML tag.
  def self.xml_tag(key, options = {})
    XMLKey.create(key, options)
  end

  # Translates a given +hash+ with +options+ to XML.
  def self.xml(hash, options = {})
    return NamespacedHash.to_xml(hash, options) if Namespace.enabled?(options)

    Hash.to_xml hash.dup, options
  end
end
