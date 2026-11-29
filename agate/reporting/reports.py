"""
Daily reports built from percentile calculations.

A :class:`DailyReport` records everything needed to audit one percentile:
the input version, the original ordering convention, the calculation rule and
the fully traced :class:`~agate.reporting.provenance.PercentileResult`. Reports
that retained this metadata can be re-opened and re-checked against the
immutable archived versions. A report of which only the result value remains
is explicitly marked as not traceable.
"""

import datetime
import json
from decimal import Decimal

from agate.aggregations.percentiles import CDF_RULE, Percentiles
from agate.reporting.provenance import Origin, PercentileResult


class Traceability:
    """
    The outcome of re-opening a published report.

    :param traceable:
        Whether the source records could be located at all.
    :param report:
        The stored report.
    :param recomputed:
        The result recomputed from the archived input version, or ``None``
        when the report is not traceable.
    :param consistent:
        Whether the recomputed result matches the published one.
    :param note:
        Human-readable explanation, including the reason when not traceable.
    """
    __slots__ = ('traceable', 'report', 'recomputed', 'consistent', 'note')

    def __init__(self, traceable, report, recomputed, consistent, note):
        self.traceable = traceable
        self.report = report
        self.recomputed = recomputed
        self.consistent = consistent
        self.note = note

    def __repr__(self):
        state = 'traceable' if self.traceable else 'not traceable'
        return f'Traceability({state!r}, consistent={self.consistent!r}, note={self.note!r})'


class DailyReport:
    """
    One published daily-report percentile.

    :param report_id:
        Unique report identifier.
    :param input_version_id:
        The archived version the report was calculated from.
    :param percentile:
        The percentile number, from 0 to 100.
    :param result:
        The traced :class:`PercentileResult`.
    :param ordering:
        The original ordering convention for equal values.
    :param rule:
        The calculation rule in force when the report was published.
    :param traceable:
        Whether the report retains enough metadata to be re-checked.
    """
    def __init__(self, report_id, input_version_id, percentile, result, ordering, rule, traceable=True):
        self.report_id = report_id
        self.input_version_id = input_version_id
        self.percentile = percentile
        self.result = result
        self.ordering = ordering
        self.rule = rule
        self.traceable = traceable

    @property
    def value(self):
        return self.result.value if self.result is not None else None

    @property
    def total_valid(self):
        return self.result.total_valid if self.result is not None else None

    @property
    def mode(self):
        return self.result.mode if self.result is not None else None

    def origins(self):
        return self.result.origins if self.result is not None else ()

    def describe(self):
        """
        Return the audit lines a daily report must show.
        """
        if not self.traceable or self.result is None:
            return [
                f'report {self.report_id}: source not traceable',
                f'published value: {self.value}',
            ]

        lines = [
            f'report {self.report_id}: valid total {self.result.total_valid}',
            f'percentile {self.percentile}: {self.result.mode} value {self.result.value}',
        ]

        for origin in self.result.origins:
            lines.append(
                f'origin {origin.source}{origin.index} revision {origin.revision}'
            )

        lines.append(f'rule {self.rule}; ordering {self.ordering}')

        return lines


class ReportRegistry:
    """
    Publishes and re-opens reports against an :class:`ArchiveStore`.
    """
    def __init__(self, store, path=None):
        self.store = store
        self.path = path
        self.reports = {}

        if path is not None:
            self._load()

    def publish(self, report_id, version_id, percentile, rule=CDF_RULE, ordering=None):
        """
        Publish a traceable report from an existing archived version.
        """
        version = self.store.versions[version_id]
        result = self.store.percentile(version_id, percentile, rule=rule)
        report = DailyReport(
            report_id, version_id, percentile, result,
            ordering or version.ordering, rule, traceable=True,
        )
        self.reports[report_id] = report
        self._save()

        return report

    def publish_value_only(self, report_id, value):
        """
        Record an old report of which only the result value remains.
        """
        report = DailyReport(report_id, None, None, None, None, None, traceable=False)
        report.result = PercentileResult(
            percentile=None,
            value=value,
            total_valid=None,
            mode=None,
            origins=(),
            low_rank=None,
            high_rank=None,
            rule=None,
            ordering=None,
        )
        self.reports[report_id] = report
        self._save()

        return report

    def reopen(self, report_id):
        """
        Re-check a report against its archived input version.
        """
        report = self.reports[report_id]

        if not report.traceable or report.input_version_id is None:
            return Traceability(
                False, report, None, False,
                'source not traceable: only the result value was retained',
            )

        if report.input_version_id not in self.store.versions:
            return Traceability(
                False, report, None, False,
                f'input version {report.input_version_id} is no longer available',
            )

        recomputed = self.store.percentile(
            report.input_version_id, report.percentile, rule=report.rule,
        )

        consistent = (
            recomputed.value == report.result.value
            and recomputed.mode == report.result.mode
            and recomputed.total_valid == report.result.total_valid
            and recomputed.origins == report.result.origins
        )

        if consistent:
            note = 'recomputed from the archived input version under the original rule and ordering'
        else:
            note = 'archived input no longer reproduces the published result'

        return Traceability(True, report, recomputed, consistent, note)

    def _load(self):
        try:
            with open(self.path, encoding='utf-8') as handle:
                payload = json.load(handle)
        except FileNotFoundError:
            return

        for report_data in payload['reports']:
            self.reports[report_data['report_id']] = _report_from_dict(report_data)

    def _save(self):
        if self.path is None:
            return

        payload = {
            'reports': [_report_to_dict(report) for report in self.reports.values()],
        }

        with open(self.path, 'w', encoding='utf-8') as handle:
            json.dump(payload, handle, indent=2, default=_json_default)


def percentile_report_for_table(table, column_name, percentile, sources=None):
    """
    Compute a traced percentile directly from a plain :class:`.Table`.

    Null readings are excluded as usual but keep their place in the source
    sequence. When *sources* is omitted the table's row positions are used as
    original indices and the table is treated as a single source.
    """
    if sources is None:
        sources = [Origin('table', index + 1, None) for index, _ in enumerate(table.rows)]

    results = Percentiles(column_name).run_with_sources(table, sources)

    return results[percentile]


def _report_to_dict(report):
    return {
        'report_id': report.report_id,
        'input_version_id': report.input_version_id,
        'percentile': report.percentile,
        'ordering': report.ordering,
        'rule': report.rule,
        'traceable': report.traceable,
        'result': _result_to_dict(report.result),
    }


def _result_to_dict(result):
    if result is None:
        return None

    return {
        'percentile': result.percentile,
        'value': _json_default(result.value),
        'total_valid': result.total_valid,
        'mode': result.mode,
        'origins': [
            {'source': origin.source, 'index': origin.index, 'revision': origin.revision}
            for origin in result.origins
        ],
        'low_rank': result.low_rank,
        'high_rank': result.high_rank,
        'rule': result.rule,
        'ordering': result.ordering,
    }


def _report_from_dict(data):
    result = PercentileResult(
        percentile=data['result']['percentile'],
        value=_decode_value(data['result']['value']),
        total_valid=data['result']['total_valid'],
        mode=data['result']['mode'],
        origins=[
            Origin(item['source'], item['index'], item['revision'])
            for item in data['result']['origins']
        ],
        low_rank=data['result']['low_rank'],
        high_rank=data['result']['high_rank'],
        rule=data['result']['rule'],
        ordering=data['result']['ordering'],
    ) if data['result'] is not None else None

    return DailyReport(
        data['report_id'], data['input_version_id'], data['percentile'],
        result, data['ordering'], data['rule'], data['traceable'],
    )


def _decode_value(value):
    if isinstance(value, dict) and value.get('__type__') == 'Decimal':
        return Decimal(value['value'])

    if isinstance(value, dict) and value.get('__type__') == 'timedelta':
        return datetime.timedelta(seconds=value['seconds'])

    return value


def _json_default(value):
    if isinstance(value, Decimal):
        return {'__type__': 'Decimal', 'value': str(value)}

    if isinstance(value, datetime.timedelta):
        return {'__type__': 'timedelta', 'seconds': value.total_seconds()}

    raise TypeError(f'Object of type {type(value).__name__} is not JSON serializable')
