"""Run the real disposable PostgreSQL review proof through the unittest gate."""
import unittest

from tests.native_case import postgres_binaries
from tools.postgres_library_review_proof import prove


class LibraryReviewsNativeTest(unittest.TestCase):
    def test_durable_reviews_and_permission_boundaries(self):
        result = prove(postgres_binaries())
        self.assertFalse(result.pop('production_connected'))
        self.assertTrue(result)
        self.assertTrue(all(result.values()), result)
