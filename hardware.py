"""
Thin root forwarder for core.hardware.
"""
from core.hardware import *

if __name__ == "__main__":
    prof = probe_hardware()
    print_hardware_banner(prof)
    print("\nFull Profile JSON:")
    import json
    print(json.dumps(prof, indent=2))
