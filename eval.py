"""Run the GreenLight evaluation. See greenlight/evaluation.py for the method.

  python eval.py                      every case, 3 runs each, GreenLight and the baseline
  python eval.py --runs 1 --cases case_03,case_15a
  python eval.py --help
"""

import sys

from greenlight.evaluation import main

if __name__ == "__main__":
    sys.exit(main())
