#  BSD 3-Clause License
#
#  Copyright (c) 2019, Elasticsearch BV
#  All rights reserved.
#
#  Redistribution and use in source and binary forms, with or without
#  modification, are permitted provided that the following conditions are met:
#
#  * Redistributions of source code must retain the above copyright notice, this
#    list of conditions and the following disclaimer.
#
#  * Redistributions in binary form must reproduce the above copyright notice,
#    this list of conditions and the following disclaimer in the documentation
#    and/or other materials provided with the distribution.
#
#  * Neither the name of the copyright holder nor the names of its
#    contributors may be used to endorse or promote products derived from
#    this software without specific prior written permission.
#
#  THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
#  AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
#  IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
#  DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE
#  FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
#  DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
#  SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
#  CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,
#  OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
#  OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.

import logging
import time
from multiprocessing.dummy import Pool

import mock
import pytest

from elasticapm.conf import constants
from elasticapm.metrics.base_metrics import Counter, Gauge, MetricSet, MetricsRegistry, NoopMetric, Timer
from tests.utils import assert_any_record_contains


class DummyMetricSet(MetricSet):
    def before_collect(self):
        self.gauge("a.b.c.d").val = 0
        self.gauge("a").val = 0
        self.gauge("b").val = 0
        self.gauge("c").val = 0


@pytest.mark.parametrize("elasticapm_client", [{"metrics_interval": "30s"}], indirect=True)
def test_metrics_registry(elasticapm_client):
    registry = MetricsRegistry(elasticapm_client)
    registry.register("tests.metrics.base_tests.DummyMetricSet")
    registry.collect()
    assert len(elasticapm_client.events[constants.METRICSET])


@pytest.mark.parametrize("elasticapm_client", [{"metrics_interval": "30s"}], indirect=True)
def test_metrics_registry_instance(elasticapm_client):
    registry = MetricsRegistry(elasticapm_client)
    registry.register(DummyMetricSet)
    registry.collect()
    assert len(elasticapm_client.events[constants.METRICSET])


@pytest.mark.parametrize(
    "elasticapm_client",
    [{"metrics_sets": "tests.metrics.base_tests.DummyMetricSet", "disable_metrics": "a.*,*c"}],
    indirect=True,
)
def test_disable_metrics(elasticapm_client):
    elasticapm_client.metrics.collect()
    metrics = elasticapm_client.events[constants.METRICSET][0]
    assert "a" in metrics["samples"]
    assert "b" in metrics["samples"]
    assert "a.b.c.d" not in metrics["samples"]
    assert "c" not in metrics["samples"]


def test_metrics_counter(elasticapm_client):
    metricset = MetricSet(MetricsRegistry(elasticapm_client))
    metricset.counter("x").inc()
    data = next(metricset.collect())
    assert data["samples"]["x"]["value"] == 1
    metricset.counter("x").inc(10)
    data = next(metricset.collect())
    assert data["samples"]["x"]["value"] == 11
    metricset.counter("x").dec(10)
    data = next(metricset.collect())
    assert data["samples"]["x"]["value"] == 1
    metricset.counter("x").dec()
    data = next(metricset.collect())
    assert data["samples"]["x"]["value"] == 0


def test_metrics_histogram(elasticapm_client):
    metricset = MetricSet(MetricsRegistry(elasticapm_client))
    hist = metricset.histogram("x", buckets=[1, 10, 100])
    assert len(hist.buckets) == 4

    hist.update(0.3)
    hist.update(1)
    hist.update(5)
    hist.update(20)
    hist.update(100)
    hist.update(1000)

    data = list(metricset.collect())
    assert len(data) == 1
    d = data[0]
    assert d["samples"]["x"]["counts"] == [2, 1, 2, 1]
    assert d["samples"]["x"]["values"] == [0.5, 5.5, 55.0, 100]


def test_metrics_labels(elasticapm_client):
    metricset = MetricSet(MetricsRegistry(elasticapm_client))
    metricset.counter("x", mylabel="a").inc()
    metricset.counter("y", mylabel="a").inc()
    metricset.counter("x", mylabel="b").inc().inc()
    metricset.counter("x", mylabel="b", myotherlabel="c").inc()
    metricset.counter("x", mylabel="a").dec()
    data = list(metricset.collect())
    asserts = 0
    for d in data:
        if d["tags"] == {"mylabel": "a"}:
            assert d["samples"]["x"]["value"] == 0
            assert d["samples"]["y"]["value"] == 1
            asserts += 1
        elif d["tags"] == {"mylabel": "b"}:
            assert d["samples"]["x"]["value"] == 2
            asserts += 1
        elif d["tags"] == {"mylabel": "b", "myotherlabel": "c"}:
            assert d["samples"]["x"]["value"] == 1
            asserts += 1
    assert asserts == 3


def test_metrics_multithreaded(elasticapm_client):
    metricset = MetricSet(MetricsRegistry(elasticapm_client))
    pool = Pool(5)

    def target():
        for i in range(500):
            metricset.counter("x").inc(i + 1)
            time.sleep(0.0000001)

    [pool.apply_async(target, ()) for i in range(10)]
    pool.close()
    pool.join()
    expected = 10 * ((500 * 501) / 2)
    assert metricset.counter("x").val == expected


@pytest.mark.parametrize("sending_elasticapm_client", [{"metrics_interval": "30s"}], indirect=True)
def test_metrics_flushed_on_shutdown(sending_elasticapm_client):
    # this is ugly, we need an API for this at some point...
    metricset = MetricSet(sending_elasticapm_client.metrics)
    sending_elasticapm_client.metrics._metricsets["foo"] = metricset
    metricset.counter("x").inc()
    sending_elasticapm_client.close()
    assert sending_elasticapm_client.httpserver.payloads
    for item in sending_elasticapm_client.httpserver.payloads[0]:
        try:
            assert item["metricset"]["samples"]["x"]["value"] == 1
            break
        except KeyError:
            pass
    else:
        assert False, "no item found with matching dict path metricset.samples.x.value"


@mock.patch("elasticapm.metrics.base_metrics.DISTINCT_LABEL_LIMIT", 3)
def test_metric_limit(caplog, elasticapm_client):
    m = MetricSet(MetricsRegistry(elasticapm_client))
    with caplog.at_level(logging.WARNING, logger="elasticapm.metrics"):
        for i in range(2):
            counter = m.counter("counter", some_label=i)
            gauge = m.gauge("gauge", some_label=i)
            timer = m.timer("timer", some_label=i)
            if i == 0:
                assert isinstance(timer, Timer)
                assert isinstance(gauge, Gauge)
                assert isinstance(counter, Counter)
            else:
                assert isinstance(timer, NoopMetric)
                assert isinstance(gauge, NoopMetric)
                assert isinstance(counter, NoopMetric)
    assert_any_record_contains(caplog.records, "The limit of 3 metricsets has been reached", "elasticapm.metrics")


def test_metrics_not_collected_if_zero_and_reset(elasticapm_client):
    m = MetricSet(MetricsRegistry(elasticapm_client))
    counter = m.counter("counter", reset_on_collect=False)
    resetting_counter = m.counter("resetting_counter", reset_on_collect=True)
    gauge = m.gauge("gauge", reset_on_collect=False)
    resetting_gauge = m.gauge("resetting_gauge", reset_on_collect=True)
    timer = m.timer("timer", reset_on_collect=False, unit="us")
    resetting_timer = m.timer("resetting_timer", reset_on_collect=True, unit="us")

    counter.inc(), resetting_counter.inc()
    gauge.val = 5
    resetting_gauge.val = 5
    timer.update(1, 1)
    resetting_timer.update(1, 1)

    data = list(m.collect())
    more_data = list(m.collect())
    assert set(data[0]["samples"].keys()) == {
        "counter",
        "resetting_counter",
        "gauge",
        "resetting_gauge",
        "timer.count",
        "timer.sum.us",
        "resetting_timer.count",
        "resetting_timer.sum.us",
    }
    assert set(more_data[0]["samples"].keys()) == {"counter", "gauge", "timer.count", "timer.sum.us"}


def test_metrics_collision_verification_withholds_timer_group(elasticapm_client):
    registry = MetricsRegistry(elasticapm_client, verify_collisions=True)
    m = MetricSet(registry)
    timer = m.timer("pull", unit="us", reset_on_collect=True, lane=1)
    gauge = m.gauge("pull.count", reset_on_collect=True, lane="1")
    other = m.counter("pull.requests", reset_on_collect=True, lane="2")

    timer.update(15, 3)
    gauge.val = 9
    other.inc(2)

    data = list(m.collect())
    assert data == [
        {
            "samples": {"pull.requests": {"value": 2}},
            "tags": {"lane": "2"},
            "timestamp": data[0]["timestamp"],
        }
    ]

    withheld = m.withheld()
    assert len(withheld) == 1
    assert withheld[0]["labels"] == {"lane": "1"}
    collision = withheld[0]["collisions"][0]
    assert collision["sample_key"] == "pull.count"
    assert collision["labels"] == {"lane": "1"}
    assert [metric["metric_type"] for metric in collision["metrics"]] == ["gauge", "timer"]
    assert [metric["registered_name"] for metric in collision["metrics"]] == ["pull.count", "pull"]

    # neither the timer nor the gauge was cleared for the withheld group
    assert timer.val == (15, 3)
    assert gauge.val == 9
    assert other.val == 0

    # only the gauge changed, so the next round emits the timer and clears it
    gauge.val = 0
    data = list(m.collect())
    assert data == [
        {
            "samples": {"pull.sum.us": {"value": 15}, "pull.count": {"value": 3}},
            "tags": {"lane": "1"},
            "timestamp": data[0]["timestamp"],
        }
    ]
    assert timer.val == (0, 0)
    assert gauge.val == 0
    assert m.last_collisions == []
    # the reason for the earlier withheld round is still available
    assert m.collision_log[0][0]["sample_key"] == "pull.count"
    assert m.collision_log[0][0]["labels"] == {"lane": "1"}


def test_metrics_collision_verification_histogram(elasticapm_client):
    registry = MetricsRegistry(elasticapm_client, verify_collisions=True)
    m = MetricSet(registry)
    histo = m.histogram("bucket", reset_on_collect=True, lane="1", buckets=[1, 10])
    gauge = m.gauge("bucket", lane="1")

    histo.update(5)
    gauge.val = 7

    assert list(m.collect()) == []
    collision = m.withheld()[0]["collisions"][0]
    assert collision["sample_key"] == "bucket"
    assert collision["labels"] == {"lane": "1"}
    assert [metric["metric_type"] for metric in collision["metrics"]] == ["gauge", "histogram"]
    # the histogram's non-empty bucket list keeps it in this round
    assert histo.val == [0, 1, 0]
    assert gauge.val == 7


def test_metrics_collision_verification_disabled_by_default(elasticapm_client):
    registry = MetricsRegistry(elasticapm_client)
    m = MetricSet(registry)
    timer = m.timer("pull", unit="us", reset_on_collect=True, lane=1)
    gauge = m.gauge("pull.count", reset_on_collect=True, lane="1")

    timer.update(15, 3)
    gauge.val = 9

    data = list(m.collect())
    assert data == [
        {
            "samples": {"pull.count": {"value": 3}, "pull.sum.us": {"value": 15}},
            "tags": {"lane": "1"},
            "timestamp": data[0]["timestamp"],
        }
    ]
    assert timer.val == (0, 0)
    assert gauge.val == 0
    assert m.last_collisions == []
    assert m.collision_log == []


def test_metrics_collision_verification_config_option(elasticapm_client):
    elasticapm_client.config.update("1", metrics_verify_collisions=True)
    registry = MetricsRegistry(elasticapm_client)
    m = MetricSet(registry)
    timer = m.timer("pull", unit="us", reset_on_collect=True, lane=1)
    gauge = m.gauge("pull.count", reset_on_collect=True, lane="1")

    timer.update(15, 3)
    gauge.val = 9

    assert list(m.collect()) == []
    assert m.withheld()[0]["collisions"][0]["sample_key"] == "pull.count"
    assert timer.val == (15, 3)
    assert gauge.val == 9


def test_metrics_collision_reported_in_log(caplog, elasticapm_client):
    registry = MetricsRegistry(elasticapm_client, verify_collisions=True)
    m = MetricSet(registry)
    m.timer("pull", unit="us", reset_on_collect=True, lane=1).update(15, 3)
    m.gauge("pull.count", reset_on_collect=True, lane="1").val = 9

    with caplog.at_level(logging.WARNING, logger="elasticapm.metrics"):
        list(m.collect())
    assert_any_record_contains(
        caplog.records,
        "Withholding metrics for labels {'lane': '1'}",
        "elasticapm.metrics",
    )


def test_metrics_collision_verification_disabled_keeps_last_write(elasticapm_client):
    m = MetricSet(MetricsRegistry(elasticapm_client))
    timer = m.timer("pull", unit="us", reset_on_collect=True, lane=1)
    gauge = m.gauge("pull.count", reset_on_collect=True, lane="1")

    timer.update(15, 3)
    gauge.val = 9

    data = list(m.collect())
    # the timer is collected after the gauge and overwrites its count sample
    assert data == [
        {
            "samples": {"pull.count": {"value": 3}, "pull.sum.us": {"value": 15}},
            "tags": {"lane": "1"},
            "timestamp": data[0]["timestamp"],
        }
    ]
    assert timer.val == (0, 0)
    assert gauge.val == 0


def test_metrics_reset_snapshot_keeps_late_updates(elasticapm_client):
    m = MetricSet(MetricsRegistry(elasticapm_client))
    timer = m.timer("t", reset_on_collect=True)
    gauge = m.gauge("g", reset_on_collect=True)
    counter = m.counter("c", reset_on_collect=True)
    histo = m.histogram("h", reset_on_collect=True, buckets=[1])

    timer.update(3, 1)
    gauge.val = 5
    counter.inc(2)
    histo.update(0.5)

    stream = m.collect()
    first = next(stream)
    # updates that arrive after the snapshot but before the reset stay for the next round
    timer.update(4, 2)
    gauge.val = 6
    counter.inc(3)
    histo.update(0.5)
    list(stream)

    assert first["samples"]["t.sum"]["value"] == 3
    assert timer.val == (4, 2)
    assert gauge.val == 6
    assert counter.val == 3
    assert histo.val == [1, 0]

    data = list(m.collect())
    assert data[0]["samples"] == {
        "c": {"value": 3},
        "g": {"value": 6, "type": "gauge"},
        "t.sum": {"value": 4},
        "t.count": {"value": 2},
        "h": {"counts": [1, 0], "values": [0.5, 1], "type": "histogram"},
    }


def test_underscore_metrics_deprecation(elasticapm_client):
    with pytest.warns(DeprecationWarning):
        elasticapm_client._metrics
