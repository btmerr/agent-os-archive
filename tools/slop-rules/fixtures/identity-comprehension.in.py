def keep(values):
    copied = [v for v in values]
    return process(copied)


def unique(values):
    found = {v for v in values}
    return process(found)
