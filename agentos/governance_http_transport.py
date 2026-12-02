"""Strict first-party transport, cookies and bounded JSON for auth-only routes."""

import base64
import hashlib
import hmac
import json
import re
import ssl
from urllib.parse import urlsplit
from uuid import UUID
from .governance_webauthn import AuthenticationError

SESSION='__Host-agentos-session'
CEREMONY='__Host-agentos-ceremony'
RECOVERY='__Host-agentos-recovery'
PUBLIC='__Host-agentos-request'
CSRF='X-AgentOS-Auth-CSRF'


def b64(value):
    return base64.urlsafe_b64encode(value).rstrip(b'=').decode()


def unb64(value):
    raw=base64.b64decode(value+'='*((-len(value))%4),altchars=b'-_',validate=True)
    if b64(raw)!=value:
        raise AuthenticationError()
    return raw


def cookies(request):
    result={}
    for header in request.headers.get_all('Cookie',[]):
        for pair in header.split(';'):
            key,sep,value=pair.strip().partition('=')
            if not sep or key in result:
                raise AuthenticationError()
            result[key]=value
    return result


def cookie(name,value,age):
    return f'{name}={value}; Path=/; Max-Age={age}; Secure; HttpOnly; SameSite=Strict'


def ticket_cookie(ticket,mode):
    return '.'.join((mode,str(ticket['id']),b64(ticket['challenge']),ticket['browser_token']))


def ticket(value, *, modes):
    try:
        mode,ident,challenge,browser=value.split('.')
        if mode not in modes or str(UUID(ident))!=ident:
            raise ValueError()
        return mode,dict(id=UUID(ident),challenge=unb64(challenge),browser_token=browser)
    except (ValueError,TypeError,AttributeError):
        raise AuthenticationError() from None


def csrf(key,context,value):
    return hmac.new(key.encode(),(context+':'+value).encode(),hashlib.sha256).hexdigest()


def check_csrf(request,key,context,value):
    supplied=request.headers.get_all(CSRF,[])
    if not value or len(supplied)!=1 or not re.fullmatch('[0-9a-f]{64}',supplied[0]) or not hmac.compare_digest(csrf(key,context,value),supplied[0]):
        raise AuthenticationError()


def check_transport(request,origin,*,trusted_proxy=False):
    secure=isinstance(request.connection,ssl.SSLSocket)
    if not secure and not (trusted_proxy and request.client_address[0] in ('127.0.0.1','::1')):
        raise ValueError('https_required')
    if request.headers.get_all('Host',[]) != [urlsplit(origin).netloc] or urlsplit(request.path).query:
        raise ValueError('wrong_origin')
    if request.command=='POST' and request.headers.get_all('Origin',[]) != [origin]:
        raise ValueError('wrong_origin')


def body(request, fields):
    try:
        lengths=request.headers.get_all('Content-Length',[])
        if (len(lengths)!=1 or request.headers.get('Transfer-Encoding') is not None
                or request.headers.get('Content-Type','').split(';')[0].strip().lower()!='application/json'):
            raise ValueError()
        length=int(lengths[0])
        if not 1<=length<=65536:
            raise ValueError()
        from .governance_webauthn import _unique
        value=json.loads(request.rfile.read(length),object_pairs_hook=_unique)
        if type(value) is not dict or set(value)!=set(fields):
            raise ValueError()
        return value
    except (ValueError,UnicodeError,TypeError):
        request.close_connection=True
        raise AuthenticationError() from None


def send(request, data, *, status=200, content_type='application/json', set_cookies=()):
    encoded=json.dumps(data,separators=(',',':')).encode() if content_type=='application/json' else data
    request.send_response(status)
    for name,value in (('Content-Type',content_type),('Content-Length',str(len(encoded))),('Cache-Control','no-store'),
        ('Referrer-Policy','no-referrer'),('X-Content-Type-Options','nosniff'),('X-Frame-Options','DENY'),
        ('Content-Security-Policy',"default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; img-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")):
        request.send_header(name,value)
    for value in set_cookies:
        request.send_header('Set-Cookie',value)
    if request.close_connection:
        request.send_header('Connection','close')
    try:
        request.end_headers()
        request.wfile.write(encoded)
    except (BrokenPipeError,ConnectionResetError,ssl.SSLEOFError):
        request.close_connection=True
