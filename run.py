"""Development entry point: python run.py"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app import create_app  # noqa: E402

if __name__ == "__main__":
    create_app().run(host="0.0.0.0", port=8000, debug=False)
