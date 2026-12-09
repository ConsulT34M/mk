"""Opt-in switches for the training scenarios."""
import os


def enabled(name):
    return os.getenv(name) == "1"
