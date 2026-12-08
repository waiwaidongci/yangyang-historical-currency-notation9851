"""Wire publication, operator review and online evidence retrieval."""
from . import completion, decisions, journal, postings, semantics, withdrawals


def configure(db):
    journal.setup(db)
    postings.setup(db)
    withdrawals.setup(db)
    decisions.setup(db)
    completion.setup(db)


def publish(db, data):
    return journal.activate(db, data, postings.materialize)


def restore(db, data):
    return journal.activate(db, data, postings.materialize, restore=True)


ACTIONS = {
    'stage-ledger-table': journal.stage,
    'activate-ledger-table': publish,
    'restore-ledger-table': restore,
    'interpret-ledger-notation': decisions.live_search,
    'capture-ledger-reading': decisions.capture,
    'reconcile-ledger-folio': semantics.reconcile_pages,
    'show-source-rejections': journal.rejection_report,
    'publication-history': journal.history,
    'browse-publication': postings.records,
    'compare-publications': postings.difference,
    'list-search-keys': postings.key_inventory,
    'flag-evidence': withdrawals.flag,
    'clear-evidence': withdrawals.clear,
    'list-withdrawals': withdrawals.changes,
    'replay-observation': decisions.replay,
    'review-observation': decisions.review,
    'observation-timeline': decisions.timeline,
    'observation-review-queue': decisions.review_queue,
    'preview-withdrawal-impact': withdrawals.impact,
    'explain-retrieval': postings.explain_retrieval,
    # 补字建议：上下文相关的残缩记符号补全（canonical entry plus name aliases）
    'suggest-ledger-completion': completion.suggest,
    'suggest-notation-completion': completion.suggest,
    'suggest-mark-completion': completion.suggest,
    'suggest-symbol-completion': completion.suggest,
    'suggest-notation-marks': completion.suggest,
    'complete-ledger-notation': completion.suggest,
    'interpret-ledger-completion': completion.suggest,
    'suggest-completion': completion.suggest,
    'recheck-ledger-completion': completion.recheck,
    'recheck-completion': completion.recheck,
    'replay-completion': completion.recheck,
    'list-completion-cases': completion.list_cases,
    'list-suggestion-cases': completion.list_cases,
}

REPLAY_ACTIONS = set()
