"""
cacophony-processing - this is a server side component that runs alongside
the Cacophony Project API, performing post-upload processing tasks.
Copyright (C) 2019, The Cacophony Project

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU General Public License for more details.

You should have received a copy of the GNU General Public License
along with this program. If not, see <http://www.gnu.org/licenses/>.
"""

import logging
from multiprocessing import Queue
from logging.handlers import QueueListener, QueueHandler

_queue = None
_listener = None
_queue_handler = None


def init_master():
    global _queue, _listener, _queue_handler
    # idempotent so repeated calls (e.g. in tests) don't stack handlers/threads
    if _listener is not None:
        return _queue

    q = Queue()

    handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter("%(process)d %(name)s %(levelname)s: %(message)s")
    )
    handler.setLevel(logging.INFO)

    _queue_handler = QueueHandler(q)
    master_logger().addHandler(_queue_handler)

    ql = QueueListener(q, handler, respect_handler_level=True)
    ql.start()

    # seems to stop pytest logging, but otherwise lines are repeated twice
    # need to check this
    logging.getLogger().handlers = []
    logging.getLogger("botocore").setLevel(logging.ERROR)

    _queue = q
    _listener = ql
    return q


def stop_master():
    """Flush and stop the log listener thread started by init_master"""
    global _queue, _listener, _queue_handler
    if _listener is None:
        return
    master_logger().removeHandler(_queue_handler)
    _listener.stop()
    _queue.close()
    _queue.join_thread()
    _queue = None
    _listener = None
    _queue_handler = None


def init_worker(q):
    logger = logging.getLogger()
    logger.setLevel(logging.INFO)
    logger.addHandler(QueueHandler(q))
    return logger


def master_logger():
    logger = logging.getLogger("master")
    logger.setLevel(logging.INFO)
    return logger


def worker_logger(name, recording_id):
    logger = logging.getLogger("worker").getChild(f"{name}[{recording_id}]")
    logger.setLevel(logging.INFO)
    logger.info("Starting")
    return logger
