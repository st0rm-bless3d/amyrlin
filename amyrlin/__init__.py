"""Work through labelled GitHub issues with a coding agent while nobody watches."""
VERSION = "1.0.0"


class Failure(Exception):
    """Something the caller can read and act on."""
