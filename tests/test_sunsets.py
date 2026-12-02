"""Historical compatibility remains until its graph epoch is retired."""

from pathlib import Path
import unittest

from agentos.mission import CURRENT_GRAPH_EPOCH
from agentos.sunsets import EPOCH_SUNSETS

ROOT = Path(__file__).resolve().parents[1]


def _probe_present(path: Path, pattern: str) -> bool:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    return pattern in text


def _check_epoch_entry(entry, current_epoch, present):
    """Return a failure message, or None if the entry is still pending."""
    slug, file, pattern, introducing_epoch, successor, why = entry
    if not present:
        return (
            f"epoch-sunset {slug!r}: probe {pattern!r} no longer found in "
            f"{file} - path deleted - remove this sunset entry in the "
            "same change")
    if current_epoch is None or current_epoch <= introducing_epoch:
        return None
    return (
        f"epoch-sunset {slug!r} introduced at graph epoch {introducing_epoch}, "
        f"now at epoch {current_epoch}: {file} still matches {pattern!r}. "
        f"{why} Successor: {successor}. Legal moves: delete the path "
        "(retiring the shim), or pin a new introducing epoch in "
        "agentos/sunsets.py as a deliberate, owner-visible diff.")


class SeededEpochRegistryTest(unittest.TestCase):
    """Every seeded epoch-gated path is either still pending or flags the
    two legal moves, judged against the graph's current declared epoch."""

    def test_current_graph_epoch_is_two(self):
        # Guards against silent drift: if this ever changes, it means the
        # epoch-3 cut happened and every EPOCH_SUNSETS entry pinned to 2
        # needs a deliberate look, not a quiet pass.
        self.assertEqual(CURRENT_GRAPH_EPOCH, 2)

    def test_each_seeded_epoch_entry_is_pending_or_flags_the_two_legal_moves(self):
        for entry in EPOCH_SUNSETS:
            slug = entry[0]
            file, pattern = entry[1], entry[2]
            with self.subTest(slug=slug):
                present = _probe_present(ROOT / file, pattern)
                failure = _check_epoch_entry(entry, CURRENT_GRAPH_EPOCH, present)
                if failure is not None:
                    self.fail(failure)


class EpochMechanismTest(unittest.TestCase):
    """The epoch-gate check logic itself, proven with a fixture and an
    injected epoch -- exercised without waiting for a real epoch cut."""

    FIXTURE = (
        "fixture-epoch-shim",
        "tests/fixtures/does_not_exist.py",
        "FIXTURE_MARKER",
        2,
        "the epoch-3 cut",
        "Fixture entry exercising the epoch-sunset mechanism in isolation.",
    )

    def test_entry_passes_at_its_introducing_epoch(self):
        self.assertIsNone(
            _check_epoch_entry(self.FIXTURE, current_epoch=2, present=True))

    def test_entry_passes_at_any_epoch_at_or_before_introducing(self):
        self.assertIsNone(
            _check_epoch_entry(self.FIXTURE, current_epoch=1, present=True))

    def test_entry_fails_at_the_very_next_epoch(self):
        failure = _check_epoch_entry(self.FIXTURE, current_epoch=3, present=True)
        self.assertIsNotNone(failure)
        self.assertIn("fixture-epoch-shim", failure)
        self.assertIn("delete the path", failure)
        self.assertIn("pin a new introducing epoch", failure)

    def test_entry_fails_at_epochs_further_beyond_too(self):
        failure = _check_epoch_entry(self.FIXTURE, current_epoch=7, present=True)
        self.assertIsNotNone(failure)

    def test_probe_no_longer_matching_demands_entry_removal(self):
        failure = _check_epoch_entry(self.FIXTURE, current_epoch=2, present=False)
        self.assertIsNotNone(failure)
        self.assertIn("fixture-epoch-shim", failure)
        self.assertIn("remove this sunset entry", failure)

    def test_probe_missing_dominates_even_when_also_expired(self):
        failure = _check_epoch_entry(self.FIXTURE, current_epoch=3, present=False)
        self.assertIsNotNone(failure)
        self.assertIn("remove this sunset entry", failure)


class RealEpochEntryProofTest(unittest.TestCase):
    """Proves the seeded M1/M2 routing reader entry both ways: green at its
    pinned Epoch 2, and would fail starting Epoch 3, using its real file and
    probe (only the epoch is injected)."""

    def _entry(self):
        return next(
            entry for entry in EPOCH_SUNSETS
            if entry[0] == "m1-m2-routing-compatibility-reader")

    def test_passes_at_epoch_2(self):
        entry = self._entry()
        present = _probe_present(ROOT / entry[1], entry[2])
        self.assertTrue(present, "the M1/M2 routing reader must currently exist")
        self.assertIsNone(_check_epoch_entry(entry, current_epoch=2, present=present))

    def test_would_fail_at_epoch_3_or_later_until_removed(self):
        entry = self._entry()
        present = _probe_present(ROOT / entry[1], entry[2])
        for epoch in (3, 4):
            with self.subTest(epoch=epoch):
                failure = _check_epoch_entry(entry, current_epoch=epoch, present=present)
                self.assertIsNotNone(failure)


if __name__ == "__main__":
    unittest.main()
