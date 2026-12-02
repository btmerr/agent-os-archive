"""Private native HTTP fixture with a generated TLS certificate, never host trust changes."""

from contextlib import contextmanager
from datetime import datetime,timedelta,timezone
from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
import hashlib,base64,ipaddress,ssl,threading

from agentos.storage.governance_owner_init import initialize
from agentos.governance_http import AuthGateway


def certificate(root):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes,serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
    name=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,'Agent OS disposable fixture')])
    now=datetime.now(timezone.utc)
    cert=(x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now-timedelta(minutes=1)).not_valid_after(now+timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName('auth.localhost'),x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]),critical=False)
        .sign(key,hashes.SHA256()))
    cert_path,key_path=root/'fixture-cert.pem',root/'fixture-key.pem'
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
    key_path.chmod(0o600)
    public=key.public_key().public_bytes(serialization.Encoding.DER,serialization.PublicFormat.SubjectPublicKeyInfo)
    return cert_path,key_path,base64.b64encode(hashlib.sha256(public).digest()).decode()


@contextmanager
def running(case, *, gateway_enabled=True, tls=True):
    from agentos.server import make_handler
    from agentos.service import MissionService
    from agentos.storage.identity import IdentityAdmin
    from agentos.storage.blobs import BlobStore
    from agentos.storage.service import PostgresServicePersistence
    from agentos.storage.service_jobs import ServiceJobs
    from agentos.storage.runtime import http_authority
    server=ThreadingHTTPServer(('127.0.0.1',0),BaseHTTPRequestHandler)
    origin='https://auth.localhost:'+str(server.server_port)
    setup=initialize(case.admin,case.root/'auth',workspace=case.scope.workspace,principal=case.scope.principal,
        project=case.project,origin=origin,rp_id='auth.localhost',runtime_role='aos_runtime',
        kit_path=case.root/'offline-kit.json',backup_path=case.root/'key-backup.json')
    gateway=AuthGateway(setup['request_connection']) if gateway_enabled else None
    host=IdentityAdmin(case.admin).host(case.scope.workspace,'HTTP fixture')
    case.graph.runtime_config={'browser_login':'fixture-owner@example.test'}
    state=case.root/'state';state.mkdir(exist_ok=True)
    service=MissionService(case.graph,state_root=state,oracle_transports={},engines={},
        persistence=PostgresServicePersistence(case.graph,host=host,blobs=BlobStore(case.root/'blobs'),notification_channels=[]))
    jobs=ServiceJobs(service)
    handler=make_handler(service,jobs,ts_identity='fixture-owner@example.test',auth_gateway=gateway,**http_authority(case.graph))
    server.RequestHandlerClass=handler
    cert,key,spki=certificate(case.root)
    if tls:
        context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER);context.load_cert_chain(cert,key)
        server.socket=context.wrap_socket(server.socket,server_side=True)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        yield dict(server=server,origin=origin,setup=setup,certificate=cert,spki=spki,gateway=gateway)
    finally:
        server.shutdown();server.server_close();thread.join(timeout=5)
        handler.close_contexts();jobs.close()
