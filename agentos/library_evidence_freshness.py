"""Recheck cited identities, never unrelated repository or graph activity."""
import subprocess

from .library_materials import MaterialError
from .repositories import RepositoryError
from .repo_identity import RepositoryIdentityError


def binding(bundle, result):
    proposal = result.get('proposal', result)
    cited = {ident for claim in proposal.get('claims', []) for ident in claim['evidence_ids']}
    cited.update('work-' + ident for ident in proposal.get('related_ids', []))
    return dict(repository_root=bundle.get('repository_root'), evidence=[
        {key: value for key, value in item.items() if key != 'text'}
        for item in bundle['evidence'] if item['id'] in cited and item['kind'] != 'source'])


def evidence_status(graph, bundle, result=None, *, service=None, canonical=None):
    from .library_review_evidence import git
    from .library_promotion_context import repositories
    saved = binding(bundle, result) if result is not None else bundle
    changes = []
    code = [item for item in saved.get('evidence', []) if item['kind'] == 'implementation']
    tree = None
    if code:
        try:
            if service is None or canonical is None:
                raise MaterialError('library.repository_unavailable', 409)
            root = saved.get('repository_root')
            if root not in {item['root'] for item in repositories(service, graph, canonical)}:
                raise MaterialError('library.repository_unavailable', 409)
            commit = git(root, 'rev-parse', '--verify', 'HEAD^{commit}').decode().strip()
            tree = {}
            for entry in git(root, 'ls-tree', '-r', '-z', commit).split(b'\0'):
                if not entry:
                    continue
                meta, path = entry.split(b'\t', 1)
                mode, kind, blob = meta.decode().split()
                if mode in ('100644', '100755') and kind == 'blob':
                    tree[path.decode()] = blob
        except (MaterialError, RepositoryError, RepositoryIdentityError, OSError, UnicodeError, ValueError, subprocess.TimeoutExpired):
            tree = None
    for item in saved.get('evidence', []):
        status = 'current'
        if item['kind'] == 'implementation':
            status = ('unavailable' if tree is None else 'changed'
                      if tree.get(item.get('path')) != item.get('blob') else 'current')
        elif item['kind'] == 'work':
            node = graph.get(item.get('record_id'))
            if node is None:
                status = 'unavailable'
            elif graph.head_of(node.id).id != node.id or node.digest != item.get('digest'):
                status = 'changed'
            elif node.type == 'Mission':
                from .library_links import search
                current = next((row for row in search(graph,node.id,full_match=True)['items'] if row['id']==node.id),None)
                status = ('unavailable' if current is None or 'record_status' not in item else
                          'changed' if current['status'] != item['record_status'] else 'current')
        if status != 'current':
            changes.append(dict(id=item['id'], kind=item['kind'], title=item['title'], status=status))
    status = ('unavailable' if any(item['status'] == 'unavailable' for item in changes)
              else 'changed' if changes else 'current')
    return dict(status=status, changes=changes,
                action='Run a new agent review, compare its evidence, then save your review. Your edits are retained.')


def saved_status(graph, proposal, *, service=None, canonical=None):
    saved = proposal.get('evidence_binding')
    if saved is None:
        return dict(status='unavailable', changes=[], action='Run a new agent review to establish current evidence. Your edits are retained.')
    return evidence_status(graph, saved, service=service, canonical=canonical)


def require_current(status):
    if status['status'] != 'current':
        raise MaterialError('library.review_evidence_' + status['status'], 409)
