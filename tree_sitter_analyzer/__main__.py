#!/usr/bin/env python3
"""
Tree-sitter Analyzer package main entry point

This file allows the package to be executed with `python -m tree_sitter_analyzer`.
"""

from .resident.client import main

if __name__ == "__main__":
    main()
