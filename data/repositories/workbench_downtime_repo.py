"""Raw downtime facts with permanent dashboard identities."""

from .base_repo import BaseRepository


class WorkbenchDowntimeRepository(BaseRepository):
    def rows(self, machine_id):
        return self.fetchall(
            """SELECT d.*, d.downtime_ref AS ref FROM MachineDowntimes d
            WHERE d.machine_id=? ORDER BY d.start_us, d.end_us, d.id""",
            (machine_id,),
        )
