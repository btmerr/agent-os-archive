"""Read approved files and pinned Git snapshots without executing their content."""
import datetime as dt
import hashlib
import heapq
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
from types import SimpleNamespace

from .git_inspection import GIT_BINARY, READ_ONLY_CONFIG, READ_ONLY_ENV

MAX_ORIGINAL_BYTES = 16 * 1024 * 1024
MAX_TEXT_BYTES = 512 * 1024
MAX_SOURCE_BYTES = 64 * 1024 * 1024
MAX_FILES = 5000
FORMATS = {'.md':('markdown','text/markdown'),'.txt':('text','text/plain'),
    '.pdf':('pdf','application/pdf'),'.png':('image','image/png'),'.jpg':('image','image/jpeg'),
    '.jpeg':('image','image/jpeg'),'.webp':('image','image/webp'),'.gif':('image','image/gif'),
    '.svg':('image','image/svg+xml'),'.docx':('document','application/vnd.openxmlformats-officedocument.wordprocessingml.document')}
EXCLUDED = {'.git','.hg','.svn','node_modules','__pycache__','venv','.venv','build','dist','target'}


def source_key(source):
    return hashlib.sha256(str(Path(source['root']).resolve()).encode()).hexdigest()


def document_from_bytes(source,path,body,*,modified=None,commit=None):
    from .library_materials import _material
    format,mime=FORMATS.get(Path(path).suffix.lower(),('document','application/octet-stream'))
    text,status,reason='', 'unavailable', 'Text extraction is not available. The original is retained for download.'
    if format in ('markdown','text'):
        try:
            text=body.decode('utf-8-sig')
            if len(body)>MAX_TEXT_BYTES:text=body[:MAX_TEXT_BYTES].decode('utf-8-sig',errors='ignore')
            status='complete' if len(body)<=MAX_TEXT_BYTES else 'partial'
            reason='' if status=='complete' else 'Text preview is limited to 512 KiB. Download the complete original.'
        except UnicodeDecodeError:
            status,reason='unsupported','This text encoding is unsupported. Download the original.'
    elif Path(path).suffix.lower() not in FORMATS or mime=='image/svg+xml':
        status,reason='unsupported','This format is download-only; active content is never rendered.'
    info=SimpleNamespace(st_mtime=modified if modified is not None else dt.datetime.now(dt.timezone.utc).timestamp(),st_size=len(body))
    doc=_material(source,path,text,info)
    if not text:
        doc.update(title=Path(path).name,description=reason)
    doc.update(digest=hashlib.sha256(body).hexdigest(),original_bytes=body,format=format,mime_type=mime,
        extraction_status=status,extraction_note=reason,reviewable=status=='complete',repository_commit=commit,source_mode=source['mode'])
    return doc


def read_file(root,path):
    from .library_materials import MaterialError
    parts=PurePosixPath(path).parts
    if not parts or path.startswith('/') or any(x in ('.','..') for x in parts):
        raise MaterialError('library.invalid_source')
    fd=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            child=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd);os.close(fd);fd=child
        target=os.open(parts[-1],os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=fd)
        with os.fdopen(target,'rb') as stream:
            before=os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_size>MAX_ORIGINAL_BYTES:
                raise MaterialError('library.source_too_large')
            body=stream.read(MAX_ORIGINAL_BYTES+1);after=os.fstat(stream.fileno())
            if (before.st_size,before.st_mtime_ns,before.st_ctime_ns)!=(after.st_size,after.st_mtime_ns,after.st_ctime_ns) or len(body)!=after.st_size:
                raise MaterialError('library.source_changed',409)
            return body,after.st_mtime
    finally:os.close(fd)


def git(root,*args):
    from .library_materials import MaterialError
    r=subprocess.run([str(GIT_BINARY),*READ_ONLY_CONFIG,'-C',root,*args],env=READ_ONLY_ENV,capture_output=True,timeout=30)
    if r.returncode or r.stderr:raise MaterialError('library.snapshot_unavailable',409)
    return r.stdout


def entries(source):
    from .library_materials import MaterialError
    root=Path(source['root']);mode=source['mode']
    if mode in ('import','graph'):return
    if root.is_symlink() or not root.is_dir():raise MaterialError('library.source_unavailable')
    if mode=='git_snapshot':
        ref=source.get('ref','')
        if not re.fullmatch('[0-9a-f]{40,64}',ref):raise MaterialError('library.snapshot_invalid')
        for row in git(str(root),'ls-tree','-r','-z',ref,'--','corpus','docs').split(b'\0'):
            if not row:continue
            meta,path=row.split(b'\t',1);mode,kind,oid=meta.decode().split()
            yield path.decode('utf-8'), (oid if kind=='blob' and mode in ('100644','100755') else None), ref
    elif mode in ('tracked','worktree'):
        for path in git(str(root),'ls-files','-z','--','corpus','docs').decode().split('\0'):
            if path:yield path,None,None
    else:
        for folder,dirs,files in os.walk(root,followlinks=False):
            dirs[:]=sorted(d for d in dirs if not d.startswith('.') and d not in EXCLUDED and not (Path(folder)/d).is_symlink())
            for name in sorted(files):
                if not name.startswith('.'):yield (Path(folder)/name).relative_to(root).as_posix(),None,None


def scan_source(source, *, after=''):
    from .library_materials import MaterialError
    documents=[];count=skipped=unsupported=total=remaining=0;errors=[];error=None;last=after
    try:
        order=lambda path:(Path(path).suffix.lower() not in ('.md','.txt'),path)
        def pending():
            nonlocal remaining
            for item in entries(source):
                if not after or order(item[0])>order(after):
                    remaining+=1
                    yield item
        candidates=heapq.nsmallest(MAX_FILES+1,pending(),key=lambda item:order(item[0]))
        for path,oid,commit in candidates:
            count+=1
            if count>MAX_FILES:
                error='Source file limit reached; remaining entries were not examined.';break
            suffix=Path(path).suffix.lower()
            if suffix not in FORMATS:
                skipped+=1
                if len(errors)<30:errors.append(dict(path=path,reason='Unsupported file type; not imported automatically.'))
                last=path
                continue
            try:
                if commit:
                    if oid is None:raise MaterialError('library.linked_file_refused')
                    size=int(git(source['root'],'cat-file','-s',oid))
                    if size>MAX_ORIGINAL_BYTES:raise MaterialError('library.source_too_large')
                    body=git(source['root'],'cat-file','blob',oid);modified=source.get('observed_at',0)
                else:body,modified=read_file(source['root'],path)
                if total+len(body)>MAX_SOURCE_BYTES:
                    error='Source byte limit reached; this scan page does not cover every entry.';break
                total+=len(body)
                doc=document_from_bytes(source,path,body,modified=modified,commit=commit)
                unsupported+=doc['extraction_status']!='complete'
                documents.append(doc)
            except (MaterialError,OSError,UnicodeError,subprocess.SubprocessError) as exc:
                skipped+=1
                if len(errors)<30:errors.append(dict(path=path,reason=getattr(exc,'code','Unreadable file.')))
            last=path
    except (MaterialError,OSError,UnicodeError,subprocess.SubprocessError):error='This source is unavailable. Retained versions may still be available.'
    processed=count-(1 if error and 'limit reached' in error else 0)
    pending_count=max(0,remaining-processed)
    return documents,dict(id=source['id'],name=source['name'],mode=source['mode'],count=len(documents),
        remaining=pending_count,next_after=last if pending_count else None,
        examined=processed,skipped=skipped,unsupported=unsupported,error=error,exclusions=errors,
        exclusions_truncated=skipped>len(errors),status='partial' if pending_count else 'unavailable' if error else 'partial' if skipped or unsupported else 'connected')
