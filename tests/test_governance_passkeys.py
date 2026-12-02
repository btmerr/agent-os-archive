"""Real WebAuthn cryptographic verification using synthetic authenticator keys."""

from dataclasses import replace
from pathlib import Path
import json
import secrets
import subprocess
import sys
import tomllib
import unittest
from unittest.mock import patch
from uuid import uuid4

from agentos import governance_webauthn as edge
from tests.governance_passkey_fixture import Authenticator, b64


class PasskeyTest(unittest.TestCase):
    def setUp(self):
        self.rp = edge.RelyingParty('https://login.example.test','example.test')
        self.account, self.challenge = uuid4(),secrets.token_bytes(32)
        self.key = Authenticator(self.account)

    def test_registration_and_zero_counter_synced_login_require_uv(self):
        stored = edge.register(self.rp,self.key.registration(self.challenge),self.challenge)
        self.assertEqual(stored.public_key,self.key.public)
        self.assertTrue(stored.backup_eligible)
        result = edge.authenticate(self.rp,self.key.assertion(self.challenge),self.challenge,account=self.account,stored=stored)
        self.assertEqual(result,dict(sign_count=0,backed_up=False,counter_risk=False))
        options = edge.registration_options(self.rp,self.account,self.challenge)
        self.assertEqual(options['authenticatorSelection']['residentKey'],'required')
        self.assertEqual(options['authenticatorSelection']['userVerification'],'required')
        self.assertEqual(edge.authentication_options(self.rp,self.challenge)['userVerification'],'required')

    def test_origin_rp_challenge_presence_and_uv_fail_closed(self):
        stored = edge.register(self.rp,self.key.registration(self.challenge),self.challenge)
        for options in ({'origin':'https://evil.example.test'},{'rp_id':'evil.test'},{'uv':False},
                        {'crossOrigin':True},{'crossOrigin':0},{'crossOrigin':'false'},{'topOrigin':self.rp.origin}):
            with self.subTest(options=options):
                with self.assertRaises(edge.AuthenticationError):
                    edge.register(self.rp,self.key.registration(self.challenge,**options),self.challenge)
                with self.assertRaises(edge.AuthenticationError):
                    edge.authenticate(self.rp,self.key.assertion(self.challenge,**options),self.challenge,account=self.account,stored=stored)
        with self.assertRaises(edge.AuthenticationError):
            edge.authenticate(self.rp,self.key.assertion(secrets.token_bytes(32)),self.challenge,account=self.account,stored=stored)

    def test_counters_are_risk_after_signature_verification_not_a_signature_bypass(self):
        stored = edge.register(self.rp,self.key.registration(self.challenge,count=9),self.challenge)
        for count,risk in ((10,False),(9,True),(8,True),(0,True)):
            result = edge.authenticate(self.rp,self.key.assertion(self.challenge,count=count),self.challenge,account=self.account,stored=stored)
            self.assertEqual(result['counter_risk'],risk)
            self.assertEqual(result['sign_count'],max(count,9))
        bad = self.key.assertion(self.challenge,count=8)
        bad['response']['signature'] = b64(b'not a valid signature')
        with self.assertRaises(edge.AuthenticationError):
            edge.authenticate(self.rp,bad,self.challenge,account=self.account,stored=stored)

    def test_account_credential_and_backup_eligibility_are_bound(self):
        stored = edge.register(self.rp,self.key.registration(self.challenge),self.challenge)
        for account,key,handle in ((uuid4(),stored,True),(self.account,replace(stored,credential_id=b'other'),True),
                                   (self.account,replace(stored,backup_eligible=False),True),(self.account,stored,False)):
            with self.assertRaises(edge.AuthenticationError):
                edge.authenticate(self.rp,self.key.assertion(self.challenge,handle=handle),self.challenge,account=account,stored=key)
        self.assertTrue(edge.authenticate(self.rp,self.key.assertion(self.challenge,backed_up=True),self.challenge,
                                         account=self.account,stored=stored)['backed_up'])

    def test_fixed_https_configuration_and_absent_dependency(self):
        for origin,rp in (('http://login.example.test','example.test'),('https://evil.test','example.test'),
                          ('https://user@example.test','example.test'),('https://example.test/','example.test'),
                          ('https://example.test?x=1','example.test'),('https://127.0.0.1','127.0.0.1')):
            with self.assertRaises(ValueError):
                edge.RelyingParty(origin,rp)
        with patch('agentos.governance_webauthn_dependency.version',side_effect=ImportError):
            with self.assertRaisesRegex(RuntimeError,'webauthn_unavailable'):
                edge.authentication_options(self.rp,self.challenge)

    def test_optional_dependency_is_exact_and_wrong_version_fails_closed(self):
        root = Path(__file__).resolve().parents[1]
        project = tomllib.loads((root/'pyproject.toml').read_text())['project']
        self.assertEqual(project['optional-dependencies']['auth'],['webauthn==3.0.1'])
        self.assertFalse(any('webauthn' in item for item in project['dependencies']))
        self.assertIn('webauthn==3.0.1',(root/'docs/DEPENDENCY_POLICY.md').read_text())
        self.assertIn('"webauthn==3.0.1"',(root/'tools/fly-gate/Dockerfile').read_text())
        with patch('agentos.governance_webauthn_dependency.version',return_value='3.0.0'):
            with self.assertRaisesRegex(RuntimeError,'webauthn_unavailable'):
                edge.authentication_options(self.rp,self.challenge)

    def test_private_probe_runs_real_registration_and_authentication(self):
        root = Path(__file__).resolve().parents[1]
        payload = dict(rp=dict(origin=self.rp.origin,rp_id=self.rp.rp_id),challenge=self.challenge.hex(),
                       response=self.key.registration(self.challenge))
        command = [sys.executable,'-B','-P',str(root/'tools/governance_contract_probe.py')]
        result = subprocess.run([*command,'passkey_registration',json.dumps(payload)],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)
        stored = json.loads(result.stdout)
        self.assertEqual(stored['public_key'],self.key.public.hex())
        payload.update(account=str(self.account),stored=stored,response=self.key.assertion(self.challenge))
        result = subprocess.run([*command,'passkey_authentication',json.dumps(payload)],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertFalse(json.loads(result.stdout)['counter_risk'])
