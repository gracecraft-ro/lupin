from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
OMP_OUTPUT = '{"scores": [{"id": "gpt-6-luna", "score": 50.0}]}'


