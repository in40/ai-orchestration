"""Collection policy for this package's tests.

`test_async_tasks.py` is a manual script inherited from the original skeleton,
not a unit test: it drives a live vibe-coding server on :3030 and ends in
`asyncio.run(main())`. Collected by pytest it fails outright ("async functions
are not natively supported") on a runner without an asyncio plugin, and would
block on a connection to a server that is not there. It is ignored here the same
way the repository-root pytest.ini scopes the legacy script-style tests out of
the platform run, so `pytest tests` in this package is green and hermetic.

Run it by hand when a server is actually up:
    python tests/test_async_tasks.py
"""
collect_ignore = ["test_async_tasks.py"]
