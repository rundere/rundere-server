"""What was posted, for a route that is `def`.

Form routes run in a worker thread, since their database work blocks (YONDER-178).
Only async code can read a request's body, so it is read as a dependency:

    def save(request: Request, form: FormData = Depends(form_data), …)

tests/test_pool_offloop.py holds every route to it.
"""
from __future__ import annotations

from fastapi import Request
from starlette.datastructures import FormData


async def form_data(request: Request) -> FormData:
    return await request.form()


async def raw_body(request: Request) -> bytes:
    return await request.body()
