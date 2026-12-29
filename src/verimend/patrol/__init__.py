"""The resident patrol (T-verimend-simple-llm-patrol, rev 12 in msg-1214, endorsed in Einstein round 31).

Off: :data:`ENABLED` is False and nothing in these PRs turns it on
(tests/test_patrol_a.py::test_the_patrol_is_off). This switch never decides whether a selection
call is allowed; :func:`verimend.selection.run.run_selection_batch` alone owns that (rev 12 Obj-30-3).
"""

ENABLED = False
