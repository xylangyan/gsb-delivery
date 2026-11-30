Add :meth:`SoftReadWriteLock.try_upgrade_to_write <filelock.SoftReadWriteLock.try_upgrade_to_write>` and the matching
``AsyncSoftReadWriteLock`` coroutine to promote a held read lock to the write lock in one generation-log update, without
first releasing the read. A blocked attempt returns ``False`` (or keeps retrying when blocking) while the read window and
the generation it was reading stay held, so a reconciliation can retry against the same snapshot.
