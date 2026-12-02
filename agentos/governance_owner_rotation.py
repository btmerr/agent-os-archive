"""Prepare a replacement offline kit without overwriting signing identity."""

from copy import deepcopy
import secrets
from uuid import uuid4
from . import governance_host_files as files, governance_signing as signing
from .governance_owner_materials import output_path
from .storage.governance_auth_store import secret
from .storage.governance_auth_sessions import recovery_verifier


def prepare(root, prior, key, *, kit_path, backup_path, head):
    kit_path,backup_path = output_path(kit_path,root),output_path(backup_path,root)
    if kit_path==backup_path:
        raise ValueError('governance.offline_outputs_must_differ')
    if kit_path.exists():
        kit = files.read(kit_path)
        generation = kit['generation']
        from uuid import UUID
        if str(UUID(generation))!=generation:
            raise ValueError('governance.recovery_kit_mismatch')
        profile = files.read(root/('generation-'+generation+'.json'))
        if (profile.get('previous_generation')!=prior['generation'] or profile['account_id']!=prior['account_id']
                or profile['binding']['kit_path']!=str(kit_path) or profile['binding']['backup_path']!=str(backup_path)
                or kit['installation']!=prior['binding']['installation'] or kit['audit']['key_id']!=key['key_id']):
            raise ValueError('governance.recovery_kit_mismatch')
        signing.verify_checkpoint(kit['audit']['checkpoint'],trusted_public_key=key['public_key'])
    else:
        profile = deepcopy(prior)
        profile.update(previous_generation=prior['generation'],generation=str(uuid4()),recovery_salt=secrets.token_hex(32))
        profile['binding'].update(kit_path=str(kit_path),backup_path=str(backup_path))
        files.write_once(root/('generation-'+profile['generation']+'.json'),profile)
        kit = dict(schema='agentos.offline-owner-kit.v1',installation=prior['binding']['installation'],generation=profile['generation'],
                   recovery=dict(secret=secret(),scope='host-authenticated installation recovery only'),
                   audit=dict(public_key=key['public_key'],key_id=key['key_id'],checkpoint=signing.checkpoint(key,head)),
                   instructions='Keep this replacement kit offline. Its use retires the previous kit. Workspace access stays paused after recovery.')
        files.write_once(kit_path,kit)
    verifier = dict(generation=profile['generation'],salt=profile['recovery_salt'],
                    verifier=recovery_verifier(kit['recovery']['secret'],bytes.fromhex(profile['recovery_salt'])).hex())
    files.write_once(root/('recovery-'+profile['generation']+'.json'),verifier)
    backup = dict(key,schema='agentos.signing-key-backup.v1')
    files.write_once(backup_path,backup)
    return profile,dict(material=files.fingerprint(dict(profile=profile,key=key,verifier=verifier)),
                        kit=files.fingerprint(kit),backup=files.fingerprint(backup))
