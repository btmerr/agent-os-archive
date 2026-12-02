"""Versioned audit envelopes and checkpoint validation, without persistence.

This module validates structure and scope. It does not assert a signature was
verified or that a recorded assertion reflects an event in the outside world.
"""

from copy import deepcopy

from . import governance_contracts as c
from .governance_catalog import ACTIONS, AUTH_EVENTS


def event(value):
    c.record(value, 'audit_event', (
        'id', 'journal', 'workspace_id', 'project_id', 'sequence', 'actor',
        'request_id', 'action', 'action_digest', 'policy_digest', 'outcome',
        'recorded_at', 'approval_ids', 'evidence_digests', 'assurance'))
    c.identity(value['id'])
    c.require(value['journal'] in ('installation', 'workspace'))
    c.identity(value['workspace_id'], nullable=value['journal'] == 'installation')
    c.identity(value['project_id'], nullable=True)
    if value['journal'] == 'installation':
        c.require(value['workspace_id'] is None and value['project_id'] is None)
    if value['actor'] is not None:
        actor = c.subject(value['actor'])
        c.require(actor['workspace_id'] == value['workspace_id'], 'audit_scope_mismatch')
    else:
        c.require(value['journal'] == 'installation', 'unresolved_workspace_actor')
    c.identifier(value['request_id'])
    c.require(type(value['action']) is str and value['action'] in ACTIONS.keys() | AUTH_EVENTS,
              'unknown_action')
    scope = ACTIONS[value['action']].scope if value['action'] in ACTIONS else 'installation'
    c.require((scope == 'installation') == (value['journal'] == 'installation'), 'audit_scope_mismatch')
    c.require((scope == 'project') == (value['project_id'] is not None), 'audit_scope_mismatch')
    c.require(value['outcome'] in ('intent', 'succeeded', 'denied', 'failed', 'ambiguous'))
    if value['actor'] is None:
        c.require(value['action'] in AUTH_EVENTS and value['outcome'] in ('denied', 'failed'),
                  'unresolved_actor_success')
    c.require(value['assurance'] in ('legacy', 'attributed'))
    c.integer(value['sequence'], minimum=1)
    c.integer(value['recorded_at'])
    c.digest(value['action_digest'], nullable=value['action'] in AUTH_EVENTS)
    c.digest(value['policy_digest'], nullable=value['action'] in AUTH_EVENTS)
    c.require(type(value['approval_ids']) is list and len(value['approval_ids']) <= 16)
    for identity in value['approval_ids']:
        c.identity(identity)
    c.require(type(value['evidence_digests']) is list and len(value['evidence_digests']) <= 256)
    for digest in value['evidence_digests']:
        c.digest(digest)
    return deepcopy(value)


def checkpoint(value):
    c.record(value, 'checkpoint', (
        'installation_id', 'workspace_id', 'epoch', 'tree_size', 'root',
        'journal_head', 'previous_checkpoint', 'key_id', 'recorded_at'))
    c.identity(value['installation_id'])
    c.identity(value['workspace_id'], nullable=True)
    c.integer(value['epoch'])
    c.integer(value['tree_size'])
    c.digest(value['root'])
    c.digest(value['journal_head'])
    c.digest(value['previous_checkpoint'], nullable=True)
    c.identifier(value['key_id'])
    c.integer(value['recorded_at'])
    return deepcopy(value)
