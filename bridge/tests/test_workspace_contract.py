import unittest

from bridge import workspace_contract as wc


class ContractTest(unittest.TestCase):
    def test_unit_ref_key_and_description(self):
        ref = wc.UnitRef("slide", 3, "Revenue")
        self.assertEqual(ref.key, "slide:3")
        self.assertEqual(ref.describe(), 'slide 3 ("Revenue")')
        self.assertEqual(wc.UnitRef("sheet", 1).describe(), "sheet 1")

    def test_ids_are_unique_hex(self):
        a, b = wc.new_id(), wc.new_id()
        self.assertNotEqual(a, b)
        int(a, 16)

    def test_final_states_are_task_states(self):
        self.assertTrue(set(wc.FINAL_TASK_STATES) <= set(wc.TASK_STATES))


if __name__ == "__main__":
    unittest.main()
