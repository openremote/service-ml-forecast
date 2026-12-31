# Copyright 2026, OpenRemote Inc.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Cross-process advisory locks for callers sharing a local model directory."""

import os
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from service_ml_forecast.common.exceptions import ResourceValidationError
from service_ml_forecast.config import DIRS

_HELD_PUBLICATION_LOCKS: ContextVar[frozenset[tuple[int, int, str]]] = ContextVar(
    "held_publication_locks", default=frozenset()
)


@contextmanager
def model_operation_lock(model_id: object, operation: str, *, wait_seconds: float = 0) -> Iterator[None]:
    """Release OS locks after exceptions or process death; keep stable lock files."""
    path = DIRS.ML_MODELS_DATA_DIR / f".model-{model_id}.{operation}.lock"
    identity = (os.getpid(), threading.get_ident(), str(path.resolve()))
    held = _HELD_PUBLICATION_LOCKS.get()
    if operation == "publish" and identity in held:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        if sys.platform == "win32":
            import msvcrt

            if path.stat().st_size == 0:
                stream.write(b"\0")
                stream.flush()

            def acquire() -> None:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)

            def release() -> None:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            def acquire() -> None:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

            def release() -> None:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)

        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                acquire()
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise ResourceValidationError(f"Model {model_id} {operation} is already in progress") from exc
                time.sleep(min(0.02, max(0, deadline - time.monotonic())))
        token = _HELD_PUBLICATION_LOCKS.set(held | {identity}) if operation == "publish" else None
        try:
            yield
        finally:
            if token is not None:
                _HELD_PUBLICATION_LOCKS.reset(token)
            release()
