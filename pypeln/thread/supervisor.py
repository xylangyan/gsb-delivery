import multiprocessing
import threading
import time
import typing as tp
from dataclasses import dataclass

from pypeln import utils as pypeln_utils

from .close_receipt import CloseReason
from .queue import IterableQueue
from .worker import Worker


@dataclass
class Supervisor:
    workers: tp.List[Worker]
    main_queue: IterableQueue
    done: bool = False

    def __call__(self):
        try:
            workers = [worker for worker in self.workers if worker.timeout > 0]

            if not workers:
                return

            while not self.done:
                for worker in workers:
                    if worker.did_timeout():
                        worker.stop(reason=CloseReason.TIMEOUT)
                        worker.start()

                time.sleep(0.01)

        except BaseException as e:
            self.main_queue.raise_exception(e)

    def __enter__(self):
        self.start()

    def __exit__(self, exc_type, exc_value, traceback):
        self.done = True

        if exc_type is None:
            reason = CloseReason.COMPLETED
        elif issubclass(exc_type, GeneratorExit) or issubclass(
            exc_type, pypeln_utils.StopThreadException
        ):
            # The consumer broke the iteration or closed the generator early.
            reason = CloseReason.CONSUMER_CLOSED
        else:
            # Shutdown was triggered by a propagated error (e.g. a bad station).
            reason = CloseReason.STOPPED

        for worker in self.workers:
            worker.stop(reason=reason)

        while any(worker.process.is_alive() for worker in self.workers):
            time.sleep(pypeln_utils.TIMEOUT)

    def start(self):
        for worker in self.workers:
            worker.start()

        t = threading.Thread(target=self)
        t.daemon = True
        t.start()
