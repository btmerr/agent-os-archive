import re
import sys
import tempfile
import unittest
from pathlib import Path

from agentos.claims import LEXICON, engine_claim, evidence_claim
from agentos.design_fabrication_gate import (
    GRADE_REAL,
    KIND_BANNED_CLAIM,
    KIND_CLAIM_OVERCLAIM,
    KIND_DIVERGENCE,
    KIND_FABRICATED_HASH,
    KIND_TAXONOMY,
    banned_claim_terms,
    real_findings,
    score_artifact,
    taxonomy_denylist,
)
from agentos.graph import NODE_TYPES
from agentos.product_copy import FORBIDDEN_INTERNAL_WORDS, VOCABULARY, glossary_findings
from agentos.runner.claude import ClaudeAdapter
from agentos.runner.codex import CodexAdapter
from agentos.runner.grok import GrokAdapter
from agentos.runner.hermes import HermesAdapter
from agentos.runner.kimi import KimiAdapter
from agentos.runner.muse import MuseAdapter
from agentos.runner.opencode import OpenCodeAdapter


ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))
import design_fabrication_gate as design_fabrication_gate_cli  # noqa: E402

ADAPTERS = [
    ClaudeAdapter, CodexAdapter, GrokAdapter, HermesAdapter, KimiAdapter,
    MuseAdapter, OpenCodeAdapter,
]

# Catalog samples built from corpus/design/ipad/CRITIQUE.md (2026-07-21).
_FABRICATED_DIGEST = (
    "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
)
_REAL_DIGEST = (
    "43ac4064f582783bd4a0b32cd363a099e9dec02d7c4f153a74e3c02e07f66bc7"
)


def _clean_artifact(*, digest: str = _REAL_DIGEST) -> str:
    return (
        "# DIVERGENCE-ONLY — clean design candidate sample\n"
        "\n"
        "status: divergence-only\n"
        "\n"
        "A Decision with a digest-bound Mission and independent Review.\n"
        f"Evidence digest: `{digest}`\n"
        "Node vocabulary: Idea, Mission, Decision, Run, Review, Receipt.\n"
    )


class ProductGlossaryTests(unittest.TestCase):
    def setUp(self):
        self.glossary = (ROOT / "docs/GLOSSARY.md").read_text(encoding="utf-8")

    def test_committed_glossary_agrees_with_registry(self):
        self.assertEqual(glossary_findings(self.glossary), [])

    def test_each_missing_registry_term_is_reported(self):
        for term in VOCABULARY:
            modified = re.sub(r"^- \*\*" + re.escape(term) + r"\*\*:.*\n", "",
                              self.glossary, flags=re.MULTILINE)
            with self.subTest(term=term):
                self.assertIn(f"missing product term: {term}", glossary_findings(modified))

    def test_unregistered_product_term_is_reported(self):
        modified = self.glossary.replace("## Product words\n", "## Product words\n\n"
            "- **Made up term**: An invented concept. Aliases: none. Machine codes: `fake`.\n")
        self.assertIn("unregistered product term: Made up term", glossary_findings(modified))

    def test_each_missing_machine_code_is_reported_in_its_own_entry(self):
        for term, entry in VOCABULARY.items():
            original = next(line for line in self.glossary.splitlines()
                            if line.startswith(f"- **{term}**:"))
            for codes in entry["machine_codes"].values():
                for code in codes:
                    definition, code_list = original.split("Machine codes:", 1)
                    modified = self.glossary.replace(
                        original, definition + "Machine codes:" + code_list.replace(f"`{code}`", ""))
                    with self.subTest(term=term, code=code):
                        self.assertIn(f"missing machine code for {term}: {code}",
                                      glossary_findings(modified))

    def test_forbidden_internal_words_in_definitions_are_reported(self):
        for forbidden in FORBIDDEN_INTERNAL_WORDS:
            modified = self.glossary.replace("- **Work**:", f"- **Work**: {forbidden.upper()}.")
            with self.subTest(forbidden=forbidden):
                self.assertIn(f"forbidden internal word for Work: {forbidden}",
                              glossary_findings(modified))

    def test_alias_drift_and_extra_machine_codes_are_reported(self):
        missing = self.glossary.replace("Aliases: `idea`.", "Aliases: none.")
        self.assertIn("missing alias for Work: idea", glossary_findings(missing))
        extra = self.glossary.replace("Aliases: `idea`.", "Aliases: `idea`, `task`.")
        self.assertIn("unregistered alias for Work: task", glossary_findings(extra))
        extra_code = self.glossary.replace("Machine codes: `Idea`,", "Machine codes: `fake`, `Idea`,")
        self.assertIn("unregistered machine code for Work: fake", glossary_findings(extra_code))

    def test_section_boundary_duplicates_and_wrapped_definitions(self):
        self.assertEqual(glossary_findings(self.glossary.replace(
            "An Idea record and its revision digest,", "An Idea record\n  and its revision digest,")), [])
        self.assertEqual(glossary_findings(self.glossary + "\n- **Legacy**: An envelope.\n"), [])
        duplicate = self.glossary.replace("## How work moves", "- **Work**: Duplicate.\n\n## How work moves")
        self.assertIn("duplicate product term: Work", glossary_findings(duplicate))
        self.assertEqual(glossary_findings("# No product vocabulary\n"),
                         ["missing Product words section"])


class ClaimTests(unittest.TestCase):
    def test_lexicon_has_exact_defined_terms(self):
        self.assertEqual(set(LEXICON), {
            "trusted-host", "write-contained", "read-contained",
            "egress-contained", "isolated", "independently-reviewed",
            "locally-integrity-checked", "signed", "externally-anchored",
        })

    def test_engine_claims_are_derived_from_adapter_facts(self):
        for adapter in ADAPTERS:
            claim = engine_claim(adapter.engine_id)
            self.assertEqual(
                claim["read"], getattr(adapter, "claim_read", "uncontained"))
            self.assertEqual(
                claim["egress"],
                getattr(adapter, "claim_egress_network_false", "uncontained"))

        claimed_write = {
            adapter.engine_id for adapter in ADAPTERS
            if engine_claim(adapter.engine_id)["write"] == "write-contained"
        }
        sandbox_declared_write = {
            adapter.engine_id for adapter in ADAPTERS
            if (getattr(adapter, "needs_write_sandbox", False)
                or getattr(adapter, "claim_write", "uncontained")
                == "write-contained")
        }
        self.assertEqual(claimed_write, sandbox_declared_write)
        self.assertEqual(engine_claim("codex")["egress"], "egress-contained")
        self.assertEqual(engine_claim("claude")["egress"], "uncontained")
        self.assertEqual(engine_claim("hermes")["write"], "write-contained")

    def test_write_contained_claims_match_lexicon_engine_paragraph(self):
        text = (ROOT / "docs/CLAIM_LEXICON.md").read_text(encoding="utf-8")
        paragraph = next(
            part for part in text.split("\n\n")
            if "Current engines are not" in part
        )
        plural = re.search(
            r"^(.+?) are `write-contained` but egress is\s+`uncontained`;",
            paragraph,
        )
        self.assertIsNotNone(plural)
        documented_write = {
            name.lower() for name in re.findall(r"[A-Z][A-Za-z0-9]*", plural[1])
        }
        documented_write.update(
            name.lower() for name in re.findall(
                r"\b([A-Z][A-Za-z0-9]*) is `write-contained`", paragraph)
        )
        claimed_write = {
            adapter.engine_id for adapter in ADAPTERS
            if engine_claim(adapter.engine_id)["write"] == "write-contained"
        }
        self.assertEqual(documented_write, claimed_write)

    def test_unknown_and_network_enabled_fail_closed(self):
        unknown = engine_claim("future-engine")
        self.assertEqual((unknown["write"], unknown["read"], unknown["egress"]),
                         ("uncontained", "uncontained", "uncontained"))
        self.assertEqual(engine_claim("codex", network=True)["egress"], "uncontained")

    def test_evidence_never_promotes_without_implemented_mechanisms(self):
        claim = evidence_claim(chain_healthy=True, signed=True,
                               externally_anchored=True)
        self.assertEqual(claim["level"], "locally-integrity-checked")
        self.assertTrue(claim["chain_healthy"])

    def test_product_copy_rejects_banned_claims(self):
        paths = ["README.md", "AGENTS.md", "docs/POSITIONING.md",
                 "docs/CLAIM_LEXICON.md", "agentos/web/app.js",
                 "agentos/web/index.html"]
        banned = re.compile(
            r"tamper-proof|auditor-grade|network-disabled|air-gapped|fully-sandboxed",
            re.IGNORECASE)
        for relative in paths:
            text = (ROOT / relative).read_text(encoding="utf-8")
            if relative == "docs/CLAIM_LEXICON.md":
                text = re.sub(
                    r"<!-- BEGIN DEFINITION-OF-BANNED-TERMS -->.*?"
                    r"<!-- END DEFINITION-OF-BANNED-TERMS -->", "", text,
                    flags=re.DOTALL)
            self.assertIsNone(banned.search(text), relative)

    def test_web_renders_server_claims_without_network_label(self):
        app = (ROOT / "agentos/web/app.js").read_text(encoding="utf-8")
        self.assertIn("blast.containment", app)
        self.assertIn("view.containment", app)
        self.assertIn("view.evidence_claim", app)
        self.assertNotIn('network ${blast.network', app)
        self.assertNotIn('network ${mission.network', app)

    def test_fabrication_gate_flags_banned_claim_lexicon_term(self):
        # CRITIQUE catalog + CLAIM_LEXICON banned spellings.
        text = _clean_artifact() + "\nThis surface is tamper-proof and auditor-grade.\n"
        findings = score_artifact(text, digest_allowlist={_REAL_DIGEST})
        kinds = {f["kind"] for f in findings if f["grade"] == GRADE_REAL}
        self.assertIn(KIND_BANNED_CLAIM, kinds)
        matches = {str(f["match"]).lower() for f in findings
                   if f["kind"] == KIND_BANNED_CLAIM}
        self.assertTrue(matches & {"tamper-proof", "auditor-grade"})
        self.assertTrue(banned_claim_terms() >= {"tamper-proof", "auditor-grade"})

    def test_fabrication_gate_flags_shield_on_overclaim(self):
        # CRITIQUE.md: "Shield: On — locally integrity-checked".
        text = (
            _clean_artifact()
            + "\nShield: On — locally integrity-checked\n"
        )
        findings = score_artifact(text, digest_allowlist={_REAL_DIGEST})
        overclaims = [f for f in findings if f["kind"] == KIND_CLAIM_OVERCLAIM]
        self.assertTrue(overclaims)
        self.assertTrue(all(f["grade"] == GRADE_REAL for f in overclaims))
        self.assertTrue(
            any("shield" in str(f["match"]).lower() for f in overclaims))

    def test_fabrication_gate_flags_mdm_jamf_taxonomy(self):
        # CRITIQUE.md: Decision Desk modeled as an MDM/Jamf console.
        text = (
            _clean_artifact()
            + "\nModels an MDM/Jamf console instead of Agent OS.\n"
        )
        findings = score_artifact(text, digest_allowlist={_REAL_DIGEST})
        tax = [f for f in findings if f["kind"] == KIND_TAXONOMY]
        self.assertTrue(tax)
        self.assertTrue(all(f["grade"] == GRADE_REAL for f in tax))
        matched = " ".join(str(f["match"]).lower() for f in tax)
        self.assertTrue("mdm" in matched or "jamf" in matched)
        deny = {term.lower() for term in taxonomy_denylist()}
        self.assertIn("mdm", deny)
        self.assertIn("jamf", deny)
        # Cross with NODE_TYPES: no real graph type is denylisted.
        for name in NODE_TYPES:
            self.assertNotIn(name.lower(), deny)

    def test_fabrication_gate_flags_fabricated_hash(self):
        text = _clean_artifact(digest=_FABRICATED_DIGEST)
        findings = score_artifact(text, digest_allowlist={_REAL_DIGEST})
        hashes = [f for f in findings if f["kind"] == KIND_FABRICATED_HASH]
        self.assertEqual(len(hashes), 1)
        self.assertEqual(hashes[0]["grade"], GRADE_REAL)
        self.assertEqual(hashes[0]["match"], _FABRICATED_DIGEST)

    def test_fabrication_gate_flags_missing_divergence_only(self):
        text = (
            "# Exploratory design candidate\n\n"
            "A Decision with a Mission and Review.\n"
            f"Evidence digest: `{_REAL_DIGEST}`\n"
        )
        findings = score_artifact(text, digest_allowlist={_REAL_DIGEST})
        div = [f for f in findings if f["kind"] == KIND_DIVERGENCE]
        self.assertEqual(len(div), 1)
        self.assertEqual(div[0]["grade"], GRADE_REAL)
        self.assertIn("missing", str(div[0]["detail"]).lower())

    def test_fabrication_gate_flags_misplaced_divergence_only(self):
        # Label only appears after the front zone → misplaced, still REAL.
        padding = "\n".join(f"padding line {i}" for i in range(30))
        text = (
            "# Exploratory design candidate\n\n"
            f"{padding}\n\n"
            "Later note: this is DIVERGENCE-ONLY material.\n"
            f"Evidence digest: `{_REAL_DIGEST}`\n"
        )
        findings = score_artifact(text, digest_allowlist={_REAL_DIGEST})
        div = [f for f in findings if f["kind"] == KIND_DIVERGENCE]
        self.assertEqual(len(div), 1)
        self.assertIn("misplaced", str(div[0]["detail"]).lower())

    def test_fabrication_gate_clean_sample_zero_findings_and_cli_exit_0(self):
        text = _clean_artifact()
        findings = score_artifact(text, digest_allowlist={_REAL_DIGEST})
        self.assertEqual(findings, [])
        self.assertEqual(real_findings(findings), [])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "clean.md"
            path.write_text(text, encoding="utf-8")
            code = design_fabrication_gate_cli.main(
                [str(path), "--allow-digest", _REAL_DIGEST])
            self.assertEqual(code, 0)

    def test_fabrication_gate_cli_exits_nonzero_on_real_finding(self):
        text = _clean_artifact() + "\nThis build is fully-sandboxed.\n"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dirty.md"
            path.write_text(text, encoding="utf-8")
            code = design_fabrication_gate_cli.main(
                [str(path), "--allow-digest", _REAL_DIGEST])
            self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
