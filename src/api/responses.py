from uuid import UUID

from fastapi import Request, Response

from contracts.models import Accepted


def accepted(request: Request, response: Response, job_id: UUID) -> Accepted:
    response.headers["Location"] = request.url_for("get_job", job_id=job_id).path
    return Accepted(job_id=job_id)
