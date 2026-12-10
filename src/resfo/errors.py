class ResfoParsingError(ValueError):
    """
    Indicates an error occurred during reading of an res file.
    """

    pass


class ResfoWriteError(ValueError):
    """
    Indicates an error occurred during writing of an res file.
    """

    pass


class ResfoSplitError(ValueError):
    """
    Indicates that a work order cannot be planned or written as requested.
    """

    pass
