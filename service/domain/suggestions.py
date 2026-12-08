"""Alias module for the mark-completion suggestion entry.

The implementation lives in :mod:`service.domain.completion`; this module
re-exports its public entry points so callers and tests can import the feature
under either name.
"""
from .completion import (
    analyze_notation,
    build_suggestion,
    collect,
    complete_notation,
    list_cases,
    normalize_request,
    recheck,
    recheck_suggestion,
    select,
    setup,
    suggest,
    suggest_completion,
    suggest_symbol_completion,
    wants_completion,
)

__all__ = [
    'analyze_notation', 'build_suggestion', 'collect', 'complete_notation',
    'list_cases', 'normalize_request', 'recheck', 'recheck_suggestion',
    'select', 'setup', 'suggest', 'suggest_completion',
    'suggest_symbol_completion', 'wants_completion',
]
