# SPDX-License-Identifier: Apache-2.0
"""What stays usable of a session whose runtime is gone."""

from diavlos.session.job import Job, JobHost, find_job, find_jobs


class EndedSession:
    """The jobs of a session that no longer runs but wasn't released.

    A job can outlive the shell that started it, and its files stay on the session host until the
    session is released. `Diavlos.get_ended_session()` returns this object. It runs no commands and
    starts no jobs.

    Attributes:
        handle_id: The unique handle identifier of the session.
    """

    def __init__(self, handle_id: str, job_host: JobHost) -> None:
        """Give access to what is left of one session.

        Args:
            handle_id: The unique handle identifier of the session.
            job_host: The access to its jobs.
        """
        self.handle_id = handle_id
        self._job_host = job_host

    async def get_job(self, job_id: str) -> Job | None:
        """Find a job of the session.

        Args:
            job_id: The ID of the job.

        Returns:
            The job, or `None` if there is no such job or its files are gone.

        Raises:
            ValueError: If the ID isn't valid.
            TransportError: If the session host can't be reached.
        """
        return await find_job(self._job_host, job_id)

    async def list_jobs(self) -> list[Job]:
        """Return the jobs of the session, oldest first.

        Returns:
            The jobs whose files still exist.

        Raises:
            TransportError: If the session host can't be reached.
        """
        return await find_jobs(self._job_host)
