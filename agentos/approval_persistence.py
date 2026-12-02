"""Commit validated approval facts and their workflow transition together.

The service still owns digest, base, preflight and delegation authorization.
This internal persistence operation never grants any of those permissions.
"""


def commit(graph, request, *, answer_payload, provenance, decision_id, receipt_payload=None, validate=None):
    with graph.transaction() as tx:
        if validate is not None:
            validate()
        answer = tx.put_node("Answer", answer_payload, provenance)
        if decision_id:
            tx.put_edge(answer.id, decision_id, "answers")
            if receipt_payload is not None:
                receipt = tx.put_node("Receipt", {**receipt_payload, "answer_id": answer.id},
                                      {"creator": receipt_payload["actor"]})
                tx.put_edge(receipt.id, answer.id, "receipt_of")
                tx.put_edge(receipt.id, decision_id, "receipt_of")
        result = tx.apply_workflow(request)
    return answer, result
