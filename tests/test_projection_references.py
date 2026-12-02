import unittest
from datetime import datetime, timezone, timedelta

from agentos.projections import node_ref, wait_age_seconds


class ProjectionReferenceTest(unittest.TestCase):
    def test_typed_reference_shape(self):
        self.assertEqual(node_ref("01M", "Mission", "Ship queue"),
                         {"id": "01M", "type": "Mission", "label": "Ship queue"})
        self.assertIsNone(node_ref(None, "Mission", None))

    def test_wait_age_is_nonnegative(self):
        now = datetime.now(timezone.utc)
        self.assertEqual(wait_age_seconds((now + timedelta(seconds=30)).isoformat(), now=now), 0)
        self.assertGreaterEqual(wait_age_seconds((now - timedelta(seconds=30)).isoformat(), now=now), 30)


if __name__ == "__main__": unittest.main()
