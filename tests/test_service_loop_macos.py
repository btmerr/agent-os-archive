"""Real Seatbelt success and failure through the detached service pipeline."""

import sys
import unittest

from tests import test_service_loop as lifecycle


@unittest.skipUnless(sys.platform == "darwin", "requires macOS Seatbelt")
class ServiceLoopMacTest(lifecycle.ServiceLoopFixture):
    _service = lifecycle.ServiceLoopTest._service
    _wait_state = lifecycle.ServiceLoopTest._wait_state
    _run = lifecycle.ServiceLoopTest._run
    test_full_loop_reaches_delivery_gate = lifecycle.ServiceLoopTest.test_full_loop_reaches_delivery_gate
    test_verification_failure_fails_mission = lifecycle.ServiceLoopTest.test_verification_failure_fails_mission


if __name__ == "__main__":
    unittest.main()
