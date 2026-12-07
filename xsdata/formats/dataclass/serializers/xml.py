from dataclasses import dataclass, field, replace
from io import StringIO, TextIOBase
from typing import Any

from xsdata.formats.dataclass.serializers.config import SerializerConfig
from xsdata.formats.dataclass.serializers.mixins import (
    EventGenerator,
    XmlWriter,
)
from xsdata.formats.dataclass.serializers.writers import DEFAULT_XML_WRITER
from xsdata.utils import namespaces


def occurrence_serializer_config() -> SerializerConfig:
    """Return a serializer config with occurrence preservation enabled."""
    return SerializerConfig(preserve_occurrences=True)


@dataclass
class XmlSerializer(EventGenerator):
    """Xml serializer for data classes.

    Args:
        config: The serializer config instance
        context: The models context instance
        writer: The xml writer class
    """

    writer: type[XmlWriter] = field(default=DEFAULT_XML_WRITER)

    def render(self, obj: Any, ns_map: dict | None = None) -> str:
        """Serialize the input model instance to xml string.

        Args:
            obj: The input model instance to serialize
            ns_map: A user defined namespace prefix-URI map

        Returns:
            The serialized xml string output.
        """
        output = StringIO()
        self.write(output, obj, ns_map)
        return output.getvalue()

    def write(self, out: TextIOBase, obj: Any, ns_map: dict | None = None) -> None:
        """Serialize the given object to the output text stream.

        Args:
            out: The output text stream
            obj: The input model instance to serialize
            ns_map: A user defined namespace prefix-URI map
        """
        events = self.generate(obj)
        handler = self.writer(
            config=self.config,
            output=out,
            ns_map=namespaces.clean_prefixes(ns_map) if ns_map else {},
        )
        handler.write(events)


@dataclass
class OccurrenceXmlSerializer(XmlSerializer):
    """Xml serializer that replays sequence occurrence ordinals and states.

    Use this serializer (or ``SerializerConfig(preserve_occurrences=True)``)
    together with :class:`OccurrenceXmlParser` to roundtrip documents whose
    repeated groups keep both explicit nil and absent occurrences.

    Args:
        config: The serializer config instance, defaults to occurrence mode
        context: The models context instance
        writer: The xml writer class
    """

    config: SerializerConfig = field(default_factory=occurrence_serializer_config)

    def __post_init__(self) -> None:
        """Copy the config and force occurrence preservation."""
        if not self.config.preserve_occurrences:
            self.config = replace(self.config, preserve_occurrences=True)
