import unittest

from workro.schema import unique_object


class UniqueObjectTests(unittest.TestCase):
    def test_distinct_keys_return_dict(self):
        pairs = [("first", 1), ("second", 2)]
        self.assertDictEqual(unique_object(pairs), {"first": 1, "second": 2})

    def test_repeated_key_raises_value_error(self):
        with self.assertRaises(ValueError):
            unique_object([("first", 1), ("first", 2)])
