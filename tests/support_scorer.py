"""Shared fake GradeScorer for pipeline tests.

Commit 2639ca70 cut the binding review gate over to scorer-derived
verdicts: ``MissionService.__init__`` builds ``self.review_scorer`` from
``build_review_scorer(state_root)``, which returns ``ScorerUnavailable``
when ``<state_root>/review_scorer.json`` is absent — true in every test
that constructs a MissionService without injecting a scorer, so those
missions fail closed at review (by explicit reviewed design).

Tests that must reach delivery inject this fake after construction::

    service.review_scorer = FakeGradeScorer()        # approves
    service.review_scorer = FakeGradeScorer("A")     # blocks (low grade)

The fake mirrors the merged GradeScorer surface the overseer consumes:
``score(prompt) -> ScoreResult`` plus the ``model`` / ``endpoint`` /
``grade_token_ids`` identity attributes ``_build_scoring_payload`` reads.
It lives beside tests/support.py as a flat module (support.py must stay a
flat file: test_continuous_deploy reads its literal path).
"""

from agentos.oracle.transport import GRADES, GradeScorer, ScoreResult, SCORER_LEGACY_PROFILE

# The top of the grade alphabet: yields expected_score 1.0 per call, so
# every criterion mean clears the approval threshold.
TOP_GRADE = GRADES[-1]


class FakeGradeScorer:
    """A deterministic GradeScorer double recording every prompt/result.

    ``grade`` defaults to the top grade so reviews approve; pass a low
    grade (for example ``"A"``) to derive a reviewer_blocked verdict.
    """

    request_profile = SCORER_LEGACY_PROFILE
    request_parameters = GradeScorer.request_parameters
    configuration = GradeScorer.configuration

    def __init__(self, grade=TOP_GRADE, *, model="grade-model",
                 endpoint="https://x.example/v1", grade_token_ids=None):
        self.model = model
        self.endpoint = endpoint
        self.grade_token_ids = grade_token_ids
        self._grade = grade
        self.calls = 0
        self.prompts: list[str] = []
        self.results: list[ScoreResult] = []

    def _next_grade(self):
        return self._grade

    def score(self, prompt):
        grade = self._next_grade()
        self.calls += 1
        self.prompts.append(prompt)
        index = GRADES.index(grade)
        value = index / (len(GRADES) - 1)
        distribution = {g: (1.0 if g == grade else 0.0) for g in GRADES}
        result = ScoreResult(
            expected_score=value, grade_distribution=distribution,
            observed_grade_mass=1.0, observed_non_grade_mass=0.0,
            omitted_mass=0.0,
        )
        self.results.append(result)
        return result
