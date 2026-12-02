"""Owner-only, bounded uploads with append-only receipts and private blob bytes."""
import base64
import binascii
import hashlib
import re
from uuid import UUID

from .ids import content_digest, utc_now
from .library_archive import LibraryArchive
from .library_materials import MaterialError
from .library_source_adapters import MAX_ORIGINAL_BYTES, document_from_bytes, source_key
from .library_source_registry import owner
from .storage.node_reads import iter_select

KIND = 'library.import'
CHUNK_BYTES = 262144


class LibraryImports:
    def __init__(self, service, sources, blobs):
        self.service, self.graph, self.sources, self.blobs = service, service.graph, sources, blobs

    def _context(self):
        actor = owner(self.graph)
        source = next((s for s in self.sources if s['id']=='private-imports' and s['mode']=='import'), None)
        if source is None or self.blobs is None:
            raise MaterialError('library.source_unavailable',404)
        return actor, source

    def _records(self, kind=KIND, **filters):
        return iter_select(self.graph,'Evidence',payload=dict(kind=kind,**filters),insertion_order=True)

    def _upload(self, ident):
        actor, source = self._context()
        if not isinstance(ident,str) or not re.fullmatch('[0-9a-f]{64}',ident):
            raise MaterialError('library.import_invalid')
        node = next(self._records(upload_id=ident),None)
        if node is None or node.payload['actor']!=actor or node.payload['source_key']!=source_key(source):
            raise MaterialError('library.import_unavailable',404)
        return node.payload, actor, source

    def _result(self, payload):
        chunks = sorted(n.payload['index'] for n in self._records(KIND+'.chunk',upload_id=payload['upload_id']))
        return dict(upload_id=payload['upload_id'],status=payload['status'],chunk_bytes=CHUNK_BYTES,
                    name=payload['name'],size=payload['size'],digest=payload['digest'],received=chunks,
                    material=payload.get('material'))

    def status(self, upload_id):
        payload, _, _ = self._upload(upload_id)
        return self._result(payload)

    def begin(self, body):
        if not isinstance(body,dict) or set(body)!={'request_id','name','size','digest'}:
            raise MaterialError('library.import_invalid')
        try:
            if not isinstance(body['request_id'],str):raise ValueError()
            UUID(body['request_id'])
        except ValueError as exc:
            raise MaterialError('library.request_id_invalid') from exc
        name=body['name']
        if (not isinstance(name,str) or not 1<=len(name)<=180 or name in ('.','..')
                or name.startswith('.') or any(ord(c)<32 or ord(c)==127 or 0xD800<=ord(c)<=0xDFFF or c in '/\\' for c in name)
                or type(body['size']) is not int or not 0<=body['size']<=MAX_ORIGINAL_BYTES
                or not isinstance(body['digest'],str) or not re.fullmatch('[0-9a-f]{64}',body['digest'])):
            raise MaterialError('library.import_invalid')
        with self.graph.lock,self.graph.transaction():
            actor,source=self._context()
            ident=content_digest([str(self.graph.project),actor,body['request_id']]).removeprefix('sha256:')
            digest=content_digest(body)
            prior=next(self._records(upload_id=ident),None)
            if prior:
                if prior.payload['request_digest']!=digest:raise MaterialError('library.request_conflict',409)
                return self.status(ident)
            latest={}
            for node in self._records():latest.setdefault(node.payload['upload_id'],node.payload)
            if sum(p['status']=='pending' for p in latest.values())>=32:
                raise MaterialError('library.import_limit',409)
            payload=dict(kind=KIND,upload_id=ident,actor=actor,source_key=source_key(source),
                request_digest=digest,status='pending',saved_at=utc_now(),**body)
            self.graph.put_node('Evidence',payload,{'creator':actor})
            return self._result(payload)

    def chunk(self, body):
        if not isinstance(body,dict) or set(body)!={'upload_id','index','data_base64'}:
            raise MaterialError('library.import_invalid')
        if type(body['index']) is not int or not 0<=body['index']<64 or not isinstance(body['data_base64'],str) or len(body['data_base64'])>349528:
            raise MaterialError('library.import_chunk_invalid')
        try:data=base64.b64decode(body['data_base64'],validate=True)
        except (ValueError,binascii.Error) as exc:raise MaterialError('library.import_chunk_invalid') from exc
        with self.graph.lock,self.graph.transaction():
            payload,actor,_=self._upload(body['upload_id'])
            remaining=payload['size']-body['index']*CHUNK_BYTES
            if remaining<=0 or len(data)!=min(CHUNK_BYTES,remaining):raise MaterialError('library.import_chunk_invalid')
            digest=hashlib.sha256(data).hexdigest()
            prior=next(self._records(KIND+'.chunk',upload_id=body['upload_id'],index=body['index']),None)
            if prior:
                if prior.payload['digest']!=digest:raise MaterialError('library.import_chunk_conflict',409)
                return self._result(payload)
            if payload['status']!='pending':raise MaterialError('library.import_closed',409)
            ref=self.blobs.put(data)
            self.graph.put_node('Evidence',dict(kind=KIND+'.chunk',upload_id=body['upload_id'],index=body['index'],
                digest=digest,body_ref=ref,bytes=len(data)),{'creator':actor})
            return self._result(payload)

    def _identifier(self, body):
        if not isinstance(body,dict) or set(body)!={'upload_id'}:raise MaterialError('library.import_invalid')
        return body['upload_id']

    def complete(self, body):
        ident=self._identifier(body)
        with self.graph.lock,self.graph.transaction():
            payload,actor,source=self._upload(ident)
            if payload['status']=='completed':return self._result(payload)
            if payload['status']!='pending':raise MaterialError('library.import_closed',409)
            chunks={n.payload['index']:n.payload for n in self._records(KIND+'.chunk',upload_id=ident)}
            count=(payload['size']+CHUNK_BYTES-1)//CHUNK_BYTES
            if set(chunks)!=set(range(count)):raise MaterialError('library.import_incomplete',409)
            data=b''.join(self.blobs.read(chunks[index]['body_ref']) for index in range(count))
            if len(data)!=payload['size'] or hashlib.sha256(data).hexdigest()!=payload['digest']:
                raise MaterialError('library.import_digest_mismatch',409)
            doc=document_from_bytes(source,ident+'/'+payload['name'],data)
            receipt=LibraryArchive(self.graph,self.sources,self.blobs).capture([doc],actor=actor,owner=True)
            updated={**payload,'status':'completed','material':receipt['materials'][0],'saved_at':utc_now()}
            self.graph.put_node('Evidence',updated,{'creator':actor})
            return self._result(updated)

    def cancel(self, body):
        ident=self._identifier(body)
        with self.graph.lock,self.graph.transaction():
            payload,actor,_=self._upload(ident)
            if payload['status']=='completed':raise MaterialError('library.import_closed',409)
            if payload['status']!='cancelled':
                payload={**payload,'status':'cancelled','saved_at':utc_now()}
                self.graph.put_node('Evidence',payload,{'creator':actor})
            return self._result(payload)
