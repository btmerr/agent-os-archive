"""Bounded, retained evidence from one registered repository and source scope."""
from collections import Counter
import re
import subprocess

from .git_inspection import GIT_BINARY, READ_ONLY_CONFIG, READ_ONLY_ENV
from .ids import content_digest
from .library_materials import MaterialError
from .library_reviews import sections
from .library_links import search

STOP = set('about after agent agents also before build built code could from have into library more must only plan plans should that their then there these they this through using when where which will with work would'.split())


def git(root, *args):
    result = subprocess.run([str(GIT_BINARY), *READ_ONLY_CONFIG, '-C', root, *args],
                            env=READ_ONLY_ENV, capture_output=True, timeout=30)
    if result.returncode or result.stderr:
        raise MaterialError('library.repository_evidence_unavailable', 409)
    return result.stdout


def terms(text):
    words = re.findall(r'[a-z][a-z_]{3,32}', text.lower())
    return [word for word, _ in Counter(w for w in words if w not in STOP).most_common(8)]


def capture(document, scope_id, root, graph):
    scope = next((s for s in sections(document) if s['id'] == scope_id), None)
    if scope is None:
        raise MaterialError('library.scope_changed', 409)
    if len(scope['text']) > 40000:
        raise MaterialError('library.review_scope_too_large', 409)
    evidence = [dict(id='source', kind='source', title=scope['title'], text=scope['text'],
                     digest=document['digest'], path=document['path'])]
    title_terms=set(re.findall(r'[a-z][a-z_]{3,32}',document['title'].lower()))-{'agent','plan','plans','proposal','workflow','mockups','review'}
    keywords = list(dict.fromkeys(sorted(title_terms,key=lambda x:(-len(x),x))+terms(document['title']+'\n'+scope['text'])))[:8]
    limits = ['Repository evidence is a bounded lexical sample, not a complete implementation audit.',
              'Work matches describe recorded scope; they do not prove delivered behavior.']
    commit = None
    try:
        commit = git(root, 'rev-parse', '--verify', 'HEAD^{commit}').decode().strip()
        entries = git(root, 'ls-tree', '-r', '-z', commit).split(b'\0')
        # Inspect committed text only. No working-tree files, symlinks, secrets,
        # ignored files, submodules, external diff drivers, or arbitrary paths.
        files = []
        for entry in entries:
            if not entry:
                continue
            meta, raw_path = entry.split(b'\t', 1)
            mode, kind, blob = meta.decode().split()
            path = raw_path.decode('utf-8', errors='strict')
            if (mode not in ('100644', '100755') or kind != 'blob'
                    or not re.search(r'\.(py|js|ts|tsx|jsx|swift|rs|go)$', path)
                    or any(x in path.lower() for x in ('vendor/', 'node_modules/', 'secret', 'credential', 'token', 'fixtures/'))):
                continue
            score = sum(word in path.lower() for word in keywords)+4*sum(word in path.lower() for word in title_terms)
            if score:
                files.append((score, path, blob))
        ranked=sorted(files,key=lambda f:(-f[0],f[1]))
        # Include the surface and its checks, not just a family of backend files.
        selected=[]
        groups=((lambda p:p.startswith('agentos/') and not p.startswith('agentos/web/'),6),
                (lambda p:p.startswith('agentos/web/'),3),(lambda p:p.startswith('tests/'),3))
        for belongs,limit in groups:
            selected.extend([f for f in ranked if belongs(f[1])][:limit])
        selected.extend(f for f in ranked if f not in selected)
        selected=selected[:12]
        limits.append(f'Checked {len(selected)} files selected by path terms: {", ".join(keywords)}. Unselected files were not inspected.')
        retained=0
        for _, path, blob in selected:
            size = int(git(root, 'cat-file', '-s', blob))
            if size > 256000:
                limits.append(f'{path}: omitted because it exceeds the evidence size limit.')
                continue
            text = git(root, 'cat-file', 'blob', blob).decode('utf-8')
            lines = text.splitlines()
            numbered='\n'.join(f'{i+1}: {line}' for i,line in enumerate(lines))
            excerpt=numbered if len(numbered)<=12000 else numbered[:6000]+'\n[Middle omitted]\n'+numbered[-6000:]
            if retained+len(excerpt)>90000:
                limits.append(f'{path}: omitted because the retained code bundle reached its size limit.')
                continue
            if len(numbered)>12000:limits.append(f'{path}: only the first and last excerpts are retained; the middle is omitted.')
            retained+=len(excerpt)
            evidence.append(dict(id=f'code-{len(evidence)}', kind='implementation', title=path,
                path=path, text=excerpt, digest=content_digest(excerpt), commit=commit, blob=blob))
    except (MaterialError, ValueError, UnicodeError, subprocess.TimeoutExpired, OSError):
        limits.append('Repository inspection was incomplete or unavailable. Absence and completion are not established.')
    matches = []
    for word in keywords[:3]:
        page = search(graph, word, full_match=True)
        for item in page['items']:
            if item['id'] not in {x['id'] for x in matches} and len(matches) < 8:
                matches.append(item)
        if page.get('next_cursor'):
            limits.append('Related-work search has further pages that were not inspected.')
    for item in matches:
        evidence.append(dict(id='work-'+item['id'], kind='work', title=item['title'],
            text=f"{item['kind']}: {item['title']}\nRecorded state: {item.get('status') or 'Not reported'}",
            digest=item.get('digest') or '', record_id=item['id'], record_status=item.get('status') or ''))
    return dict(source_digest=document['digest'], source_key=document['source_key'],
        material_id=document['id'], source_title=document['title'], scope_id=scope_id,
        scope_title=scope['title'], evidence=evidence, related_work=matches,
        repository_root=root, repository_commit=commit, limits=list(dict.fromkeys(limits)))
