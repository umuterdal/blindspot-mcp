import unittest


class PaginationValidationTests(unittest.TestCase):
    """bool is an int subclass in Python; pagination must reject it."""

    def test_rejects_bool_for_start_index_and_max_results(self):
        from blindspot.utils.validation import ValidationHelper

        self.assertIsNotNone(ValidationHelper.validate_pagination(True, 10))
        self.assertIsNotNone(ValidationHelper.validate_pagination(False, 10))
        self.assertIsNotNone(ValidationHelper.validate_pagination(0, True))
        self.assertIsNotNone(ValidationHelper.validate_pagination(0, False))
        self.assertIsNone(ValidationHelper.validate_pagination(0, 10))
        self.assertIsNone(ValidationHelper.validate_pagination(5, None))


if __name__ == "__main__":
    unittest.main()
