def gate_open(enabled):
    if enabled == True:
        open_gate()


def gate_shut(enabled):
    if enabled == False:
        close_gate()


def legacy_yes(active):
    return active is True


def legacy_no(active):
    return active is False


def deny_true(flag):
    return flag != True


def deny_false(flag):
    return flag != False


def not_true(flag):
    return flag is not True


def not_false(flag):
    return flag is not False
