"""Select credential administration explicitly; never use retired credentials."""

from contextlib import contextmanager

from agentos.principals import PrincipalError, PrincipalStore
from .runtime import selected_config, read_config, private_text


@contextmanager
def open_principals(root, admin_dsn_file=None):
    selected = selected_config(root)
    if selected is None:
        if admin_dsn_file is not None:
            raise PrincipalError('native_configuration_required')
        yield PrincipalStore(root / 'operational.db')
        return
    if admin_dsn_file is None:
        raise PrincipalError('native_administration_required',
            'Pass principal --admin-dsn-file with a private administration DSN file. '
            'Native create requires an explicitly enrolled identity.')
    import psycopg
    from .bearer import CredentialAdmin
    from .database import StorageError
    try:
        config = read_config(selected)
        with psycopg.connect(private_text(admin_dsn_file).strip(), autocommit=True,
                             connect_timeout=5) as conn:
            store = CredentialAdmin(conn, config['workspace'])
            # Verify role and workspace before dispatching any CLI operation.
            with store.transaction():
                pass
            yield store
    except StorageError as exc:
        raise PrincipalError(str(exc)) from None
    except psycopg.Error:
        raise PrincipalError('native_administration_unavailable') from None
