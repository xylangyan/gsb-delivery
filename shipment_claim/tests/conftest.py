import os.path

import pytest

from shipment_claim.registry import VersionedRegistry

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
ARCHIVES = os.path.join(ROOT, "shipment_claim", "archives")
LOCALES = os.path.join(ROOT, "src", "pycountry", "locales")
MANIFESTS = os.path.join(ROOT, "shipment_claim", "manifests")


@pytest.fixture(scope="session")
def registry():
    return VersionedRegistry(ARCHIVES, LOCALES, MANIFESTS)
