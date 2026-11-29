import typing

def parse(address_string: str) -> list[tuple[str, str]]:
    """
    Split an address string into components, and label each component.

    Args:
        address_string (str): The address to parse

    Returns:
        list[ tuple[str, str] ]: The parsed address
    """
    ...

def tag(
    address_string: str,
    tag_mapping=None,
    storage_rules=None,
    *,
    candidates_return: bool = False,
    **candidate_options,
):
    """
    Parse and merge consecutive components & strip commas.
    Also return an address type (`Street Address`, `Intersection`, `PO Box`, or `Ambiguous`).

    Because this method returns an OrderedDict with labels as keys, it will throw a
    `RepeatedLabelError` error when multiple areas of an address have the same label,
    and thus can't be concatenated. When `RepeatedLabelError` is raised, it is likely
    that either (1) the input string is not a valid address, or (2) some tokens were
    labeled incorrectly.

    It is also possible to pass a mapping dict to this method to remap the labels to your own format.

    Passing ``storage_rules`` (or ``candidates_return=True``) returns a
    :class:`CandidateReport` instead; the default return value is unchanged.

    Args:
        address_string (str): The address to parse
        tag_mapping (dict): Optional - The tags you'd like to remap, formatted as: `{'OldTag': 'NewTag'}`
        storage_rules: Optional - Rules for which business fields may be stored
        candidates_return (bool): Return ranked candidates instead of one tag

    Returns:
        tuple[ dict[str, str], str ]: The tagged address, or a CandidateReport

    """
    ...

def candidates(
    address_string: str = ...,
    tag_mapping=None,
    storage_rules=None,
    *,
    top_k: int | None = 3,
    sequence_limit: int | None = None,
    exact_limit: int = 250_000,
    sequences=None,
    probabilities=None,
    address_types=None,
    tokens=None,
    total_probability: float = 1.0,
    complete: bool | None = None,
    **options,
) -> CandidateReport:
    """
    Return ranked business-field candidates and their absolute probabilities.

    Short addresses are enumerated exhaustively; longer addresses use an exact
    k-best search.  ``CandidateReport`` keeps accepted, rejected, and
    unlisted/omitted probability mass separately.
    """
    ...

def tag_candidates(*args, **kwargs) -> CandidateReport: ...
def parse_candidates(*args, **kwargs) -> CandidateReport: ...
def candidate_parses(*args, **kwargs) -> CandidateReport: ...
def nbest(*args, **kwargs) -> CandidateReport: ...
def require_storable(report_or_address, *args, **kwargs) -> Candidate: ...

class Candidate:
    fields: dict[str, str]
    positions: dict[str, tuple[int, ...]]
    address_type: str
    probability: float
    label_sequences: tuple[tuple[str, ...], ...]
    def best(self) -> Candidate | None: ...
    def __getitem__(self, key): ...

class CandidateReport:
    candidates: tuple[Candidate, ...]
    address_type: str | None
    accepted_probability: float
    rejected_probability: float
    considered_probability: float
    unlisted_probability_bound: float
    remaining_probability_bound: float
    maximum_probability: float
    considered_sequences: int
    unlisted_sequences: int
    complete: bool
    def best(self) -> Candidate | None: ...

class UnstorableAddressError(ValueError): ...

def tokenize(address_string: str) -> list[str]:
    """
    Split each component of an address into a list of unlabeled tokens.

    Args:
        address_string (str): The address to tokenize

    Returns:
        list[str]: The tokenized address
    """
    ...

Feature = dict[str, typing.Union[str, bool, "Feature"]]

def tokenFeatures(token: str) -> Feature:
    """
    Return a `Feature` dict with attributes that describe a token.

    Args:
        token (str): The token to analyze

    Returns:
        Feature: A type of dict with attributes that describe the token
        (`abbrev`, `digits`, `word`, `trailing.zeros`, `length`, `endsinpunc`, `directional`, `street_name`, `has.vowels`)
    """
    ...

def tokens2features(address: list[str]) -> list[Feature]:
    """
    Turn every token into a `Feature` dict, and return a list of each token as a `Feature`.
    Each attribute in a `Feature` describes the corresponding token.

    Args:
        address list[str]: The address as a list of tokens.

    Returns:
        list[Feature]: A list of all tokens with various details about each one.
    """
    ...

def digits(token: str) -> typing.Literal["all_digits", "some_digits", "no_digits"]:
    """
    Identify whether the token string is all digits, has some digits, or has no digits

    Args:
        token (str): The token to parse

    Returns:
        str: A label denoting the presence of digits in the token (`all_digits`, `some_digits`, or `no_digits`)
    """
    ...

# for some reason mypy can't believe that this will return a str as of 10/2024
def trailingZeros(token: str) -> str:
    """
    Return any trailing zeros found at the end of a token.
    If none are found, then return an empty string.

    Args:
        token (str): The token to search for zeros.

    Returns:
        str: The trailing zeros found, if any. Otherwise, an empty string.
    """
    ...
