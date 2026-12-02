"""Operating knobs affect new work without changing archived wire bounds."""

from unittest.mock import patch

from tests.native_case import NativeCase
from agentos import policy
from agentos.corpus import CorpusRequest, PACKET_MAX_CHARS, PACKET_MAX_CHUNKS, STAGES, make_packet
from agentos.mission_queries import MissionQueries
from agentos.product_core import ProductError, parse_limit
from agentos.sense_loop import observations_block, run_with_senses


class OperatingLimitTests(NativeCase):
    def test_request_size_policy_preserves_the_transport_boundary(self):
        from agentos.limit_policy import body_length
        with self.values(**{'limits.request_body_bytes': 1024}):
            self.assertEqual(body_length('1024'), 1024)
            for value in ('1025', '0', '-1', 'not-a-number'):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    body_length(value)

    def values(self, **overrides):
        original = policy.get_int
        return patch.object(policy, 'get_int', side_effect=lambda key: overrides.get(key, original(key)))

    def test_product_defaults_fit_the_page_and_custom_contracts_remain_distinct(self):
        with self.values(**{'limits.product_page_max': 8, 'limits.product_page_default': 20}):
            self.assertEqual(parse_limit(None, error=ProductError, code='bad_limit'), 8)
            with self.assertRaises(ProductError):
                parse_limit(9, error=ProductError, code='bad_limit')
            self.assertEqual(parse_limit(200, maximum=500, error=ProductError, code='bad_limit'), 200)

    def test_memory_limit_changes_the_native_collection(self):
        for index in range(4):
            self.graph.put_node('Memory', {'kind': 'constraint', 'statement': str(index),
                'scope': {'repo_root': '/fixture'}}, {'creator': 'test'})
        queries = MissionQueries(self.graph)
        with self.values(**{'limits.memory_results': 2}):
            self.assertEqual(len(queries.memories(repo_root='/fixture', limit=20)), 2)

    def test_corpus_operating_ceiling_does_not_redefine_saved_requests(self):
        request = CorpusRequest(repository_root='/fixture', goal='read', stage=next(iter(STAGES)))
        with self.values(**{'limits.corpus_packet_chars': 1024, 'limits.corpus_packet_chunks': 1}), patch(
                'agentos.corpus._make_packet', side_effect=lambda value, **kwargs: value):
            effective = make_packet(request)
            restored = CorpusRequest.from_dict({'repository_root': '/fixture', 'goal': 'read',
                'stage': request.stage, 'max_chars': PACKET_MAX_CHARS, 'max_chunks': PACKET_MAX_CHUNKS})
        self.assertEqual((effective.max_chars, effective.max_chunks), (1024, 1))
        self.assertEqual((request.max_chars, restored.max_chars), (PACKET_MAX_CHARS, PACKET_MAX_CHARS))

    def test_observation_truncation_is_explicit_and_budget_exhaustion_stops_senses(self):
        observed = []
        with self.values(**{'limits.sense_observation_chars': 1024, 'limits.sense_requests': 1}):
            text = observations_block([{'data': 'x' * 2000}], 1)
            result = run_with_senses(prompt='fixture', run_turn=lambda prompt: ('sense', None),
                request_of=lambda response: {'name': 'fixture', 'args': {}},
                observe=lambda request: observed.append(request) or {'result': 'ok'})
        self.assertIn('Observation content truncated at 1024 characters', text)
        self.assertTrue(result[2])
        self.assertEqual(len(observed), 1)
