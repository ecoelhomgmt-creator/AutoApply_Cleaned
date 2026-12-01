"""ATS form readers. `read(url)` returns a FormSchema or raises Closed /
Unsupported - the same two outcomes AIApply surfaces as `expired` and
`ats_not_supported`."""
from . import ashby, greenhouse, lever, oracle, rippling, workday
from .base import Closed, Field, FormSchema, Option, Unsupported, detect

READERS = {"greenhouse": greenhouse.fetch, "ashby": ashby.fetch, "lever": lever.fetch,
           "workday": workday.fetch, "rippling": rippling.fetch,
           "oracle": oracle.fetch}
SUPPORTED = tuple(READERS)


def read(url: str, **kw) -> FormSchema:
    ats = detect(url)
    fn = READERS.get(ats)
    if fn is None:
        raise Unsupported(f"{ats} is not supported yet")
    return fn(url, **kw)
