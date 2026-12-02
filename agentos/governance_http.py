"""Optional auth-only gateway. It never selects a project or grants owner scope."""

from contextlib import contextmanager
from pathlib import Path
import threading
import re
from urllib.parse import urlsplit
from uuid import UUID

from . import governance_host_files as files, governance_http_transport as wire, governance_webauthn as edge
from .storage.governance_auth_store import AuthStore,secret
from .storage.governance_auth import Passkeys
from .storage.governance_auth_sessions import Sessions
from .storage.governance_auth_recovery import RecoveryCodes
from .storage.governance_owner_enrollment import OwnerEnrollment,OwnerRecoveryEnrollment

PAGES=frozenset(('/auth/sign-in','/auth/enroll','/auth/recover','/auth/owner-recovery'))
ASSETS={'/auth/auth.js':('governance-auth.js','text/javascript'),'/auth/auth.css':('governance-auth.css','text/css'),
        '/auth/font.woff2':('fonts/CommitMono-400.woff2','font/woff2'),'/auth/icon.png':('icon-180.png','image/png')}
POSTS=frozenset(('/api/auth/login/options','/api/auth/login/complete','/api/auth/enrollment/exchange',
    '/api/auth/enrollment/complete','/api/auth/passkeys/options','/api/auth/recovery','/api/auth/recovery/options',
    '/api/auth/owner-recovery/exchange','/api/auth/owner-recovery/complete','/api/auth/logout'))


class AuthGateway:
    def __init__(self, connection_file, *, trusted_loopback_proxy=False):
        self.config=files.read(connection_file)
        if (type(self.config) is not dict or set(self.config)!={'schema','installation','role','origin','rp_id','csrf_secret','dsn'}
                or self.config['schema']!='agentos.auth-connection.v1' or type(trusted_loopback_proxy) is not bool
                or type(self.config['csrf_secret']) is not str or not re.fullmatch('[A-Za-z0-9_-]{43}',self.config['csrf_secret'])
                or self.config['role']!='aos_auth_'+UUID(self.config['installation']).hex):
            raise ValueError('governance.invalid_auth_configuration')
        self.rp=edge.RelyingParty(self.config['origin'],self.config['rp_id'])
        self.proxy=bool(trusted_loopback_proxy)
        self.slots=threading.BoundedSemaphore(8)
        self.web=Path(__file__).parent/'web'

    def handles(self,request):
        path=urlsplit(request.path).path
        return (request.command=='GET' and path in PAGES|ASSETS.keys()|{'/api/auth/session'}
                or request.command=='POST' and path in POSTS)

    @contextmanager
    def connection(self):
        import psycopg
        from psycopg.rows import dict_row
        from .storage.governance_owner_role import permitted
        with psycopg.connect(self.config['dsn'],autocommit=True,connect_timeout=3,
                             options='-c statement_timeout=5000 -c lock_timeout=4500') as conn:
            with conn.cursor(row_factory=dict_row) as cursor:
                if not permitted(cursor):
                    raise edge.AuthenticationError()
                control=cursor.execute('SELECT installation_id FROM agentos.governance_control').fetchone()
                settings=cursor.execute('SELECT origin,rp_id FROM agentos.auth_settings').fetchone()
                role=cursor.execute('SELECT current_user AS role').fetchone()['role']
                if (str(control['installation_id'])!=self.config['installation'] or role!=self.config['role']
                        or settings!=dict(origin=self.rp.origin,rp_id=self.rp.rp_id)):
                    raise edge.AuthenticationError()
            yield conn

    def handle(self,request):
        import psycopg
        if not self.slots.acquire(blocking=False):
            request.close_connection=True
            return wire.send(request,{'error':'authentication_busy'},status=503)
        try:
            wire.check_transport(request,self.rp.origin,trusted_proxy=self.proxy)
            path=urlsplit(request.path).path
            if request.command=='GET' and path in PAGES|ASSETS.keys():
                name,kind=('governance-auth.html','text/html; charset=utf-8') if path in PAGES else ASSETS[path]
                return wire.send(request,(self.web/name).read_bytes(),content_type=kind)
            stored=wire.cookies(request)
            with self.connection() as conn:
                if request.command=='GET':
                    return self.status(request,conn,stored)
                return self.post(request,conn,path,stored)
        except edge.AuthenticationError:
            request.close_connection=True
            self.denial()
            return wire.send(request,{'error':'authentication_failed'},status=401)
        except ValueError as exc:
            request.close_connection=True
            self.denial()
            status=403 if str(exc)=='wrong_origin' else 426 if str(exc)=='https_required' else 400
            return wire.send(request,{'error':'https_required' if status==426 else 'request_refused'},status=status)
        except (BrokenPipeError,ConnectionResetError):
            return None
        except (psycopg.Error,OSError,RuntimeError,KeyError,TypeError):
            request.close_connection=True
            return wire.send(request,{'error':'authentication_unavailable'},status=503)
        finally:
            self.slots.release()

    def denial(self):
        from uuid import uuid4
        import psycopg
        try:
            with self.connection() as conn:
                recovering=conn.execute('SELECT recovery_required FROM agentos.governance_control').fetchone()[0]
                store=OwnerRecoveryEnrollment(conn) if recovering else AuthStore(conn)
                store.denied(uuid4(),'session')
        except (psycopg.Error,ValueError,OSError):
            # Rejection remains closed when its audit sink is unavailable.
            pass

    def status(self,request,conn,stored):
        seed=secret();out=[wire.cookie(wire.PUBLIC,seed,600)]
        result=dict(signed_in=False,product_access_enabled=False,csrf={'public':wire.csrf(self.config['csrf_secret'],'public',seed)})
        control=conn.execute('SELECT recovery_required FROM agentos.governance_control').fetchone()
        result['recovery_required']=control[0]
        if stored.get(wire.SESSION) and not control[0]:
            try:
                current=Sessions(conn).resolve(stored[wire.SESSION])
                result.update(signed_in=True,account_id=str(current['account_id']))
                result['csrf']['session']=wire.csrf(self.config['csrf_secret'],'session',stored[wire.SESSION])
            except edge.AuthenticationError:
                out.append(wire.cookie(wire.SESSION,'',0))
        if stored.get(wire.RECOVERY) and not control[0]:
            try:
                with AuthStore(conn).transaction() as (cursor,control_row,now):
                    AuthStore.session(cursor,control_row,now,stored[wire.RECOVERY],recovery=True)
                result['recovering']=True
                result['csrf']['recovery']=wire.csrf(self.config['csrf_secret'],'recovery',stored[wire.RECOVERY])
            except edge.AuthenticationError:
                out.append(wire.cookie(wire.RECOVERY,'',0))
        if stored.get(wire.CEREMONY):
            try:
                mode,ticket=wire.ticket(stored[wire.CEREMONY],modes=('login','bootstrap','add','recover','owner_recovery'))
                from .storage.governance_auth_challenges import current
                store=OwnerRecoveryEnrollment(conn) if mode=='owner_recovery' else AuthStore(conn)
                purpose={'login':'login','bootstrap':'bootstrap','add':'enroll','recover':'recover','owner_recovery':'recover'}[mode]
                session=stored.get(wire.SESSION) if mode=='add' else stored.get(wire.RECOVERY) if mode=='recover' else None
                with store.transaction() as (cursor,control_row,now):
                    row,account,rp=current(cursor,control_row,now,ticket,purposes=(purpose,),session_token=session)
                    options=(edge.authentication_options(rp,ticket['challenge']) if mode=='login'
                             else edge.registration_options(rp,account['id'],ticket['challenge']))
                result['ceremony']=dict(mode=mode,options=options)
                result['csrf']['ceremony']=wire.csrf(self.config['csrf_secret'],'ceremony',stored[wire.CEREMONY])
            except edge.AuthenticationError:
                out.append(wire.cookie(wire.CEREMONY,'',0))
        return wire.send(request,result,set_cookies=out)

    def post(self,request,conn,path,stored):
        client=request.client_address[0]
        if path.endswith('/complete'):
            wire.check_csrf(request,self.config['csrf_secret'],'ceremony',stored.get(wire.CEREMONY,''))
            value=wire.body(request,('credential',))
            modes=(('login',) if path=='/api/auth/login/complete' else ('owner_recovery',)
                   if path=='/api/auth/owner-recovery/complete' else ('bootstrap','add','recover'))
            mode,ticket=wire.ticket(stored.get(wire.CEREMONY),modes=modes)
            if mode=='login':
                result=dict(session=Passkeys(conn).finish_login(ticket,value['credential'],client),recovery_codes=[])
            elif mode=='owner_recovery':
                result=OwnerRecoveryEnrollment(conn).finish(ticket,value['credential'],client)
            else:
                session=stored.get(wire.SESSION) if mode=='add' else stored.get(wire.RECOVERY) if mode=='recover' else None
                result=Passkeys(conn).finish_registration(ticket,value['credential'],client,session_token=session)
            out=[wire.cookie(wire.CEREMONY,'',0),wire.cookie(wire.RECOVERY,'',0),
                 wire.cookie(wire.SESSION,result['session'] or '',86400 if result['session'] else 0)]
            return wire.send(request,dict(signed_in=bool(result['session']),recovery_codes=result['recovery_codes'],
                             recovery_required=result.get('recovery_required',False),product_access_enabled=False),set_cookies=out)
        context='session' if path in ('/api/auth/logout','/api/auth/passkeys/options') else 'recovery' if path=='/api/auth/recovery/options' else 'public'
        name={'session':wire.SESSION,'recovery':wire.RECOVERY,'public':wire.PUBLIC}[context]
        wire.check_csrf(request,self.config['csrf_secret'],context,stored.get(name,''))
        if path=='/api/auth/logout':
            wire.body(request,());Sessions(conn).logout(stored[wire.SESSION])
            return wire.send(request,dict(signed_in=False),set_cookies=[wire.cookie(name,'',0) for name in (wire.SESSION,wire.RECOVERY,wire.CEREMONY)])
        if path=='/api/auth/recovery':
            value=wire.body(request,('code',))
            recovered=RecoveryCodes(conn).consume(value['code'],client)
            return wire.send(request,dict(recovering=True,csrf=wire.csrf(self.config['csrf_secret'],'recovery',recovered)),
                             set_cookies=[wire.cookie(wire.RECOVERY,recovered,300)])
        if path.endswith('/exchange'):
            value=wire.body(request,('token',))
            mode='owner_recovery' if path=='/api/auth/owner-recovery/exchange' else 'bootstrap'
            store=OwnerRecoveryEnrollment(conn) if mode=='owner_recovery' else OwnerEnrollment(conn)
            ticket,options=store.exchange(value['token'],client)
        else:
            wire.body(request,())
            mode={'/api/auth/login/options':'login','/api/auth/passkeys/options':'add','/api/auth/recovery/options':'recover'}[path]
            ticket,options=(Passkeys(conn).begin_login(client) if mode=='login' else
                Passkeys(conn).begin_add(stored[name],client,recovery=mode=='recover'))
        value=wire.ticket_cookie(ticket,mode)
        return wire.send(request,dict(mode=mode,options=options,csrf=wire.csrf(self.config['csrf_secret'],'ceremony',value)),
                         set_cookies=[wire.cookie(wire.CEREMONY,value,300)])


def install(handler,gateway,*,native=True):
    """Wrap after native context installation so only exact auth routes bypass it."""
    if gateway is None:
        return handler
    if not native:
        raise ValueError('governance.native_configuration_required')
    get,post=handler.do_GET,handler.do_POST
    handler.do_GET=lambda request: gateway.handle(request) if gateway.handles(request) else get(request)
    handler.do_POST=lambda request: gateway.handle(request) if gateway.handles(request) else post(request)
    return handler


def options(gateway):
    return {'auth_gateway':gateway} if gateway is not None else {}
