"""
pyexcel_xlsx
~~~~~~~~~~~~~~~~~~~

The lower level xlsx file format handler using openpyxl

:copyright: (c) 2015-2019 by Onni Software Ltd & its contributors
:license: New BSD License
"""

from pyexcel_io.io import get_data as read_data
from pyexcel_io.io import isstream
from pyexcel_io.io import save_data as write_data
from pyexcel_io.plugins import IOPluginInfoChainV2

from .intake import (  # noqa: F401
    STATUS_ACCEPTED,
    STATUS_NEEDS_REVIEW,
    STATUS_REJECTED,
    Feedback,
    IntakeReport,
    RuleSource,
    check_intake,
    validate_intake,
)
from .intake import (  # noqa: F401
    check_data_validations,
    check_list_validations,
    check_workbook_intake,
    intake_check,
    intake_report,
    report_intake,
)

__FILE_TYPE__ = "xlsx"

IOPluginInfoChainV2(__name__).add_a_reader(
    relative_plugin_class_path="xlsxr.XLSXBook",
    locations=["file", "memory"],
    file_types=[__FILE_TYPE__, "xlsm"],
    stream_type="binary",
).add_a_reader(
    relative_plugin_class_path="xlsxr.XLSXBookInContent",
    locations=["content"],
    file_types=[__FILE_TYPE__, "xlsm"],
    stream_type="binary",
).add_a_writer(
    relative_plugin_class_path="xlsxw.XLSXWriter",
    locations=["file", "memory"],
    file_types=[__FILE_TYPE__, "xlsm"],
    stream_type="binary",
)


def save_data(afile, data, file_type=None, **keywords):
    """standalone module function for writing module supported file type"""
    if isstream(afile) and file_type is None:
        file_type = __FILE_TYPE__
    write_data(afile, data, file_type=file_type, **keywords)


def get_data(afile, file_type=None, **keywords):
    """standalone module function for reading module supported file type"""
    if isstream(afile) and file_type is None:
        file_type = __FILE_TYPE__
    return read_data(afile, file_type=file_type, **keywords)
