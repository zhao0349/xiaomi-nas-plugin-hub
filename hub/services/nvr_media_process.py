"""Resource limits for short-lived workers reading archived recordings on Linux."""

import os
import sys


def limited_command(command):
    if os.name != "posix":
        return command
    return [sys.executable, "-I", "-B", os.path.abspath(__file__), *command]


if __name__ == "__main__":
    # Set limits in the new process. preexec_fn is unsafe in the threaded HTTP service.
    import resource

    for kind, ceiling in ((resource.RLIMIT_AS, 384 << 20), (resource.RLIMIT_FSIZE, 128 << 20),
                          (resource.RLIMIT_CPU, 60), (resource.RLIMIT_CORE, 0)):
        soft, hard = resource.getrlimit(kind)
        cap = min(v for v in (soft, hard, ceiling) if v != resource.RLIM_INFINITY)
        resource.setrlimit(kind, (cap, cap))
    os.nice(8)
    os.sched_setaffinity(0, {min(os.sched_getaffinity(0))})
    os.execv(sys.argv[1], sys.argv[1:])
