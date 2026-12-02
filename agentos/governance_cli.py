"""Explicit host administration for initial enrollment and offline recovery."""

import json
from pathlib import Path
from uuid import UUID


def server_options(args):
    if args.auth_connection_file is None:
        return {}
    from .governance_http import AuthGateway
    return dict(auth_gateway=AuthGateway(args.auth_connection_file,trusted_loopback_proxy=args.auth_trusted_loopback_proxy))


def register(subparsers):
    parser = subparsers.add_parser('auth',help='set up owner passkeys or use the offline recovery kit')
    parser.set_defaults(_execute=main)
    commands = parser.add_subparsers(dest='auth_command',required=True)
    init = commands.add_parser('init',help='stage first-owner enrollment without enabling workspace access')
    init.add_argument('--origin',required=True)
    init.add_argument('--rp-id',required=True)
    init.add_argument('--owner-principal',type=UUID,required=True,help='explicit existing human owner principal UUID')
    init.add_argument('--runtime-role',default='aos_runtime')
    init.add_argument('--kit-output',type=Path,required=True,help='private offline kit output, separate from online auth state')
    init.add_argument('--key-backup',type=Path,required=True,help='separate private signing-key backup')
    recover = commands.add_parser('recover',help='replace owner credentials while keeping all workspace access fenced')
    recover.add_argument('--kit',type=Path,required=True)
    recover.add_argument('--new-kit',type=Path,help='required for a new recovery; writes the replacement kit before retiring the old one')
    recover.add_argument('--key-backup',type=Path,help='required for a new recovery')
    recover.add_argument('--resume',action='store_true',help='resume using the current replacement kit without another rotation')
    recover.add_argument('--restore-signing-key',type=Path)
    for command in (init,recover):
        command.add_argument('--admin-dsn-file',type=Path,required=True,help='private native database administration credential')


def main(args):
    import psycopg
    from .paths import state_root
    from .storage.runtime import selected_config,read_config,private_text
    from .storage.database import StorageError
    root = state_root()
    try:
        selected = selected_config(root)
        if selected is None:
            raise ValueError('governance.native_configuration_required')
        config = read_config(selected)
        with psycopg.connect(private_text(args.admin_dsn_file).strip(),autocommit=True,connect_timeout=5) as conn:
            if args.auth_command=='init':
                from .storage.governance_owner_init import initialize
                result = initialize(conn,root/'auth',workspace=config['workspace'],project=config['project'],
                    principal=args.owner_principal,origin=args.origin,rp_id=args.rp_id,runtime_role=args.runtime_role,
                    kit_path=args.kit_output,backup_path=args.key_backup)
            else:
                from .storage.governance_owner_recovery import recover
                result = recover(conn,root/'auth',kit_path=args.kit,new_kit_path=args.new_kit,
                                 backup_path=args.key_backup,restore_signing_key=args.restore_signing_key,resume=args.resume)
        print(json.dumps(result,indent=2,default=str))
        return 0
    except (OSError,ValueError,StorageError,psycopg.Error) as exc:
        code = str(exc) if isinstance(exc,(ValueError,StorageError)) and str(exc).startswith(('governance.','storage.')) else 'governance.host_setup_failed'
        print(json.dumps(dict(error=code,product_access_enabled=False)))
        return 1
