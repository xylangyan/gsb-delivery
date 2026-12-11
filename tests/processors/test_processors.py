# SPDX-License-Identifier: MIT OR Apache-2.0
# This file is dual licensed under the terms of the Apache License, Version
# 2.0, and the MIT License.  See the LICENSE file in the root of this
# repository for complete details.

from __future__ import annotations

import asyncio
import functools
import inspect
import json
import logging
import os
import pickle
import sys
import threading

from io import StringIO

import pytest

import structlog

from structlog import BoundLogger
from structlog._utils import get_processname
from structlog.processors import (
    CallsiteParameter,
    CallsiteParameterAdder,
    EventRenamer,
    ExceptionPrettyPrinter,
    JSONRenderer,
    StackInfoRenderer,
    UnicodeDecoder,
    UnicodeEncoder,
    _figure_out_exc_info,
    format_exc_info,
)
from structlog.stdlib import ProcessorFormatter
from structlog.testing import CapturingLoggerFactory
from structlog.typing import EventDict, ExcInfo

from ..additional_frame import additional_frame


try:
    import simplejson
except ImportError:
    simplejson = None


class TestUnicodeEncoder:
    def test_encodes(self):
        """
        Unicode strings get encoded (as UTF-8 by default).
        """
        e = UnicodeEncoder()

        assert {"foo": b"b\xc3\xa4r"} == e(None, None, {"foo": "b\xe4r"})

    def test_passes_arguments(self):
        """
        Encoding options are passed into the encoding call.
        """
        e = UnicodeEncoder("latin1", "xmlcharrefreplace")

        assert {"foo": b"&#8211;"} == e(None, None, {"foo": "\u2013"})

    def test_bytes_nop(self):
        """
        If the string is already bytes, don't do anything.
        """
        e = UnicodeEncoder()

        assert {"foo": b"b\xc3\xa4r"} == e(None, None, {"foo": b"b\xc3\xa4r"})


class TestUnicodeDecoder:
    def test_decodes(self):
        """
        Byte strings get decoded (as UTF-8 by default).
        """
        ud = UnicodeDecoder()

        assert {"foo": "b\xe4r"} == ud(None, None, {"foo": b"b\xc3\xa4r"})

    def test_passes_arguments(self):
        """
        Encoding options are passed into the encoding call.
        """
        ud = UnicodeDecoder("utf-8", "ignore")

        assert {"foo": ""} == ud(None, None, {"foo": b"\xa1\xa4"})

    def test_bytes_nop(self):
        """
        If the value is already unicode, don't do anything.
        """
        ud = UnicodeDecoder()

        assert {"foo": "b\u2013r"} == ud(None, None, {"foo": "b\u2013r"})


class TestExceptionPrettyPrinter:
    def test_stdout_by_default(self):
        """
        If no file is supplied, use stdout.
        """
        epp = ExceptionPrettyPrinter()

        assert sys.stdout is epp._file

    def test_prints_exception(self, sio):
        """
        If there's an `exception` key in the event_dict, just print it out.
        This happens if `format_exc_info` was run before us in the chain.
        """
        epp = ExceptionPrettyPrinter(file=sio)
        try:
            raise ValueError
        except ValueError:
            ed = format_exc_info(None, None, {"exc_info": True})
        epp(None, None, ed)

        out = sio.getvalue()

        assert "test_prints_exception" in out
        assert "raise ValueError" in out

    def test_uses_exception_formatter(self, sio):
        """
        If an `exception_formatter` is passed, use that to render the
        exception rather than the default.
        """

        def formatter(exc_info: ExcInfo) -> str:
            return f"error: {exc_info}"

        epp = ExceptionPrettyPrinter(file=sio, exception_formatter=formatter)
        try:
            raise ValueError
        except ValueError as e:
            epp(None, None, {"exc_info": True})
            formatted = formatter(e)

        out = sio.getvalue()

        assert formatted in out

    def test_removes_exception_after_printing(self, sio):
        """
        After pretty printing `exception` is removed from the event_dict.
        """
        epp = ExceptionPrettyPrinter(sio)
        try:
            raise ValueError
        except ValueError:
            ed = format_exc_info(None, None, {"exc_info": True})

        assert "exception" in ed

        new_ed = epp(None, None, ed)

        assert "exception" not in new_ed

    def test_handles_exc_info(self, sio):
        """
        If `exc_info` is passed in, it behaves like `format_exc_info`.
        """
        epp = ExceptionPrettyPrinter(sio)
        try:
            raise ValueError
        except ValueError:
            epp(None, None, {"exc_info": True})

        out = sio.getvalue()

        assert "test_handles_exc_info" in out
        assert "raise ValueError" in out

    def test_removes_exc_info_after_printing(self, sio):
        """
        After pretty printing `exception` is removed from the event_dict.
        """
        epp = ExceptionPrettyPrinter(sio)
        try:
            raise ValueError
        except ValueError:
            ed = epp(None, None, {"exc_info": True})

        assert "exc_info" not in ed

    def test_nop_if_no_exception(self, sio):
        """
        If there is no exception, don't print anything.
        """
        epp = ExceptionPrettyPrinter(sio)
        epp(None, None, {})

        assert "" == sio.getvalue()

    def test_own_exc_info(self, sio):
        """
        If exc_info is a tuple, use it.
        """
        epp = ExceptionPrettyPrinter(sio)
        try:
            raise ValueError("XXX")
        except ValueError:
            ei = sys.exc_info()

        epp(None, None, {"exc_info": ei})

        assert "XXX" in sio.getvalue()

    def test_exception_on_py3(self, sio):
        """
        On Python 3, it's also legal to pass an Exception.
        """
        epp = ExceptionPrettyPrinter(sio)
        try:
            raise ValueError("XXX")
        except ValueError as e:
            epp(None, None, {"exc_info": e})

        assert "XXX" in sio.getvalue()


@pytest.fixture
def sir():
    return StackInfoRenderer()


class TestStackInfoRenderer:
    def test_removes_stack_info(self, sir):
        """
        The `stack_info` key is removed from `event_dict`.
        """
        ed = sir(None, None, {"stack_info": True})

        assert "stack_info" not in ed

    def test_adds_stack_if_asked(self, sir):
        """
        If `stack_info` is true, `stack` is added.
        """
        ed = sir(None, None, {"stack_info": True})

        assert "stack" in ed

    def test_renders_correct_stack(self, sir):
        """
        The rendered stack is correct.
        """
        ed = sir(None, None, {"stack_info": True})

        assert 'ed = sir(None, None, {"stack_info": True})' in ed["stack"]

    def test_additional_ignores(self):
        """
        Filtering of names works.
        """
        sir = StackInfoRenderer(["tests.additional_frame"])

        ed = additional_frame(
            functools.partial(sir, None, None, {"stack_info": True})
        )

        assert "additional_frame.py" not in ed["stack"]


class TestFigureOutExcInfo:
    @pytest.mark.parametrize("true_value", [True, 1, 1.1])
    def test_obtains_exc_info_on_True(self, true_value):
        """
        If the passed argument evaluates to True obtain exc_info ourselves.
        """
        try:
            0 / 0
        except Exception:
            assert sys.exc_info() == _figure_out_exc_info(true_value)
        else:
            pytest.fail("Exception not raised.")

    def test_py3_exception_no_traceback(self):
        """
        Exceptions without tracebacks are simply returned with None for
        traceback.
        """
        e = ValueError()

        assert (e.__class__, e, None) == _figure_out_exc_info(e)


class TestCallsiteParameterAdder:
    parameter_strings = {
        "pathname",
        "filename",
        "module",
        "func_name",
        "lineno",
        "thread",
        "thread_name",
        "process",
        "process_name",
    }

    # Exclude QUAL_NAME and QUAL_MODULE from the general set to keep parity with
    # stdlib LogRecord-derived parameters. QUAL_NAME and QUAL_MODULE are tested
    # separately.
    _all_parameters = {
        p
        for p in set(CallsiteParameter)
        if p
        not in (CallsiteParameter.QUAL_NAME, CallsiteParameter.QUAL_MODULE)
    }

    def test_all_parameters(self) -> None:
        """
        All callsite parameters are included in ``self.parameter_strings`` and
        the dictionary returned by ``self.get_callsite_parameters`` contains
        keys for all callsite parameters.
        """

        assert self.parameter_strings == {
            member.value for member in self._all_parameters
        }
        assert self.parameter_strings == self.get_callsite_parameters().keys()

    @pytest.mark.skipif(
        sys.version_info < (3, 11), reason="QUAL_NAME requires Python 3.11+"
    )
    def test_qual_name_structlog(self) -> None:
        """
        QUAL_NAME is added for structlog-originated events on Python 3.11+.
        """
        processor = CallsiteParameterAdder(
            parameters={CallsiteParameter.QUAL_NAME}
        )
        event_dict: EventDict = {"event": "msg"}
        actual = processor(None, None, event_dict)

        assert actual["qual_name"].endswith(
            f"{self.__class__.__name__}.test_qual_name_structlog"
        )

    def test_qual_module_structlog(self) -> None:
        """
        QUAL_MODULE is added for structlog-originated events.
        """
        processor = CallsiteParameterAdder(
            parameters={CallsiteParameter.QUAL_MODULE}
        )
        event_dict: EventDict = {"event": "msg"}
        actual = processor(None, None, event_dict)

        assert "tests.processors.test_processors" == actual["qual_module"]

    def test_qual_name_logging_origin_absent(self) -> None:
        """
        QUAL_NAME is not sourced from stdlib LogRecord and remains absent
        (because it doesn't exist).
        """
        processor = CallsiteParameterAdder(
            parameters={CallsiteParameter.QUAL_NAME}
        )
        record = logging.LogRecord(
            "name",
            logging.INFO,
            __file__,
            0,
            "message",
            None,
            None,
            "func",
        )
        event_dict: EventDict = {
            "event": "message",
            "_record": record,
            "_from_structlog": False,
        }
        actual = processor(None, None, event_dict)

        assert "qual_name" not in actual

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("wrapper_class", "method_name"),
        [
            (structlog.stdlib.BoundLogger, "ainfo"),
            (structlog.stdlib.AsyncBoundLogger, "info"),
        ],
    )
    async def test_async(self, wrapper_class, method_name) -> None:
        """
        Callsite information for async invocations are correct.
        Thread information is now correctly captured before async bridge.
        """
        string_io = StringIO()

        class StringIOLogger(structlog.PrintLogger):
            def __init__(self):
                super().__init__(file=string_io)

        processor = self.make_processor(None, ["concurrent", "threading"])
        structlog.configure(
            processors=[processor, JSONRenderer()],
            logger_factory=StringIOLogger,
            wrapper_class=wrapper_class,
            cache_logger_on_first_use=True,
        )

        logger = structlog.stdlib.get_logger()

        # Capture thread info before async call
        expected_thread = threading.get_ident()
        expected_thread_name = threading.current_thread().name

        callsite_params = self.get_callsite_parameters()
        await getattr(logger, method_name)("baz")
        logger_params = json.loads(string_io.getvalue())

        assert expected_thread == logger_params["thread"]
        assert expected_thread_name == logger_params["thread_name"]

        # Remove thread info from comparison for remaining params
        for key in ["thread", "thread_name"]:
            callsite_params.pop(key)
            logger_params.pop(key)

        assert {"event": "baz", **callsite_params} == logger_params

    @pytest.mark.asyncio
    async def test_async_native_logger(self) -> None:
        """
        Callsite thread information for native async invocations is correct.
        """
        cf = CapturingLoggerFactory()
        structlog.configure(
            processors=[
                CallsiteParameterAdder(
                    parameters=[
                        CallsiteParameter.THREAD,
                        CallsiteParameter.THREAD_NAME,
                    ]
                ),
            ],
            logger_factory=cf,
            wrapper_class=structlog._native.BoundLoggerFilteringAtInfo,
            cache_logger_on_first_use=True,
        )

        logger = structlog.get_logger()

        expected_thread = threading.get_ident()
        expected_thread_name = threading.current_thread().name

        await logger.ainfo("test native async")

        captured = cf.logger.calls[0].kwargs

        assert expected_thread == captured["thread"]
        assert expected_thread_name == captured["thread_name"]

    _nested_callsite_parameters = [
        CallsiteParameter.FILENAME,
        CallsiteParameter.LINENO,
        CallsiteParameter.FUNC_NAME,
        CallsiteParameter.THREAD,
        CallsiteParameter.THREAD_NAME,
    ]

    def _nested_adder(self, additional_ignores=None):
        return CallsiteParameterAdder(
            parameters=self._nested_callsite_parameters,
            additional_ignores=additional_ignores,
        )

    def _make_native(self, processors, context=None):
        cf = CapturingLoggerFactory()
        logger = structlog._native.BoundLoggerFilteringAtInfo(
            cf.logger, processors, context or {}
        )
        return logger, cf

    def _make_stdlib(self, file, processors, context=None):
        return structlog.stdlib.BoundLogger(
            structlog.PrintLogger(file=file), processors, context or {}
        )

    @pytest.mark.asyncio
    async def test_async_nested_native_ticket_own_callsite(self) -> None:
        """
        A ticket emitted synchronously from within a processor of an async
        native log call gets its own real callsite and worker thread, while
        the outer ticket keeps the coroutine callsite and its bound fields.
        """
        sub, sub_cf = self._make_native([self._nested_adder()])

        def emitting_processor(logger, method_name, event_dict):
            sub.info("sub-ticket")
            return event_dict

        main, main_cf = self._make_native(
            [
                emitting_processor,
                self._nested_adder(),
            ],
            {"bound_key": "bound_value"},
        )

        coroutine_thread = threading.get_ident()
        expected = self.get_callsite_parameters()
        await main.ainfo("main-ticket")

        main_entry = main_cf.logger.calls[0].kwargs
        sub_entry = sub_cf.logger.calls[0].kwargs

        assert main_entry["lineno"] == expected["lineno"]
        assert main_entry["func_name"] == (
            "test_async_nested_native_ticket_own_callsite"
        )
        assert main_entry["thread"] == coroutine_thread
        assert main_entry["bound_key"] == "bound_value"

        assert sub_entry["func_name"] == "emitting_processor"
        assert sub_entry["lineno"] != main_entry["lineno"]
        assert sub_entry["thread"] != coroutine_thread

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("wrapper_class", "method_name"),
        [
            (structlog.stdlib.BoundLogger, "ainfo"),
            (structlog.stdlib.AsyncBoundLogger, "info"),
        ],
    )
    async def test_async_nested_stdlib_ticket_own_callsite(
        self, wrapper_class, method_name
    ) -> None:
        """
        Both standard library async proxies attribute an independent ticket
        emitted from a processor to the processor's real callsite and the
        worker thread, while the outer ticket keeps the coroutine callsite.
        """
        sub_io = StringIO()
        sub = self._make_stdlib(
            sub_io,
            [self._nested_adder(), JSONRenderer()],
        )

        def emitting_processor(logger, method_name, event_dict):
            sub.info("sub-ticket")
            return event_dict

        processors = [
            emitting_processor,
            self._nested_adder(),
            JSONRenderer(),
        ]
        main_io = StringIO()
        if wrapper_class is structlog.stdlib.AsyncBoundLogger:
            main = wrapper_class(
                structlog.PrintLogger(file=main_io), processors, {}
            )
        else:
            main = wrapper_class(
                structlog.PrintLogger(file=main_io),
                processors,
                {"bound_key": "bound_value"},
            )

        coroutine_thread = threading.get_ident()
        expected = self.get_callsite_parameters()
        await getattr(main, method_name)("main-ticket")

        main_entry = json.loads(main_io.getvalue())
        sub_entry = json.loads(sub_io.getvalue())

        assert main_entry["lineno"] == expected["lineno"]
        assert main_entry["func_name"] == (
            "test_async_nested_stdlib_ticket_own_callsite"
        )
        assert main_entry["thread"] == coroutine_thread
        if wrapper_class is not structlog.stdlib.AsyncBoundLogger:
            assert main_entry["bound_key"] == "bound_value"

        assert sub_entry["func_name"] == "emitting_processor"
        assert sub_entry["lineno"] != main_entry["lineno"]
        assert sub_entry["thread"] != coroutine_thread

    @pytest.mark.asyncio
    @pytest.mark.parametrize("emit_before", [True, False])
    async def test_async_outer_location_stable_across_sub_timing(
        self, emit_before: bool
    ) -> None:
        """
        Whether the nested ticket is emitted before or after the outer ticket's
        callsite is collected, the outer ticket is always attributed to the
        same coroutine callsite.
        """
        sub, _sub_cf = self._make_native([self._nested_adder()])

        def emitting_processor(logger, method_name, event_dict):
            sub.info("sub-ticket")
            return event_dict

        adder = self._nested_adder()
        processors = (
            [emitting_processor, adder]
            if emit_before
            else [adder, emitting_processor]
        )
        main, main_cf = self._make_native(processors)

        expected = self.get_callsite_parameters()
        await main.ainfo("main-ticket")

        assert main_cf.logger.calls[0].kwargs["lineno"] == expected["lineno"]

    @pytest.mark.asyncio
    async def test_async_nested_filtered_or_failing_ticket_resets_location(
        self,
    ) -> None:
        """
        A filtered or raising nested ticket must not leak the captured
        coroutine location to a later ordinary entry emitted on the same
        thread once the outer processor keeps going.
        """

        def dropping(logger, method_name, event_dict):
            raise structlog.DropEvent

        def failing(logger, method_name, event_dict):
            raise RuntimeError("boom")

        drop_logger, drop_cf = self._make_native([dropping])
        fail_logger, _fail_cf = self._make_native([failing])
        normal_logger, normal_cf = self._make_native([self._nested_adder()])

        def emitting_processor(logger, method_name, event_dict):
            drop_logger.info("filtered")  # DropEvent is swallowed internally
            with pytest.raises(RuntimeError):
                fail_logger.info("failing")
            normal_logger.info("ordinary")
            return event_dict

        main, main_cf = self._make_native(
            [emitting_processor, self._nested_adder()]
        )

        coroutine_thread = threading.get_ident()
        expected = self.get_callsite_parameters()
        await main.ainfo("main-ticket")

        main_entry = main_cf.logger.calls[0].kwargs
        ordinary_entry = normal_cf.logger.calls[0].kwargs

        assert main_entry["lineno"] == expected["lineno"]
        assert main_entry["thread"] == coroutine_thread
        assert drop_cf.logger.calls == []

        assert ordinary_entry["func_name"] == "emitting_processor"
        assert ordinary_entry["lineno"] != main_entry["lineno"]
        assert ordinary_entry["thread"] != coroutine_thread

    @pytest.mark.asyncio
    async def test_async_parallel_tickets_keep_distinct_callsites(
        self,
    ) -> None:
        """
        Main tickets logged concurrently from different coroutines keep their
        shared coroutine call line, while their nested tickets keep their own
        processor call line and real worker threads.
        """
        sub, sub_cf = self._make_native([self._nested_adder()])

        def emitting_processor(logger, method_name, event_dict):
            sub.info(event_dict["event"] + "-sub")
            return event_dict

        main, main_cf = self._make_native(
            [emitting_processor, self._nested_adder()]
        )

        async def worker(tag: str) -> None:
            await main.ainfo(tag)

        await asyncio.gather(worker("alpha"), worker("beta"))

        mains = [call.kwargs for call in main_cf.logger.calls]
        subs = [call.kwargs for call in sub_cf.logger.calls]

        assert len(mains) == 2
        assert len(subs) == 2
        assert {entry["lineno"] for entry in mains} == {
            mains[0]["lineno"]
        }
        assert {entry["func_name"] for entry in mains} == {"worker"}
        assert {entry["func_name"] for entry in subs} == {
            "emitting_processor"
        }
        assert mains[0]["lineno"] != subs[0]["lineno"]
        assert {entry["thread"] for entry in subs}.isdisjoint(
            {entry["thread"] for entry in mains}
        )

    @pytest.mark.asyncio
    async def test_async_nested_ticket_honors_additional_ignores(self) -> None:
        """
        ``additional_ignores`` keeps applying to a nested ticket emitted from
        within a processor.
        """
        sub_io = StringIO()
        sub = self._make_stdlib(
            sub_io,
            [
                self._nested_adder(
                    additional_ignores=["tests.additional_frame"]
                ),
                JSONRenderer(),
            ],
        )
        main_io = StringIO()
        main = self._make_stdlib(main_io, [JSONRenderer()])

        def emitting_processor(logger, method_name, event_dict):
            additional_frame(functools.partial(sub.info, "sub-ticket"))
            return event_dict

        main._processors = (emitting_processor, JSONRenderer())

        await main.ainfo("main-ticket")

        sub_entry = json.loads(sub_io.getvalue())
        assert sub_entry["func_name"] == "emitting_processor"

    def test_sync_nested_ticket_own_callsite(self) -> None:
        """
        Outside of an async call the nesting guard is inert: a nested ticket
        still resolves its real frame and runs on the same thread, while the
        outer ticket keeps its own callsite.
        """
        sub, sub_cf = self._make_native([self._nested_adder()])

        def emitting_processor(logger, method_name, event_dict):
            sub.info("sub-ticket")
            return event_dict

        main, main_cf = self._make_native(
            [emitting_processor, self._nested_adder()]
        )

        expected = self.get_callsite_parameters()
        main.info("main-ticket")

        main_entry = main_cf.logger.calls[0].kwargs
        sub_entry = sub_cf.logger.calls[0].kwargs

        assert main_entry["lineno"] == expected["lineno"]
        assert (
            main_entry["func_name"] == "test_sync_nested_ticket_own_callsite"
        )
        assert sub_entry["func_name"] == "emitting_processor"
        assert sub_entry["lineno"] != main_entry["lineno"]
        assert sub_entry["thread"] == main_entry["thread"]

    def test_additional_ignores(self) -> None:
        """
        Stack frames from modules with names that start with values in
        `additional_ignores` are ignored when determining the callsite.
        """
        test_message = "test message"
        additional_ignores = ["tests.additional_frame"]
        processor = self.make_processor(None, additional_ignores)
        event_dict: EventDict = {"event": test_message}

        # Warning: the next two lines must appear exactly like this to make
        # line numbers match.
        callsite_params = self.get_callsite_parameters(1)
        actual = processor(None, None, event_dict)

        expected = {"event": test_message, **callsite_params}

        assert expected == actual

    @pytest.mark.parametrize("origin", ["logging", "structlog"])
    @pytest.mark.parametrize(
        "parameter_strings",
        [
            None,
            *[{parameter} for parameter in parameter_strings],
            set(),
            parameter_strings,
            {"pathname", "filename"},
            {"module", "func_name"},
        ],
    )
    def test_processor(
        self,
        origin: str,
        parameter_strings: set[str] | None,
    ):
        """
        The correct callsite parameters are added to event dictionaries.
        """
        test_message = "test message"
        processor = self.make_processor(parameter_strings)
        if origin == "structlog":
            event_dict: EventDict = {"event": test_message}
            callsite_params = self.get_callsite_parameters()
            actual = processor(None, None, event_dict)
        elif origin == "logging":
            callsite_params = self.get_callsite_parameters()
            record = logging.LogRecord(
                "name",
                logging.INFO,
                callsite_params["pathname"],
                callsite_params["lineno"],
                test_message,
                None,
                None,
                callsite_params["func_name"],
            )
            event_dict: EventDict = {
                "event": test_message,
                "_record": record,
                "_from_structlog": False,
            }
            actual = processor(None, None, event_dict)
        else:
            pytest.fail(f"invalid origin {origin}")
        actual = {
            key: value
            for key, value in actual.items()
            if not key.startswith("_")
        }
        callsite_params = self.filter_parameter_dict(
            callsite_params, parameter_strings
        )
        expected = {"event": test_message, **callsite_params}

        assert expected == actual

    @pytest.mark.parametrize(
        "setup",
        ["common-without-pre", "common-with-pre", "shared", "everywhere"],
    )
    @pytest.mark.parametrize("origin", ["logging", "structlog"])
    @pytest.mark.parametrize(
        "parameter_strings",
        [
            None,
            *[{parameter} for parameter in parameter_strings],
            set(),
            parameter_strings,
            {"pathname", "filename"},
            {"module", "func_name"},
        ],
    )
    def test_e2e(
        self,
        setup: str,
        origin: str,
        parameter_strings: set[str] | None,
    ) -> None:
        """
        Logging output contains the correct callsite parameters.
        """
        logger = logging.Logger(sys._getframe().f_code.co_name)
        string_io = StringIO()
        handler = logging.StreamHandler(string_io)
        processors = [self.make_processor(parameter_strings)]
        if setup == "common-without-pre":
            common_processors = processors
            formatter = ProcessorFormatter(
                processors=[*processors, JSONRenderer()]
            )
        elif setup == "common-with-pre":
            common_processors = processors
            formatter = ProcessorFormatter(
                foreign_pre_chain=processors,
                processors=[JSONRenderer()],
            )
        elif setup == "shared":
            common_processors = []
            formatter = ProcessorFormatter(
                processors=[*processors, JSONRenderer()],
            )
        elif setup == "everywhere":
            common_processors = processors
            formatter = ProcessorFormatter(
                foreign_pre_chain=processors,
                processors=[*processors, JSONRenderer()],
            )
        else:
            pytest.fail(f"invalid setup {setup}")
        handler.setFormatter(formatter)
        handler.setLevel(0)
        logger.addHandler(handler)
        logger.setLevel(0)

        test_message = "test message"
        if origin == "logging":
            callsite_params = self.get_callsite_parameters()
            logger.info(test_message)
        elif origin == "structlog":
            ctx = {}
            bound_logger = BoundLogger(
                logger,
                [*common_processors, ProcessorFormatter.wrap_for_formatter],
                ctx,
            )
            callsite_params = self.get_callsite_parameters()
            bound_logger.info(test_message)
        else:
            pytest.fail(f"invalid origin {origin}")

        callsite_params = self.filter_parameter_dict(
            callsite_params, parameter_strings
        )
        actual = {
            key: value
            for key, value in json.loads(string_io.getvalue()).items()
            if not key.startswith("_")
        }
        expected = {"event": test_message, **callsite_params}

        assert expected == actual

    def test_pickeable_callsite_parameter_adder(self) -> None:
        """
        An instance of ``CallsiteParameterAdder`` can be pickled.  This
        functionality may be used to propagate structlog configurations to
        subprocesses.
        """
        pickle.dumps(CallsiteParameterAdder())

    @classmethod
    def make_processor(
        cls,
        parameter_strings: set[str] | None,
        additional_ignores: list[str] | None = None,
    ) -> CallsiteParameterAdder:
        """
        Creates a ``CallsiteParameterAdder`` with parameters matching the
        supplied *parameter_strings* values and with the supplied
        *additional_ignores* values.

        Args:
            parameter_strings:
                Strings for which corresponding ``CallsiteParameters`` should
                be included in the resulting ``CallsiteParameterAdded``.

            additional_ignores:
                Used as *additional_ignores* for the resulting
                ``CallsiteParameterAdded``.
        """
        if parameter_strings is None:
            return CallsiteParameterAdder(
                parameters=cls._all_parameters,
                additional_ignores=additional_ignores,
            )

        parameters = cls.filter_parameters(parameter_strings)
        return CallsiteParameterAdder(
            parameters=parameters,
            additional_ignores=additional_ignores,
        )

    @classmethod
    def filter_parameters(
        cls, parameter_strings: set[str] | None
    ) -> set[CallsiteParameter]:
        """
        Returns a set containing all ``CallsiteParameter`` members with values
        that are in ``parameter_strings``.

        Args:
            parameter_strings:
                The parameters strings for which corresponding
                ``CallsiteParameter`` members should be returned. If this value
                is `None` then all ``CallsiteParameter`` will be returned.
        """
        if parameter_strings is None:
            return cls._all_parameters
        return {
            parameter
            for parameter in cls._all_parameters
            if parameter.value in parameter_strings
        }

    @classmethod
    def filter_parameter_dict(
        cls, input: dict[str, object], parameter_strings: set[str] | None
    ) -> dict[str, object]:
        """
        Returns a dictionary that is equivalent to *input* but with all keys
        not in *parameter_strings* removed.

        Args:
            parameter_strings:
                The keys to keep in the dictionary, if this value is ``None``
                then all keys matching ``cls.parameter_strings`` are kept.
        """
        if parameter_strings is None:
            parameter_strings = cls.parameter_strings
        return {
            key: value
            for key, value in input.items()
            if key in parameter_strings
        }

    @classmethod
    def get_callsite_parameters(cls, offset: int = 1) -> dict[str, object]:
        """
        This function creates dictionary of callsite parameters for the line
        that is ``offset`` lines after the invocation of this function.

        Args:
            offset:
                The amount of lines after the invocation of this function that
                callsite parameters should be generated for.
        """
        frame_info = inspect.stack()[1]
        frame_traceback = inspect.getframeinfo(frame_info[0])
        return {
            "pathname": frame_traceback.filename,
            "filename": os.path.basename(frame_traceback.filename),
            "module": os.path.splitext(
                os.path.basename(frame_traceback.filename)
            )[0],
            "func_name": frame_info.function,
            "lineno": frame_info.lineno + offset,
            "thread": threading.get_ident(),
            "thread_name": threading.current_thread().name,
            "process": os.getpid(),
            "process_name": get_processname(),
        }


class TestRenameKey:
    def test_rename_once(self):
        """
        Renaming event to something else works.
        """
        assert {"msg": "hi", "foo": "bar"} == EventRenamer("msg")(
            None, None, {"event": "hi", "foo": "bar"}
        )

    def test_rename_twice(self):
        """
        Renaming both from and to `event` works.
        """
        assert {
            "msg": "hi",
            "event": "fabulous",
            "foo": "bar",
        } == EventRenamer("msg", "_event")(
            None, None, {"event": "hi", "foo": "bar", "_event": "fabulous"}
        )

    def test_replace_by_key_is_optional(self):
        """
        The key that is renamed to `event` doesn't have to exist.
        """
        assert {"msg": "hi", "foo": "bar"} == EventRenamer("msg", "missing")(
            None, None, {"event": "hi", "foo": "bar"}
        )
