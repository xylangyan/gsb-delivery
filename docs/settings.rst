.. _settings:

========
Settings
========

.. currentmodule:: zeep.settings

.. versionadded:: 3.0

Context manager
---------------
You can set various options directly as attribute on the client or via a
context manager.

For example to let zeep return the raw response directly instead of processing
it you can do the following:

.. code-block:: python

    from zeep import Client
    from zeep import xsd

    client = Client('http://my-endpoint.com/production.svc?wsdl')

    with client.settings(raw_response=True):
        response = client.service.myoperation()

        # response is now a regular requests.Response object
        assert response.status_code == 200
        assert response.content

API
---

.. automodule:: zeep.settings
   :members:

Type evidence
-------------

Zeep can record *type evidence* on values it parses and use that evidence
when rendering the value back.  Evidence identifies the element by its real
namespace, the schema generation (``xsd:schema@version`` and location) which
provided the definition, and the complete selected type.  It also captures
the parsed type signature so a value can be inspected after it has been
persisted and reopened.

This matters when a station keeps more than one generation of the same
WSDL: the same QName may exist in both generations with different fields.

.. code-block:: python

    from zeep import Client

    client = Client('station_v1.wsdl')
    old = client.service.getReading()      # parsed with version 1

    client = Client('station_v2.wsdl')     # reloaded generation
    new = client.service.getReading()      # parsed with version 2

    # old and new both decode meter, but carry distinct evidence
    from zeep.xsd.evidence import get_evidence
    assert get_evidence(old).schema_version != get_evidence(new).schema_version

When an element is declared as a base type (for example ``ReadingBase``) and
the reply uses ``xsi:type`` to select a concrete type, that selected type is
recorded and is used again on re-render.  An explicit ``xsi:type`` which is
not registered in the active schema is kept as *pending*: the data the declared
base type can decode is available for inspection, but the value is not treated
as the declared type and is not re-sent with the unknown type claim.

Values without an explicit ``xsi:type`` are parsed using their declaration,
and values declared nillable still accept an actual ``xsi:nil``.

Disable this with:

.. code-block:: python

    from zeep import Client, Settings

    client = Client('station_v1.wsdl', settings=Settings(type_evidence=False))

    # or per call
    with client.settings(type_evidence=False):
        client.service.getReading()
