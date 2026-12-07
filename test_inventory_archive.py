import unittest

from verify_inventory_archive import main


class InventoryArchiveScenarioTest(unittest.IsolatedAsyncioTestCase):
    async def test_gsb1109_personal_62267_acceptance_scenario(self) -> None:
        await main()


if __name__ == "__main__":
    unittest.main()
