# pulse

- `pulse.yml` posts one short message to the team room. It runs on demand: Actions -> pulse -> Run workflow.
- The room code lives in the repository secret `ROOM_CODE`. Without it the job exits quietly and posts nothing.
- The 15-minute `schedule` is commented out on purpose: it was only there to prove the cron runs, and a heartbeat every 15 minutes is noise in the room.
- Goal of this repo: the four team alerts — main moved, a desk idle for more than 30 minutes, a new red test on main, and how many blockers remain of 8.
- Nothing else belongs here: no product code, no internal file names.
