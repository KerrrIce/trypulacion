"""Graphify plugin implementation."""
from importlib import import_module

from . import adapter, graph, query


def __getattr__(name):
    if name == "helper":
        return import_module(__name__ + ".helper")
    raise AttributeError(name)
