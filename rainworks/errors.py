class OperationRejected(ValueError):
    def __init__(self, *reasons):
        self.reasons = tuple(reasons)
        super().__init__(", ".join(reasons))


def positive(value, field):
    if type(value) is not int or value <= 0:
        raise ValueError(f"{field} must be a positive integer")
    return value


def moment(value):
    if type(value) is not int or value < 0:
        raise ValueError("at must be a nonnegative integer second")
    return value


def name(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a nonempty string")
    return value
