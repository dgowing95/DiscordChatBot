"""Puts the repository root on sys.path, so the tests import the service as
the one package it is, `dashboard.X`, and core's modules as `classes.X`
(pyproject.toml's pythonpath).

APPENDED, for the reason diffusionservice/tests/conftest.py gives: nothing
at the root may come before core's modules.
"""
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
