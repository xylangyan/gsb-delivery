

class Error(Exception):

    def __init__(self, msg=''):
        Exception.__init__(self, msg)
        self.msg = msg

    def __repr__(self):
        ret = 'ebookmeta.{} {}'.format(self.__class__.__name__, self.msg)
        return ret.strip()

    __str__ = __repr__


class BadFormat(Error):
    pass


class BadLanguage(Error):
    pass


class WriteEpubException(Error):
    pass


class UnknownFormatException(Error):
    pass


class BadEpubVersionException(Error):
    pass


class AmbiguousPersonException(Error):
    def __init__(self, name, candidate_ids):
        self.name = name
        self.candidate_ids = list(candidate_ids)
        Error.__init__(self, "Ambiguous person '{0}': matches existing person ids: {1}. "
                             "Specify the person id to keep.".format(name, ', '.join(self.candidate_ids)))
