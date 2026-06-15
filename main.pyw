"""Windowed launcher for PyInstaller (.pyw = no console). Delegates to rgbctl.main."""
import sys

from rgbctl.main import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
