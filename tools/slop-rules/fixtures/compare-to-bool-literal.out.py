def gate_open(enabled):
    if enabled:
        open_gate()


def gate_shut(enabled):
    if not enabled:
        close_gate()


def legacy_yes(active):
    return active


def legacy_no(active):
    return not active


def deny_true(flag):
    return not flag


def deny_false(flag):
    return flag


def not_true(flag):
    return not flag


def not_false(flag):
    return flag
