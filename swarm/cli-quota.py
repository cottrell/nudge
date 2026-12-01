#!/usr/bin/env python3
"""Compatibility shim for `python3 swarm/cli-quota.py`; prefer `aiswarm-quota`."""
from cli_quota import main

if __name__ == "__main__":
    main()
