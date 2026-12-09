from typing import Any
from typing import List
from typing import Text
from typing import Union

from pypinyin.constants import Style
from pypinyin.core import Pinyin
from pypinyin.permission.version import PermissionVersion

TStyle = Union[Style, Text]
TErrors = Any
TPinyinResult = List[List[Text]]


class PermissionConverter(Any):
    def __init__(self, version: PermissionVersion,
                 v_to_u: bool = ...,
                 neutral_tone_with_five: bool = ...,
                 tone_sandhi: bool = ...,
                 **kwargs: Any) -> None: ...


class PermissionPinyin(Pinyin):
    def __init__(self, version: PermissionVersion,
                 converter: PermissionConverter = ...,
                 **kwargs: Any) -> None: ...


def permitted_pinyin(hans: Union[List[Text], Text],
                     version: PermissionVersion,
                     style: TStyle = ...,
                     heteronym: bool = ...,
                     errors: TErrors = ...,
                     strict: bool = ...,
                     v_to_u: bool = ...,
                     neutral_tone_with_five: bool = ...
                     ) -> TPinyinResult: ...


def permitted_lazy_pinyin(hans: Union[List[Text], Text],
                          version: PermissionVersion,
                          style: TStyle = ...,
                          errors: TErrors = ...,
                          strict: bool = ...,
                          v_to_u: bool = ...,
                          neutral_tone_with_five: bool = ...,
                          tone_sandhi: bool = ...
                          ) -> List[Text]: ...
