# Acceptance — Job history

- [x] Unsigned or altered queries fail. Pagination preserves event order and excludes other jobs.
- [x] Timelines survive closing and reopening SQLite and disappear with the parent job.
- [x] Retried completion attempts preserve their actual status and correlation IDs.
- [x] History shows a failed job and successful failure acknowledgement separately.
- [x] Concurrent jobs keep separate histories in both stores.
- [ ] Verify signed reads from the deployed backend and size the database for expected retention.
