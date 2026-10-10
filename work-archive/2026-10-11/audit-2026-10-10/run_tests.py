"""Run normal discovery; resolve FFmpeg despite tests clearing PATH on Windows."""
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

root = Path(__file__).resolve().parents[1]
source = root / 'gigaam-integration' / 'tgbot'
os.chdir(source)
sys.path.insert(0, str(source))
ffmpeg = str(root / '.audit-venv' / 'Scripts' / 'ffmpeg.exe')
original_run = subprocess.run

def run(args, *rest, **kwargs):
    if isinstance(args, (list, tuple)) and args and args[0] == 'ffmpeg':
        args = [ffmpeg, *args[1:]]
    return original_run(args, *rest, **kwargs)

subprocess.run = run
result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.discover(str(source), pattern='test_*.py'))
sys.exit(0 if result.wasSuccessful() else 1)
