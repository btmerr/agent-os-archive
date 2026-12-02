"""Mac proof: real Codable review tests in the logic-only scheme.

It builds for the iOS simulator, which the automatic gates cannot do
reliably: the landing gate selects only the Command Line Tools, and the
restricted pre-landing environment failed it even with Xcode present. So it
is an explicit proof, run on a Mac with Xcode selected:

    AGENTOS_IOS_NATIVE_PROOF=1 python3 -m unittest tests.test_ios_review_threads_native
"""

import os
import sys
import unittest

from tools import verify_ios_contract

ENABLE = "AGENTOS_IOS_NATIVE_PROOF"


@unittest.skipUnless(sys.platform == "darwin", "native contract proof requires macOS")
@unittest.skipUnless(os.environ.get(ENABLE) == "1", f"set {ENABLE}=1 to run the native contract proof")
class ReviewThreadsNativeTest(unittest.TestCase):
    def test_native_review_contract(self):
        # Deliberately bypass evaluate()/changed-path detection: a committed
        # candidate owes this proof even when its working tree is clean.
        self.assertEqual(verify_ios_contract.run_native_proof(), 0)


if __name__ == "__main__":
    unittest.main()
