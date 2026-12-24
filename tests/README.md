# Tests

Every script builds a throwaway MySQL database, runs the app against it, and
deletes it at the end. Your real data is never touched.

Run from the project folder, with the virtual environment active:

    set PYTHONPATH=%CD%
    python tests\e2e_test.py . tests        (273 checks: every role, every page)
    python tests\sms_test.py . tests        (11 checks: SMS delivery settings)
    python tests\event_run.py . tests       (42 steps: event party journey on a real server)

All three should end with no failures.
