def empty_check(xs):
    if len(xs) == 0:
        return "empty"
    if len(xs) != 0:
        return "nonempty"
    if len(xs) > 0:
        return "positive"
    return "other"
