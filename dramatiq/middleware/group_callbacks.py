# This file is a part of Dramatiq.
#
# Copyright (C) 2017,2018 CLEARTYPE SRL <bogdan@cleartype.io>
#
# Dramatiq is free software; you can redistribute it and/or modify it
# under the terms of the GNU Lesser General Public License as published by
# the Free Software Foundation, either version 3 of the License, or (at
# your option) any later version.
#
# Dramatiq is distributed in the hope that it will be useful, but WITHOUT
# ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or
# FITNESS FOR A PARTICULAR PURPOSE.  See the GNU Lesser General Public
# License for more details.
#
# You should have received a copy of the GNU Lesser General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

from __future__ import annotations

import os
import warnings

from ..group_runs import (
    claim_execution,
    get_receipt,
    get_run_id,
    prepare_callback_message,
)
from ..rate_limits import Barrier, RateLimiterBackend
from .middleware import Middleware


class GroupCallbacks(Middleware):
    """Middleware that enables adding completion callbacks to |Groups|."""

    def __init__(self, rate_limiter_backend: RateLimiterBackend, *, barrier_ttl: int = 86400 * 1000) -> None:
        self.rate_limiter_backend = rate_limiter_backend

        _barrier_ttl_env = os.getenv("dramatiq_group_callback_barrier_ttl", None)
        if _barrier_ttl_env is not None:
            warnings.warn(
                "Configuring the barrier TTL via the 'dramatiq_group_callback_barrier_ttl' environment variable is deprecated; "
                "use the `barrier_ttl` argument of the `GroupCallbacks` middleware instead. "
                "The 'dramatiq_group_callback_barrier_ttl' environment variable will be removed in dramatiq v3.0.0.",
                FutureWarning,
                stacklevel=2,
            )
            self.barrier_ttl = int(_barrier_ttl_env)
        else:
            self.barrier_ttl = barrier_ttl

    def after_process_message(self, broker, message, *, result=None, exception=None):
        if exception is None:
            group_completion_uuid = message.options.get("group_completion_uuid")
            group_completion_callbacks = message.options.get("group_completion_callbacks")
            if group_completion_uuid and group_completion_callbacks:
                run_id = get_run_id(message)
                position = message.options.get("group_run_position")

                # A duplicate delivery must not reach the barrier twice,
                # otherwise the callback could fire with positions still
                # pending.  Only run-tracked groups carry a run id;
                # legacy groups keep their old behavior.
                if run_id is not None and not claim_execution(
                    broker,
                    run_id,
                    "barrier",
                    position=position,
                    step=message.options.get("group_run_step", 0),
                ):
                    return

                # Make sure this position's result is visible before the
                # barrier is signalled: completion callbacks must be able
                # to read the whole run as soon as they are delivered.
                if run_id is not None:
                    self._store_result_before_callback(broker, message, result)

                barrier = Barrier(
                    self.rate_limiter_backend,
                    group_completion_uuid,
                    ttl=self.barrier_ttl,
                )
                if barrier.wait(block=False):
                    receipt = get_receipt(message, broker=broker)
                    for callback in group_completion_callbacks:
                        from ..message import Message, generate_unique_id

                        callback_message = Message(**callback).copy(message_id=generate_unique_id())
                        if receipt is not None:
                            callback_message = prepare_callback_message(broker, callback_message, receipt)
                        else:
                            callback_message = callback_message.copy(
                                options={
                                    "group_completion_uuid": group_completion_uuid,
                                    "group_completion_run_id": run_id or group_completion_uuid,
                                }
                            )
                        broker.enqueue(callback_message)

    def _store_result_before_callback(self, broker, message, result):
        from ..results.middleware import Results

        results_middleware = next(
            (middleware for middleware in broker.middleware if isinstance(middleware, Results)),
            None,
        )
        if results_middleware is not None:
            results_middleware.store_message_result(broker, message, result)
