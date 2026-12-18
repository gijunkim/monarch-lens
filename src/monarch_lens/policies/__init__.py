"""Bounded, non-following reads of optional private JSON policies."""

import json
import os
import stat
from contextlib import ExitStack
from pathlib import Path

from monarch_lens.analytics.repository import AnalyticsDataError
from monarch_lens.policies.models import Policy

MAX_POLICY_BYTES = 65536


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate field.")
    return result


def load_policy[T: Policy](path: Path, model: type[T]) -> T | None:
    try:
        # Bind each component before descending. Never reopen a checked path by name.
        with ExitStack() as stack:
            parent = None
            for part in path.parent.parts:
                if part == "..":
                    raise ValueError
                parent = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                stack.callback(os.close, parent)
            info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_size > MAX_POLICY_BYTES
            ):
                raise ValueError
            descriptor = os.open(
                path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent
            )
            with os.fdopen(descriptor, "rb") as stream:
                opened = os.fstat(stream.fileno())
                if not os.path.samestat(info, opened) or opened.st_nlink != 1:
                    raise ValueError
                raw = stream.read(MAX_POLICY_BYTES + 1)
        if len(raw) > MAX_POLICY_BYTES:
            raise ValueError
        json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        return model.model_validate_json(raw)
    except FileNotFoundError:
        return None
    except (ValueError, OSError, RecursionError, OverflowError):
        raise AnalyticsDataError("Unsafe or invalid local policy.") from None
