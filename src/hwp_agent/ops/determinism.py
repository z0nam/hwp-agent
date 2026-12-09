"""같은 입력이면 같은 바이트: ``write``/``build`` 의 ``--seed``·``--now`` (#141).

hwp-agent 출력에는 실행마다 달라지는 값이 있다 — 문단·개체·필드 id(python-hwpx 와
hwp-agent 양쪽에서 난수로 만든다), 문서 정보의 수정 시각, 덮어쓰기 가드 지문의
``written_at``, ZIP 항목 시각. :func:`deterministic` 안에서는 이 값들이 *seed*·*now*
에서만 나와, 같은 입력을 두 번 돌리면 결과 파일이 바이트 단위로 같다::

    with deterministic(seed=7, now=datetime(2026, 1, 1, tzinfo=timezone.utc)):
        fill_from_markdown(...)

- *seed* 는 hwp-agent 가 만드는 id(하이퍼링크 필드·그림·문단 id)를 ``random.Random(seed)``
  에서 뽑고, 문서를 열 때마다 그 난수열에서 python-hwpx ``HwpxDocument.open(seed=…)`` 의
  seed 를 하나씩 꺼내 준다. 같은 seed 로 여러 번 열어도 id 가 겹치지 않게 하려는 것이다.
- *now* 는 시각 대신 쓰인다(python-hwpx ``now=``, content.hpf 수정 시각, 지문의
  ``written_at``, ZIP 항목 시각). 시간대가 없으면 이 컴퓨터의 현지 시각으로 본다.

둘 다 주지 않으면(기본) 지금까지와 똑같이 난수·현재 시각을 쓴다. 상태는 ``ContextVar`` 에
있어 블록을 벗어나면 원래대로 돌아간다.
"""

from __future__ import annotations

import itertools
import random
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


class _Determinism:
    __slots__ = ("seed", "now", "rng", "field_ids")

    def __init__(self, seed: int | None, now: datetime | None) -> None:
        if seed is not None and (isinstance(seed, bool) or not isinstance(seed, int)):
            raise TypeError(f"seed must be an int, not {type(seed).__name__}")
        if now is not None and now.tzinfo is None:
            now = now.astimezone()  # naive = this machine's local time
        self.seed = seed
        self.now = now
        self.rng = random.Random(seed) if seed is not None else None
        self.field_ids: Iterator[int] | None = None


_STATE: ContextVar[_Determinism | None] = ContextVar("hwp_agent_determinism", default=None)


@contextmanager
def deterministic(seed: int | None = None, now: datetime | None = None) -> Iterator[None]:
    """Inside the block, ids come from *seed* and timestamps are *now* (see module doc)."""
    if seed is None and now is None:
        yield
        return
    token = _STATE.set(_Determinism(seed, now))
    try:
        yield
    finally:
        _STATE.reset(token)


def parse_now(value: str) -> datetime:
    """``--now`` 값(ISO 8601, 예: ``2026-01-01T09:00:00+09:00``·``2026-01-01``)을 datetime 으로."""
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return datetime.fromisoformat(text)


def randint(a: int, b: int) -> int:
    """``random.randint`` — from the seed when one is active."""
    st = _STATE.get()
    if st is not None and st.rng is not None:
        return st.rng.randint(a, b)
    return random.randint(a, b)


def next_field_id(default: Iterator[int]) -> int:
    """The next hyperlink-field id: *default* (the module's random-start counter) unless a
    seed is active, which gets its own counter starting at a seeded value."""
    st = _STATE.get()
    if st is None or st.rng is None:
        return next(default)
    if st.field_ids is None:
        st.field_ids = itertools.count(st.rng.randint(1_000_000_000, 1_900_000_000))
    return next(st.field_ids)


def utc_now() -> datetime:
    """Now in UTC, or the active *now*."""
    st = _STATE.get()
    if st is not None and st.now is not None:
        return st.now.astimezone(UTC)
    return datetime.now(UTC)


def local_now() -> datetime:
    """Now as a naive local time (``datetime.now()``), or the active *now* as its own wall
    time — not shifted to this machine's zone, so the same ``--now`` gives the same text
    everywhere."""
    st = _STATE.get()
    if st is not None and st.now is not None:
        return st.now.replace(tzinfo=None)
    return datetime.now()


def zip_date_time() -> tuple[int, int, int, int, int, int] | None:
    """The ZIP entry time to write while *now* is active (``None``: let ``zipfile`` use
    the clock, as before). ZIP cannot hold dates before 1980."""
    st = _STATE.get()
    if st is None or st.now is None:
        return None
    t = local_now()
    if t.year < 1980:
        return (1980, 1, 1, 0, 0, 0)
    return (t.year, t.month, t.day, t.hour, t.minute, t.second)


def open_kwargs() -> dict[str, Any]:
    """``seed=``/``now=`` for one ``HwpxDocument.open`` while active (else ``{}``).

    Each open draws a fresh seed from the active sequence, so a pipeline that opens the
    file several times does not hand out the same id run twice.
    """
    st = _STATE.get()
    if st is None:
        return {}
    kw: dict[str, Any] = {}
    if st.rng is not None:
        kw["seed"] = st.rng.getrandbits(31)
    if st.now is not None:
        kw["now"] = st.now
    return kw


def open_document(source: str | Path | Any):
    """``HwpxDocument.open(source)`` with the active seed/now (see :func:`open_kwargs`)."""
    from hwpx.document import HwpxDocument

    if isinstance(source, Path):
        source = str(source)
    return HwpxDocument.open(source, **open_kwargs())
