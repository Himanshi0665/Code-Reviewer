"""`python -m reviewer ...` (D12). Section 8 change, approved in 4.5.

Ctrl+C while the imports are still loading (they take a few seconds on a cold start) gives the same short line
as Ctrl+C during a review, not a long traceback (4.6, found by a real Ctrl+C test).
"""

import sys

try:
    from reviewer.cli import INTERRUPTED, INTERRUPTED_EXIT_CODE, main
except KeyboardInterrupt:
    print("Interrupted: review stopped.", file=sys.stderr)
    sys.exit(130)

try:
    sys.exit(main())
except KeyboardInterrupt:  # e.g. before the review starts; main() handles it during the review
    print(INTERRUPTED, file=sys.stderr)
    sys.exit(INTERRUPTED_EXIT_CODE)
