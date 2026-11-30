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
# FITNESS FOR A PARTICULAR PURPOSE. See the GNU Lesser General Public
# License for more details.
#
# You should have received a copy of the GNU Lesser General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
from __future__ import annotations

import time
from typing import TYPE_CHECKING, Iterable
from uuid import uuid4

from .broker import get_broker
from .group_runs import GroupReceipt, message_descriptor
from .rate_limits import Barrier
from .results import ResultMissing

if TYPE_CHECKING:
    from .message import Message


class pipeline:
    """Chain actors together, passing the result of one actor to the
    next one in line.

    Parameters:
      children(Iterable[Message|pipeline]): A sequence of messages or
        pipelines.  Child pipelines are flattened into the resulting
        pipeline.
      broker(Broker): The broker to run the pipeline on.  Defaults to
        the current global broker.
    """

    messages: list[Message]

    def __init__(self, children: Iterable[Message | pipeline], *, broker=None):
        self.broker = broker or get_broker()
        messages: list[Message]
        self.messages = messages = []

        for child in children:
            if isinstance(child, pipeline):
                messages.extend(message.copy() for message in child.messages)
            else:
                messages.append(child.copy())

        for message, next_message in zip(messages, messages[1:]):
            message.options["pipe_target"] = next_message.asdict()

    def __len__(self):
        """Returns the length of the pipeline."""
        return len(self.messages)

    def __or__(self, other):
        """Returns a new pipeline with "other" added to the end."""
        return type(self)(self.messages + [other])

    def __str__(self):  # pragma: no cover
        return "pipeline([%s])" % ", ".join(str(m) for m in self.messages)

    @property
    def completed(self):
        """Returns True when all the jobs in the pipeline have been
        completed.  This will always return False if the last actor in
        the pipeline doesn't store results.

        Raises:
          RuntimeError: If your broker doesn't have a result backend
            set up.
        """
        try:
            self.messages[-1].get_result()

            return True
        except ResultMissing:
            return False

    @property
    def completed_count(self):
        """Returns the total number of jobs that have been completed.
        Actors that don't store results are not counted, meaning this
        may be inaccurate if all or some of your actors don't store
        results.

        Raises:
          RuntimeError: If your broker doesn't have a result backend
            set up.

        Returns:
          int: The total number of results.
        """
        for count, message in enumerate(self.messages, start=1):
            try:
                message.get_result()
            except ResultMissing:
                return count - 1

        return count

    def run(self, *, delay=None):
        """Run this pipeline.

        Parameters:
          delay(int): The minimum amount of time, in milliseconds, the
            pipeline should be delayed by. If both pipeline's delay and
            first message's delay are provided, the bigger value will be
            used.

        Returns:
          pipeline: Itself.
        """
        delay = max(delay or 0, self.messages[0].options.get("delay") or 0) or None
        self.broker.enqueue(self.messages[0], delay=delay)
        return self

    def get_result(self, *, block=False, timeout=None):
        """Get the result of this pipeline.

        Pipeline results are represented by the result of the last
        message in the chain.

        Parameters:
          block(bool): Whether or not to block until a result is set.
          timeout(int): The maximum amount of time, in ms, to wait for
            a result when block is True.  Defaults to 10 seconds.

        Raises:
          ResultMissing: When block is False and the result isn't set.
          ResultTimeout: When waiting for a result times out.

        Returns:
          object: The result.
        """
        last_message = self.messages[-1]

        if isinstance(last_message, (group, pipeline)):
            return last_message.get_result(block=block, timeout=timeout)

        backend = self.broker.get_results_backend()
        return last_message.get_result(backend=backend, block=block, timeout=timeout)

    def get_results(self, *, block=False, timeout=None):
        """Get the results of each job in the pipeline.

        Parameters:
          block(bool): Whether or not to block until a result is set.
          timeout(int): The maximum amount of time, in ms, to wait for
            a result when block is True.  Defaults to 10 seconds.

        Raises:
          ResultMissing: When block is False and the result isn't set.
          ResultTimeout: When waiting for a result times out.

        Returns:
          A result generator.
        """
        deadline = None
        if timeout:
            deadline = time.monotonic() + timeout / 1000

        for message in self.messages:
            if deadline:
                timeout = max(0, int((deadline - time.monotonic()) * 1000))

            if isinstance(message, (group, pipeline)):
                yield message.get_result(block=block, timeout=timeout)

            backend = self.broker.get_results_backend()
            yield message.get_result(backend=backend, block=block, timeout=timeout)


class group:
    """Run a group of actors in parallel.

    Parameters:
      children(Iterator[Message|group|pipeline]): A sequence of
        messages, groups or pipelines.
      broker(Broker): The broker to run the group on.  Defaults to the
        current global broker.
    """

    def __init__(self, children, *, broker=None):
        self.children = list(children)
        self.broker = broker or get_broker()
        self.completion_callbacks = []
        self.receipts: list[GroupReceipt] = []

    def __len__(self):
        """Returns the size of the group."""
        return len(self.children)

    def __str__(self):  # pragma: no cover
        return "group([%s])" % ", ".join(str(c) for c in self.children)

    @property
    def latest_receipt(self):
        """The receipt for the most recent run, if there is one."""
        return self.receipts[-1] if self.receipts else None

    @property
    def receipt(self):
        """An alias for :attr:`latest_receipt`."""
        return self.latest_receipt

    def add_completion_callback(self, message):
        """Adds a completion callback to run once every job in this
        group has completed successfully.  Each group may have multiple completion
        callbacks.

        Important:
          If any job in the group does not complete successfully,
          the completion callback will not be run.

        Warning:
          This functionality is dependent upon the optional |GroupCallbacks|
          middleware.  If that's not set up correctly, then calling
          run after adding a callback will raise a RuntimeError.

        Parameters:
          message(Message)
        """
        self.completion_callbacks.append(message.asdict())

    def add_completion_callback_with_receipt(self, message):
        """Add a completion callback that receives this run's receipt.

        The callback actor may declare a ``receipt`` parameter; it is
        then called with the :class:`GroupReceipt` for the run.  The
        receipt is also available as the ``group_receipt`` message
        option on the callback message.
        """
        self.add_completion_callback(message)

    def get_receipt(self, run=-1):
        """Return a run's receipt.

        Parameters:
          run(int|str): An index into this process's run history, or a
            run id.  Defaults to the latest run.
        """
        if isinstance(run, str):
            for receipt in self.receipts:
                if receipt.run_id == run:
                    return receipt
            return None

        if not self.receipts:
            return None
        return self.receipts[run]

    @property
    def completed_positions(self):
        """The completed positions of the most recent run."""
        if self.receipts:
            return self.latest_receipt.completed_positions
        return []

    @property
    def completed_indices(self):
        """An alias for :attr:`completed_positions`."""
        return self.completed_positions

    @property
    def pending_positions(self):
        """The pending positions of the most recent run."""
        if self.receipts:
            return self.latest_receipt.pending_positions
        return list(range(len(self.children)))

    def get_completed_positions(self):
        """Return the completed positions of the most recent run."""
        return self.completed_positions

    def get_result(self, position=0, *, receipt=None, block=False, timeout=None):
        """Get a run's result by original position.

        Parameters:
          receipt(GroupReceipt): The run to query.  Defaults to the
            latest run.  When there has been no run yet, falls back to
            the group's original children.
        """
        receipt = receipt or self.latest_receipt
        if receipt is None:
            return self.children[position].get_result(block=block, timeout=timeout)
        return receipt.get_result(position, block=block, timeout=timeout)

    def get_results_for(self, receipt, *, block=False, timeout=None, skip_pending=False):
        """Yield a run's results in original group order.

        With ``skip_pending=True``, pending positions are omitted so the
        completed positions that follow them can still be read.
        """
        return receipt.get_results(block=block, timeout=timeout, skip_pending=skip_pending)

    @property
    def run_count(self):
        """The number of times this group has been run."""
        return len(self.receipts)

    @property
    def completed(self):
        """Returns True when all the jobs in the group have been
        completed.  Actors that don't store results are not counted,
        meaning this may be inaccurate if all or some of your actors
        don't store results.

        Raises:
          RuntimeError: If your broker doesn't have a result backend
            set up.
        """
        return self.completed_count == len(self)

    @property
    def completed_count(self):
        """Returns the total number of jobs that have been completed.

        When this group has been run with completion callbacks, this
        reports the count for the most recent run.

        Actors that don't store results are not counted, meaning this
        may be inaccurate if all or some of your actors don't store
        results.

        Raises:
          RuntimeError: If your broker doesn't have a result backend
            set up.

        Returns:
          int: The total number of results.
        """
        if self.receipts:
            return self.latest_receipt.completed_count

        count = 0
        for child in self.children:
            try:
                if isinstance(child, group):
                    child.get_results()
                else:
                    child.get_result()
                count += 1
            except ResultMissing:
                pass

        return count

    def run(self, *, delay=None):
        """Run the actors in this group.

        Parameters:
          delay(int): The minimum amount of time, in milliseconds,
            each message in the group should be delayed by.

        Receipts are only created for groups that have completion
        callbacks, because those are the runs whose identity must be
        tracked across separate enqueues and callbacks.  Groups without
        callbacks keep their original, stateless behaviour.

        Returns:
          GroupReceipt when the group has completion callbacks, else
          this same group.
        """
        children = self.children
        receipt = None

        if self.completion_callbacks:
            from .middleware.group_callbacks import GroupCallbacks

            for middleware in self.broker.middleware:
                if isinstance(middleware, GroupCallbacks):
                    rate_limiter_backend = middleware.rate_limiter_backend
                    barrier_ttl = middleware.barrier_ttl
                    break
            else:
                raise RuntimeError(
                    "GroupCallbacks middleware not found! Did you forget "
                    "to set it up? It is required if you want to use "
                    "group callbacks."
                )

            # Generate a new completion uuid on every run so that if a
            # group is re-run, the barriers are all separate.
            # Re-using a barrier's name is an unsafe operation.
            completion_uuid = str(uuid4())
            completion_barrier = Barrier(rate_limiter_backend, completion_uuid, ttl=barrier_ttl)
            completion_barrier.create(len(self.children))

            children = []
            for position, child in enumerate(self.children):
                if isinstance(child, group):
                    raise NotImplementedError

                elif isinstance(child, pipeline):
                    pipeline_length = len(child.messages)
                    pipeline_children = []
                    for step, message in enumerate(child.messages):
                        step_options = None
                        if step == pipeline_length - 1:
                            step_options = {
                                "group_completion_uuid": completion_uuid,
                                "group_completion_callbacks": self.completion_callbacks,
                            }
                        pipeline_children.append(
                            self._rebind_message(
                                message,
                                completion_uuid,
                                position,
                                step,
                                pipeline_length,
                                options=step_options,
                            )
                        )

                    children.append(pipeline(pipeline_children, broker=child.broker))

                else:
                    children.append(
                        self._rebind_message(
                            child,
                            completion_uuid,
                            position,
                            0,
                            1,
                            options={
                                "group_completion_uuid": completion_uuid,
                                "group_completion_callbacks": self.completion_callbacks,
                            },
                        )
                    )

            receipt = GroupReceipt(
                completion_uuid,
                [message_descriptor(self._final_message(child)) for child in children],
                broker=self.broker,
                group=self,
                position_messages=[
                    [message_descriptor(message) for message in self._child_messages(child)] for child in children
                ],
            )
            for child in children:
                self._attach_receipt(child, receipt)

        for child in children:
            if isinstance(child, (group, pipeline)):
                child.run(delay=delay)
            else:
                self.broker.enqueue(child, delay=delay)

        if receipt is not None:
            self.receipts.append(receipt)
            return receipt

        return self

    @staticmethod
    def _rebind_message(message, run_id, position, step, length, *, options=None):
        """Clone a message for a new run with a fresh message id.

        Results are keyed by message id, so every run (and every
        redelivery that is supposed to be independent of earlier runs)
        must use its own id.  The pipeline target, if any, is replaced
        by the caller when constructing the new pipeline.
        """
        from .message import generate_unique_id

        extra_options = dict(options or {})
        extra_options.update(
            {
                "group_run_id": run_id,
                "group_run_position": position,
                "group_run_step": step,
                "group_run_length": length,
            }
        )
        copied = message.copy(message_id=generate_unique_id(), options=extra_options)
        pipe_target = copied.options.get("pipe_target")
        if pipe_target is not None:
            target_options = dict(pipe_target.get("options") or {})
            target_options.update(
                {
                    "group_run_id": run_id,
                    "group_run_position": position,
                    "group_run_step": step + 1,
                    "group_run_length": length,
                }
            )
            copied = copied.copy(
                options={
                    "pipe_target": {
                        **pipe_target,
                        "message_id": generate_unique_id(),
                        "options": target_options,
                    }
                }
            )
        return copied

    @staticmethod
    def _child_messages(child):
        if isinstance(child, pipeline):
            return child.messages
        return [child]

    @classmethod
    def _final_message(cls, child):
        if isinstance(child, pipeline):
            return child.messages[-1]
        return child

    def _attach_receipt(self, child, receipt):
        messages = child.messages if isinstance(child, pipeline) else [child]
        receipt_data = receipt.asdict()
        for message in messages:
            message.options["group_run_receipt"] = receipt_data
            pipe_target = message.options.get("pipe_target")
            if pipe_target is not None:
                pipe_target.setdefault("options", {})["group_run_receipt"] = receipt_data

    def get_results(self, *, block=False, timeout=None, skip_pending=False):
        """Get the results of each job in the group.

        Parameters:
          block(bool): Whether or not to block until the results are stored.
          timeout(int): The maximum amount of time, in milliseconds,
            to wait for results when block is True.  Defaults to 10
            seconds.
          skip_pending(bool): When True, pending positions of a tracked
            run are omitted instead of raising.

        Raises:
          ResultMissing: When block is False and the results aren't set.
          ResultTimeout: When waiting for results times out.

        Returns:
          A result generator.
        """
        if self.receipts:
            yield from self.latest_receipt.get_results(
                block=block,
                timeout=timeout,
                skip_pending=skip_pending,
            )
            return

        deadline = None
        if timeout:
            deadline = time.monotonic() + timeout / 1000

        for child in self.children:
            if deadline:
                timeout = max(0, int((deadline - time.monotonic()) * 1000))

            if isinstance(child, group):
                yield list(child.get_results(block=block, timeout=timeout))
            elif isinstance(child, pipeline):
                yield child.get_result(block=block, timeout=timeout)
            else:
                backend = self.broker.get_results_backend()
                yield child.get_result(backend=backend, block=block, timeout=timeout)

    def wait(self, *, timeout=None):
        """Block until all the jobs in the group have finished or
        until the timeout expires.

        For groups whose runs are tracked, this waits on the most recent
        receipt.

        Parameters:
          timeout(int): The maximum amount of time, in ms, to wait.
            Defaults to 10 seconds.

        Raises:
          ResultTimeout: When waiting times out.
        """
        for _ in self.get_results(block=True, timeout=timeout):  # pragma: no cover
            pass
