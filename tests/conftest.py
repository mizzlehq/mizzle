import sys

from hypothesis import settings

# t-string tests use 3.14-only syntax; older interpreters cannot even parse them.
collect_ignore_glob = [] if sys.version_info >= (3, 14) else ["*_py314.py"]

# Hypothesis repeats the same examples on every CI run. New ones each time keep looking for
# bugs; a failure prints the @reproduce_failure line that repeats it.
settings.register_profile("mizzle", settings(), derandomize=False, print_blob=True)
settings.load_profile("mizzle")
