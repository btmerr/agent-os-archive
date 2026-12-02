"""Credential-free client. It never retries uncertain external effects."""

import socket

from . import broker_protocol as wire
from .credential_broker import peer_uid


class BrokerUncertain(RuntimeError):
    """A request may have been admitted. Observe its effect; never replay it."""


def _response(connection, request):
    response = wire.validate_response(wire.receive(connection))
    if response["grant_id"] is not None:
        wire.require(response["grant_id"] == request["grant_id"]
                     and response["effect_id"] == request["effect_id"]
                     and response["run_id"] == request["binding"]["run_id"])
    if response["result"] is not None:
        target = request["binding"]["target"]
        number = response["result"].get("number")
        wire.require(type(number) is int and number > 0)
        wire.require(response["result"]["url"] ==
                     f"https://github.com/{target['repository']}/pull/{number}")
        wire.require(all(response["result"][key] == target[key]
                         for key in wire.RESULT_KEYS - {"url", "number"}))
    return response


def exchange(path, request, *, expected_broker_uid, timeout=3.0):
    wire.validate_request(request)
    wire.require(type(expected_broker_uid) is int and expected_broker_uid > 0
                 and type(timeout) in {int, float} and 0 < timeout <= 30)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(timeout)
        connection.connect(str(path))
        if peer_uid(connection) != expected_broker_uid:
            raise wire.BrokerRefusal("broker.peer_refused")
        try:
            wire.send(connection, request)
            return _response(connection, request)
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            raise BrokerUncertain("broker.outcome_unresolved") from None
