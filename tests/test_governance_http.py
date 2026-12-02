"""HTTPS auth routes over native dispatcher; no live identity or provider calls."""

from http.client import HTTPSConnection,HTTPConnection
import json,ssl
from uuid import UUID
from tests.test_governance_owner_setup import OwnerSetupCase
from tests.governance_http_fixture import running
from tests.governance_passkey_fixture import Authenticator
from agentos.governance_http_transport import CEREMONY,SESSION,ticket
from agentos.storage import governance_recovery


class AuthHTTPTest(OwnerSetupCase):
    def request(self,fixture,path,*,body=None,cookies=None,headers=None,tls=True):
        incoming={'Host':fixture['origin'].removeprefix('https://'),'Origin':fixture['origin']}
        if cookies: incoming['Cookie']='; '.join(k+'='+v for k,v in cookies.items())
        if body is not None: incoming['Content-Type']='application/json'
        incoming.update(headers or {})
        conn=(HTTPSConnection('127.0.0.1',fixture['server'].server_port,context=ssl.create_default_context(cafile=fixture['certificate']),timeout=10)
              if tls else HTTPConnection('127.0.0.1',fixture['server'].server_port,timeout=10))
        try:
            conn.request('POST' if body is not None else 'GET',path,body=json.dumps(body) if body is not None else None,headers=incoming)
            response=conn.getresponse();raw=response.read();fields=response.getheaders()
            if cookies is not None:
                for name,value in fields:
                    if name.lower()=='set-cookie':
                        key,_,value=value.split(';')[0].partition('=')
                        if value: cookies[key]=value
                        else: cookies.pop(key,None)
            return response.status,fields,json.loads(raw) if response.getheader('Content-Type','').startswith('application/json') else raw
        finally: conn.close()

    def test_enrollment_cookies_are_secure_and_never_grant_workspace_scope(self):
        with running(self) as f:
            jar={}
            for asset in ('/auth/auth.js','/auth/auth.css','/auth/font.woff2','/auth/icon.png'):
                self.assertEqual(self.request(f,asset)[0],200)
            status,headers,state=self.request(f,'/api/auth/session',cookies=jar)
            self.assertEqual(status,200)
            capability=f['setup']['enrollment_url'].split('#')[1]
            status,headers,options=self.request(f,'/api/auth/enrollment/exchange',body={'token':capability},cookies=jar,
                headers={'X-AgentOS-Auth-CSRF':state['csrf']['public']})
            self.assertEqual(status,200,options)
            for name,value in headers:
                if name.lower()=='set-cookie':
                    for flag in ('Secure','HttpOnly','SameSite=Strict','Path=/'):
                        self.assertIn(flag,value)
                    self.assertNotIn('Domain=',value)
            _,selected=ticket(jar[CEREMONY],modes=('bootstrap',))
            key=Authenticator(UUID(f['setup']['account_id']))
            credential=key.registration(selected['challenge'],origin=f['origin'],rp_id='auth.localhost')
            status,headers,result=self.request(f,'/api/auth/enrollment/complete',body={'credential':credential},cookies=jar,
                headers={'X-AgentOS-Auth-CSRF':options['csrf']})
            self.assertEqual(status,200,result)
            self.assertNotIn('session',result)
            self.assertEqual(len(result['recovery_codes']),10)
            self.assertIn(SESSION,jar)
            self.assertFalse(result['product_access_enabled'])
            self.assertEqual(self.request(f,'/api/v1/jobs',cookies=jar)[0],403)
            self.assertEqual(self.request(f,'/api/v1/jobs',headers={'Tailscale-User-Login':'fixture-owner@example.test'})[0],200)
            self.assertEqual(self.request(f,'/api/auth/not-a-route',cookies=jar)[0],403)
            self.assertTrue(governance_recovery.verify(self.admin)['consistent'])

    def test_wrong_origin_and_csrf_do_not_consume_the_owner_link(self):
        with running(self) as f:
            jar={};_,_,state=self.request(f,'/api/auth/session',cookies=jar)
            body={'token':f['setup']['enrollment_url'].split('#')[1]}
            self.assertEqual(self.request(f,'/api/auth/enrollment/exchange',body=body,cookies=jar,
                headers={'Origin':'https://other.test','X-AgentOS-Auth-CSRF':state['csrf']['public']})[0],403)
            self.assertEqual(self.request(f,'/api/auth/enrollment/exchange',body=body,cookies=jar,
                headers={'X-AgentOS-Auth-CSRF':'0'*64})[0],401)
            self.assertIsNone(self.admin.execute('SELECT consumed_at FROM agentos.auth_enrollment_grants').fetchone()[0])
            self.assertEqual(self.request(f,'/api/auth/enrollment/exchange',body=body,cookies=jar,
                headers={'X-AgentOS-Auth-CSRF':state['csrf']['public']})[0],200)

    def test_gateway_absent_preserves_legacy_dispatch_and_http_is_not_tls(self):
        with running(self,gateway_enabled=False) as f:
            self.assertEqual(self.request(f,'/auth/sign-in')[0],403)
            self.assertEqual(self.request(f,'/api/v1/jobs',headers={'Tailscale-User-Login':'fixture-owner@example.test'})[0],200)

    def test_origin_and_forwarded_headers_do_not_authorize_plain_http(self):
        with running(self,tls=False) as f:
            status,_,_=self.request(f,'/api/auth/session',tls=False,headers={'X-Forwarded-Proto':'https'})
            self.assertEqual(status,426)
