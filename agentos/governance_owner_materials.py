"""Durable enrollment material with a separately stored offline recovery secret."""

from pathlib import Path
import secrets
from uuid import uuid4

from . import governance_host_files as files, governance_signing as signing
from .storage.governance_auth_sessions import recovery_verifier
from .storage.governance_auth_store import secret


def output_path(path, root):
    path = Path(path).absolute()
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError('governance.unsafe_host_file')
    path = path.parent.resolve()/path.name
    if path.is_relative_to(root):
        raise ValueError('governance.offline_output_must_be_separate')
    return path


def prepare(root, *, installation, workspace, principal, project, origin, rp_id, kit_path, backup_path, head):
    kit_path,backup_path = output_path(kit_path,root),output_path(backup_path,root)
    if kit_path==backup_path:
        raise ValueError('governance.offline_outputs_must_differ')
    binding = dict(installation=str(installation),workspace=str(workspace),principal=str(principal),project=str(project),
                   origin=origin,rp_id=rp_id,kit_path=str(kit_path),backup_path=str(backup_path))
    key_path,profile_path = root/'signing-key.json',root/'setup.json'
    if profile_path.exists() and not key_path.exists():
        raise ValueError('governance.signing_key_missing')
    if key_path.exists():
        key = files.read(key_path)
        if key.get('installation')!=str(installation):
            raise ValueError('governance.host_installation_mismatch')
        signing.identity(key)
    else:
        key = dict(signing.new_key(),installation=str(installation))
        files.write_once(key_path,key)
    if profile_path.exists():
        profile = files.read(profile_path)
        if profile['binding']!=binding:
            raise ValueError('governance.host_setup_mismatch')
    else:
        profile = dict(binding=binding,generation=str(uuid4()),account_id=str(uuid4()),
                       request_role='aos_auth_'+installation.hex,password=secret(),csrf_secret=secret(),recovery_salt=secrets.token_hex(32))
        files.write_once(profile_path,profile)
    public = {name:key[name] for name in ('key_id','public_key')}
    if kit_path.exists():
        kit = files.read(kit_path)
        if (kit.get('installation')!=str(installation) or kit.get('generation')!=profile['generation']
                or kit.get('audit',{}).get('key_id')!=key['key_id']):
            raise ValueError('governance.recovery_kit_mismatch')
        signing.verify_checkpoint(kit['audit']['checkpoint'],trusted_public_key=key['public_key'])
    else:
        kit = dict(schema='agentos.offline-owner-kit.v1',installation=str(installation),generation=profile['generation'],
                   recovery=dict(secret=secret(),scope='host-authenticated installation recovery only'),
                   audit=dict(**public,checkpoint=signing.checkpoint(key,head)),
                   instructions='Keep this kit offline. Store the separate signing-key backup privately. Recovery does not reopen workspace access.')
        files.write_once(kit_path,kit)
    verifier = dict(generation=profile['generation'],salt=profile['recovery_salt'],
                    verifier=recovery_verifier(kit['recovery']['secret'],bytes.fromhex(profile['recovery_salt'])).hex())
    files.write_once(root/'recovery-verifier.json',verifier)
    backup = dict(key,schema='agentos.signing-key-backup.v1')
    files.write_once(backup_path,backup)
    return profile,key,dict(material=files.fingerprint(dict(profile=profile,key=key,verifier=verifier)),
                            kit=files.fingerprint(kit),backup=files.fingerprint(backup))


def existing(root, setup):
    """Missing committed material is a recovery error, never a key-generation path."""
    profile = files.read(root/'setup.json')
    if profile['generation']!=str(setup['generation']):
        profile = files.read(root/('generation-'+str(setup['generation'])+'.json'))
        verifier = files.read(root/('recovery-'+profile['generation']+'.json'))
    else:
        verifier = files.read(root/'recovery-verifier.json')
    key = files.read(root/'signing-key.json')
    expected = dict(material_digest=files.fingerprint(dict(profile=profile,key=key,verifier=verifier)),
                    key_id=key['key_id'])
    if any(setup[name]!=value for name,value in expected.items()) or str(setup['generation'])!=profile['generation']:
        raise ValueError('governance.host_material_mismatch')
    signing.identity(key)
    for field,commitment in (('kit_path','kit_digest'),('backup_path','backup_digest')):
        path = Path(profile['binding'][field])
        if path.exists() and files.fingerprint(files.read(path))!=setup[commitment]:
            raise ValueError('governance.host_material_mismatch')
    return profile,key
