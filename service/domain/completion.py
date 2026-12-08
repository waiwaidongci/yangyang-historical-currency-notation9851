"""Context-aware mark completion for damaged ledger notation.

The classic ``list-search-keys`` entry ranks every ``region/mark`` key by global
record count, which is poor help when one mark of a truncated shorthand is
illegible.  This module adds a *补字建议* entry that:

* reads candidates only from the pinned publication version's published tables
  that are valid for the query year and are not under a hard (``block``)
  withdrawal;
* keeps the primary symbol and the single alternative inside one region and one
  publication version;
* weighs the archive group's evidence (same-ledger high frequency) against the
  accounting group's evidence (a unique conversion ratio) and arbitrates from
  the observed evidence instead of fixing a group order;
* persists each suggested case so retries add no row and re-check the original
  basis; a failed recheck keeps serving the stored old version.
"""
from dataclasses import dataclass
import json
import re
import time
import unicodedata

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import journal, semantics, withdrawals

PLACEHOLDER_RE = re.compile(r'[?？*＊…_#·~～]')
LOOSE_COMPONENT = re.compile(r'^\s*([0-9]{1,8}(?:/[0-9]{1,6})?)\s+(\S+)\s*$')


def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS suggestion_case(
        case_id TEXT PRIMARY KEY,
        request TEXT NOT NULL,
        basis_version INTEGER NOT NULL,
        basis_incidents INTEGER NOT NULL,
        basis_digest TEXT NOT NULL,
        response TEXT NOT NULL,
        primary_mark TEXT,
        alternative_mark TEXT,
        status TEXT NOT NULL,
        recheck_status TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        checked_at TEXT
    ) WITHOUT ROWID''')


# ---------------------------------------------------------------------------
# Request normalization and damaged-notation inspection
# ---------------------------------------------------------------------------

def normalize_fragment(value):
    """Normalize the visible prefix of an illegible mark.

    Full marks are alphabetic (``semantics.mark``); a fragment is only the
    legible leading part, so wildcard/placeholder characters are stripped and
    SQLite LIKE metacharacters are escaped by the caller via ``like_escape``.
    """
    if value is None:
        return ''
    if not isinstance(value, str):
        raise ValueError('fragment must be a string')
    token = unicodedata.normalize('NFKC', value).casefold().strip().rstrip('.')
    if len(token) > 12 or any(not ch.isprintable() for ch in token):
        raise ValueError('fragment must contain up to 12 printable characters')
    token = PLACEHOLDER_RE.sub('', token)
    return token


def like_prefix(fragment):
    escaped = fragment.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
    return escaped + '%'


def analyze_notation(notation):
    """Describe a notation line that may contain one damaged mark.

    Returns ``None`` when the line is a fully parseable expression.  Otherwise
    returns the loose components, the damaged position and its visible prefix.
    """
    if not isinstance(notation, str):
        return None
    try:
        semantics.parse(notation)
        return None
    except ValueError:
        pass
    value = unicodedata.normalize('NFKC', notation).casefold()
    known, damaged = [], None
    for position, raw_component in enumerate(re.split(r'[+＋]', value)):
        component = raw_component.strip()
        if not component:
            continue
        match = LOOSE_COMPONENT.match(component)
        if not match:
            damaged = damaged or {'position': position, 'raw': component, 'prefix': '',
                                 'placeholder': True}
            continue
        quantity, mark_part = match.groups()
        if PLACEHOLDER_RE.search(mark_part) or not _looks_like_mark(mark_part):
            prefix = normalize_fragment(mark_part)
            damaged = damaged or {'position': position, 'raw': mark_part,
                                 'prefix': prefix, 'placeholder': True}
        else:
            try:
                mark = semantics.mark(mark_part)
            except ValueError:
                damaged = damaged or {'position': position, 'raw': mark_part,
                                      'prefix': normalize_fragment(mark_part),
                                      'placeholder': True}
            else:
                known.append({'position': position, 'quantity': quantity, 'mark': mark})
    return {'known_components': known, 'damaged': damaged, 'raw_notation': notation}


def _looks_like_mark(part):
    try:
        semantics.mark(part)
        return True
    except ValueError:
        return False


def wants_completion(data):
    """Whether an existing interpret-style request should carry a completion."""
    if not isinstance(data, dict):
        return False
    if any(data.get(key) for key in
           ('suggest_completion', 'completion', 'completion_suggestion', 'suggest', 'complete')):
        return True
    if any(data.get(key) is not None for key in ('fragment', 'prefix', 'mark_prefix', 'partial')):
        return True
    notation = data.get('notation')
    return isinstance(notation, str) and PLACEHOLDER_RE.search(
        unicodedata.normalize('NFKC', notation)) is not None


def normalize_request(data):
    """Validate and canonicalize a completion query (flat or ``{query: …}``)."""
    if not isinstance(data, dict):
        raise ValueError('completion request must be a JSON object')
    source = data.get('query')
    if source is None:
        source = data
    if not isinstance(source, dict):
        raise ValueError('query must be a JSON object')

    region = semantics.context(source.get('region'), 'region')
    year_value = source.get('year')
    year = semantics.year(year_value, 'year') if year_value is not None else None
    ledger_value = source.get('ledger')
    ledger = None if ledger_value is None else semantics.context(ledger_value, 'ledger')

    fragment_raw = next((source.get(key) for key in
                          ('fragment', 'prefix', 'mark_prefix', 'partial', 'mark')
                          if source.get(key) is not None), None)
    notation = source.get('notation')
    damage = analyze_notation(notation) if isinstance(notation, str) else None
    if fragment_raw is None and damage and damage['damaged']:
        fragment = damage['damaged']['prefix']
    else:
        fragment = normalize_fragment(fragment_raw)

    if notation is not None:
        if not isinstance(notation, str) or len(notation) > 200 or any(
                not ch.isprintable() for ch in notation):
            raise ValueError('notation must contain 1–200 printable characters')
        notation = notation.strip()

    case = data.get('case') if data.get('case') is not None else source.get('case')
    if case is not None:
        case = journal.identifier(case, 'case')

    version_value = source.get('version', data.get('version'))
    return {
        'region': region,
        'year': year,
        'ledger': ledger,
        'fragment': fragment,
        'notation': notation,
        'case': case,
        'version': version_value,
        'damage': damage,
    }


# ---------------------------------------------------------------------------
# Evidence collection (single indexed scan; bounded for the 12-ledger SLA)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Candidate:
    mark: str
    records: tuple
    valid_records: tuple
    same_ledger_records: tuple
    blocked_records: tuple
    ratios: tuple
    ledger_frequency: int
    region_frequency: int

    def unique_conversion(self):
        return len(self.ratios) == 1

    def conversion(self):
        return self.ratios[0] if len(self.ratios) == 1 else None

    def evidence_digest_part(self):
        return {'mark': self.mark, 'valid_records': sorted(self.valid_records),
                'ratios': list(self.ratios), 'ledger_frequency': self.ledger_frequency,
                'region_frequency': self.region_frequency}


def _hard_blocked(db, cutoff):
    incidents = withdrawals.active(db, cutoff)
    return {record for record, notes in incidents.items()
            if any(item.effect == 'block' for item in notes)}


def collect(db, version, request, incident_cutoff):
    """Return ``(candidates, excluded)`` from one pinned version.

    Every candidate shares ``version`` and ``request['region']``; records that
    are outside the query year or under a hard withdrawal never contribute.
    """
    region = request['region']
    fragment = request['fragment']
    year = request['year']
    ledger = request['ledger']
    term_prefix = f'{region}/'
    pattern = term_prefix + like_prefix(fragment)
    rows = db.execute('''SELECT t.term AS term, t.record AS record
        FROM term_posting AS t
        WHERE t.version=? AND t.term LIKE ? ESCAPE '\\'
        ORDER BY t.term, t.record''', (version, pattern)).fetchall()

    marks = {}
    record_ids = set()
    for row in rows:
        term = row['term']
        if not term.startswith(term_prefix):
            continue
        mark = term[len(term_prefix):]
        if not mark or (fragment and not mark.startswith(fragment)):
            continue
        marks.setdefault(mark, set()).add(row['record'])
        record_ids.add(row['record'])

    payloads = {}
    if record_ids:
        placeholders = ','.join('?' for _ in record_ids)
        payload_rows = db.execute(
            f'SELECT record,payload FROM published_record WHERE version=? AND record IN ({placeholders})',
            (version, *sorted(record_ids))).fetchall()
        for row in payload_rows:
            payloads[row['record']] = json.loads(row['payload'])

    blocked = _hard_blocked(db, incident_cutoff)
    candidates, excluded = [], []
    for mark in sorted(marks):
        all_records = tuple(sorted(marks[mark]))
        valid, same_ledger, blocked_records, year_missing = [], [], [], []
        ratios = set()
        for record in all_records:
            payload = payloads.get(record)
            if payload is None:
                continue
            if year is not None and not payload['start_year'] <= year <= payload['end_year']:
                year_missing.append(record)
                continue
            if record in blocked:
                blocked_records.append(record)
                continue
            valid.append(record)
            ratio = payload['denominations'].get(mark)
            if ratio is not None:
                ratios.add(ratio)
            if ledger is not None and payload.get('ledger') == ledger:
                same_ledger.append(record)
        if not valid:
            if blocked_records and not year_missing:
                code = 'hard_withdrawn'
            elif year_missing and not blocked_records:
                code = 'outside_valid_years'
            else:
                code = 'no_effective_table'
            excluded.append({'mark': mark, 'region': region, 'version': version,
                             'reason_code': code,
                             'reason': f'{mark} has no effective table for this query '
                                       f'(blocked={len(blocked_records)}, year_out={len(year_missing)})',
                             'records': list(all_records),
                             'blocked_records': blocked_records,
                             'year_out_records': year_missing})
            continue
        ledger_freq = len(same_ledger) if ledger is not None else len(valid)
        candidates.append(Candidate(
            mark=mark, records=all_records, valid_records=tuple(valid),
            same_ledger_records=tuple(same_ledger), blocked_records=tuple(blocked_records),
            ratios=tuple(sorted(ratios)), ledger_frequency=ledger_freq,
            region_frequency=len(valid)))
    return candidates, excluded


# ---------------------------------------------------------------------------
# Evidence arbitration
# ---------------------------------------------------------------------------

def _archive_key(candidate, ledger_scoped):
    frequency = candidate.ledger_frequency if ledger_scoped else candidate.region_frequency
    return (-frequency, -candidate.region_frequency, candidate.mark)


def _accounting_key(candidate):
    return (0 if candidate.unique_conversion() else 1,
            -candidate.ledger_frequency, -candidate.region_frequency, candidate.mark)


def _combined_key(candidate):
    return (0 if candidate.unique_conversion() else 1,
            -candidate.ledger_frequency, -candidate.region_frequency, candidate.mark)


def _choice(candidate, role, rank_archive, rank_accounting, reason_code, reason):
    return {
        'mark': candidate.mark,
        'symbol': candidate.mark,
        'region': None,  # filled by caller with the pinned region
        'version': None,  # filled by caller with the pinned version
        'role': role,
        'ledger_frequency': candidate.ledger_frequency,
        'region_frequency': candidate.region_frequency,
        'records': list(candidate.records),
        'valid_records': list(candidate.valid_records),
        'same_ledger_records': list(candidate.same_ledger_records),
        'blocked_records': list(candidate.blocked_records),
        'distinct_ratios': list(candidate.ratios),
        'conversion': candidate.conversion(),
        'unique_conversion': candidate.unique_conversion(),
        'archive_rank': rank_archive.get(candidate.mark),
        'accounting_rank': rank_accounting.get(candidate.mark),
        'reason_code': reason_code,
        'reason': reason,
    }


def select(candidates, request, version):
    """Arbitrate one primary and one alternative from evidence."""
    region = request['region']
    ledger_scoped = request['ledger'] is not None
    ordered_archive = sorted(candidates, key=lambda c: _archive_key(c, ledger_scoped))
    ordered_accounting = sorted(candidates, key=_accounting_key)
    archive_rank = {c.mark: i + 1 for i, c in enumerate(ordered_archive)}
    accounting_rank = {c.mark: i + 1 for i, c in enumerate(ordered_accounting)}

    if not candidates:
        decision = {
            'archive_winner': None, 'accounting_winner': None,
            'chosen_by': 'no_candidate', 'rule': 'no effective candidate',
            'archive_ranking': [], 'accounting_ranking': [],
            'basis': 'pinned version, query year and active hard-withdrawal overlay',
        }
        return None, None, [], decision

    archive_winner = ordered_archive[0]
    accounting_winner = ordered_accounting[0]
    scope_name = 'same ledger' if ledger_scoped else 'same region'
    scope_freq = lambda c: c.ledger_frequency if ledger_scoped else c.region_frequency  # noqa: E731

    if archive_winner.mark == accounting_winner.mark:
        primary_candidate = archive_winner
        chosen_by = 'consensus'
        primary_reason = (f'Archive and accounting evidence agree: {primary_candidate.mark} '
                          f'is the most frequent {scope_name} mark and has a unique conversion '
                          f'{primary_candidate.conversion()}.')
    else:
        max_frequency = max(scope_freq(c) for c in candidates)
        top_frequency_count = sum(1 for c in candidates if scope_freq(c) == max_frequency)
        dominant = (scope_freq(archive_winner) >= 2
                    and scope_freq(archive_winner) == max_frequency
                    and top_frequency_count == 1)
        if dominant:
            primary_candidate = archive_winner
            chosen_by = 'archive_frequency_dominant'
            primary_reason = (
                f'Evidence arbitrates to the archive group: {archive_winner.mark} occurs in '
                f'{scope_freq(archive_winner)} {scope_name} tables, a strictly dominant '
                f'high frequency (next best {max_frequency} at most, tied leaders '
                f'{top_frequency_count}). Its conversion ratios are '
                f'{list(archive_winner.ratios)}.')
        else:
            primary_candidate = accounting_winner
            chosen_by = 'unique_conversion'
            primary_reason = (
                f'Evidence arbitrates to the accounting group: {accounting_winner.mark} has '
                f'a unique conversion ({accounting_winner.conversion()}); the archive favorite '
                f'{archive_winner.mark} has frequency {scope_freq(archive_winner)} with no '
                f'strictly dominant lead and ratios {list(archive_winner.ratios)}.')

    primary = _choice(primary_candidate, 'primary', archive_rank, accounting_rank,
                      chosen_by, primary_reason)
    primary['region'] = region
    primary['version'] = version

    # The single backup is the other group's recommendation when the policies
    # disagree; otherwise the strongest remaining evidence candidate.
    if archive_winner.mark != accounting_winner.mark:
        if primary_candidate.mark == archive_winner.mark:
            alt_candidate, alt_code, alt_reason = (
                accounting_winner, 'other_policy_preference',
                f'Single backup = the accounting group\'s unique-conversion pick '
                f'{accounting_winner.mark} ({accounting_winner.conversion()}); the two '
                f'group recommendations differ and evidence selected the primary.')
        else:
            alt_candidate, alt_code, alt_reason = (
                archive_winner, 'other_policy_preference',
                f'Single backup = the archive group\'s high-frequency pick '
                f'{archive_winner.mark} ({scope_freq(archive_winner)} {scope_name} tables); '
                f'the two group recommendations differ and evidence selected the primary.')
    else:
        rest = [c for c in candidates if c.mark != primary_candidate.mark]
        if rest:
            alt_candidate = sorted(rest, key=_combined_key)[0]
            alt_code, alt_reason = (
                'next_evidence_rank',
                f'Single backup = next strongest evidence candidate {alt_candidate.mark} '
                f'(unique conversion={alt_candidate.unique_conversion()}, '
                f'{scope_name} frequency={scope_freq(alt_candidate)}).')
        else:
            alt_candidate = None
            alt_code, alt_reason = 'only_candidate', 'Only one effective candidate exists.'

    alternative = None
    if alt_candidate is not None:
        alternative = _choice(alt_candidate, 'alternative', archive_rank, accounting_rank,
                              alt_code, alt_reason)
        alternative['region'] = region
        alternative['version'] = version

    chosen_marks = {primary_candidate.mark} | ({alt_candidate.mark} if alt_candidate else set())
    not_selected = []
    for candidate in sorted(candidates, key=lambda c: (_combined_key(c), c.mark)):
        if candidate.mark in chosen_marks:
            continue
        reason_code, reason = _exclusion_reason(candidate, primary_candidate, scope_freq, scope_name)
        entry = _choice(candidate, 'candidate', archive_rank, accounting_rank,
                        reason_code, reason)
        entry['region'] = region
        entry['version'] = version
        not_selected.append(entry)

    decision = {
        'archive_winner': archive_winner.mark,
        'accounting_winner': accounting_winner.mark,
        'chosen_by': chosen_by,
        'frequency_scope': scope_name,
        'archive_ranking': [c.mark for c in ordered_archive],
        'accounting_ranking': [c.mark for c in ordered_accounting],
        'rule': ('The group order is not fixed. The primary is the consensus symbol when both '
                 'policies agree; otherwise a strictly dominant same-ledger frequency (at least '
                 'two tables, unique maximum) selects the archive winner, and a distinguishing '
                 'unique conversion selects the accounting winner.'),
        'basis': f'version {version}, region {region}, year {request["year"]}, '
                 f'ledger {request["ledger"] or "any"}, hard block withdrawals excluded',
    }
    return primary, alternative, not_selected, decision


def _exclusion_reason(candidate, primary, scope_freq, scope_name):
    if not candidate.unique_conversion() and primary.unique_conversion():
        return ('conflicting_conversion_ratios',
                f'{candidate.mark} is not selected: its valid tables report distinct ratios '
                f'{list(candidate.ratios)} while the primary has one consistent conversion '
                f'{primary.conversion()}.')
    if scope_freq(candidate) < scope_freq(primary):
        return ('lower_same_ledger_frequency',
                f'{candidate.mark} is not selected: {scope_freq(candidate)} {scope_name} '
                f'table(s) use it versus {scope_freq(primary)} for the primary {primary.mark}.')
    if candidate.region_frequency < primary.region_frequency:
        return ('lower_region_frequency',
                f'{candidate.mark} is not selected: {candidate.region_frequency} region '
                f'table(s) carry it versus {primary.region_frequency} for the primary.')
    return ('lower_evidence_rank',
            f'{candidate.mark} is not selected: its evidence ranks below the selected symbols '
            f'under the deterministic evidence order (frequency ties resolve by mark).')


def evidence_digest(candidates):
    return payload_hash([c.evidence_digest_part() for c in candidates])


# ---------------------------------------------------------------------------
# Action entry points
# ---------------------------------------------------------------------------

def resolve_basis(db, data, request):
    version_value = request['version']
    if version_value is None:
        version = journal.current(db)
    else:
        version = journal.integer(version_value, 1, journal.MAX_SEQUENCE, 'version')
        journal.require_version(db, version)
    cutoff = withdrawals.sequence(db)
    return version, cutoff


def build_suggestion(db, request, version=None, incident_cutoff=None):
    started = time.perf_counter()
    if version is None or incident_cutoff is None:
        current_version = journal.current(db)
        current_cutoff = withdrawals.sequence(db)
        version = current_version if version is None else version
        incident_cutoff = current_cutoff if incident_cutoff is None else incident_cutoff
    candidates, excluded = collect(db, version, request, incident_cutoff)
    primary, alternative, not_selected, decision = select(candidates, request, version)
    elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
    result = {
        'outcome': 'completion_suggested' if primary is not None else 'no_completion_candidate',
        'version': version,
        'incident_sequence': incident_cutoff,
        'region': request['region'],
        'ledger': request['ledger'],
        'year': request['year'],
        'fragment': request['fragment'],
        'notation': request.get('notation'),
        'damage': request.get('damage'),
        'evidence_digest': evidence_digest(candidates),
        'primary': primary,
        'alternative': alternative,
        'primary_mark': primary['mark'] if primary else None,
        'primary_symbol': primary['mark'] if primary else None,
        'alternative_mark': alternative['mark'] if alternative else None,
        'alternative_symbol': alternative['mark'] if alternative else None,
        'not_selected': not_selected,
        'not_selected_reasons': [
            {'mark': item['mark'], 'reason_code': item['reason_code'], 'reason': item['reason']}
            for item in not_selected],
        'candidates': [item for item in (primary, alternative, *not_selected) if item],
        'excluded': excluded,
        'decision': decision,
        'compute_ms': elapsed_ms,
    }
    # Nested mirror for callers that treat the action as a completion sub-resource.
    result['reasons'] = result['not_selected_reasons']
    result['rejected'] = result['not_selected_reasons']
    result['completion'] = {key: value for key, value in result.items() if key != 'completion'}
    return result


def _stored_request(row):
    return json.loads(row['request'])


def suggest(db, data):
    """Create or retry a completion suggestion case.

    Without ``case`` this is a stateless read.  With ``case`` the first call
    persists the suggestion bound to its original evidence basis; retries with
    the same query add no row and re-check the stored suggestion against that
    basis.  If the recheck fails the stored old version is served.
    """
    request = normalize_request(data)
    case_id = request['case']
    if case_id is None:
        version, cutoff = resolve_basis(db, data, request)
        return build_suggestion(db, request, version, cutoff)

    row = db.execute('SELECT * FROM suggestion_case WHERE case_id=?', (case_id,)).fetchone()
    canonical = {key: request[key] for key in ('region', 'year', 'ledger', 'fragment', 'notation')}
    if row is not None:
        if _stored_request(row) != canonical:
            raise ServiceError(409, 'case_reused',
                               'Case identifier already binds another completion query')
        stored = json.loads(row['response'])
        recheck = _recheck_stored(db, row)
        db.execute("UPDATE suggestion_case SET checked_at=CURRENT_TIMESTAMP, recheck_status=? "
                  "WHERE case_id=?", (recheck['status'], case_id))
        served = dict(stored)
        served['case'] = case_id
        served['created'] = False
        served['recheck'] = recheck
        return served

    version, cutoff = resolve_basis(db, data, request)
    result = build_suggestion(db, request, version, cutoff)
    db.execute('''INSERT INTO suggestion_case(case_id,request,basis_version,basis_incidents,
        basis_digest,response,primary_mark,alternative_mark,status,recheck_status)
        VALUES(?,?,?,?,?,?,?,?,?,?)''',
               (case_id, encode(canonical), version, cutoff, result['evidence_digest'],
                encode(result), result['primary_mark'], result['alternative_mark'],
                result['outcome'], 'created'))
    result['case'] = case_id
    result['created'] = True
    return result


def _recheck_stored(db, row):
    """Re-evaluate an old suggestion against its pinned original basis."""
    request = _stored_request(row)
    basis_version = row['basis_version']
    basis_cutoff = row['basis_incidents']
    original_primary = row['primary_mark']
    original_alternative = row['alternative_mark']
    try:
        rechecked = build_suggestion(db, request, basis_version, basis_cutoff)
        new_primary = rechecked['primary_mark']
        new_alternative = rechecked['alternative_mark']
        changed = (new_primary != original_primary or new_alternative != original_alternative)
        return {
            'status': 'changed' if changed else 'verified',
            'basis_version': basis_version,
            'basis_incident_sequence': basis_cutoff,
            'current_incident_sequence': withdrawals.sequence(db),
            'original_primary': original_primary,
            'recheck_primary': new_primary,
            'original_alternative': original_alternative,
            'recheck_alternative': new_alternative,
            'changed': changed,
            'kept_old_version': True,
        }
    except Exception as exc:  # any recheck failure must keep the stored old advice
        code = getattr(exc, 'code', None) or 'recheck_failed'
        return {
            'status': 'failed_kept_old',
            'basis_version': basis_version,
            'basis_incident_sequence': basis_cutoff,
            'original_primary': original_primary,
            'original_alternative': original_alternative,
            'changed': False,
            'kept_old_version': True,
            'error_code': code,
            'error': str(exc),
        }


def recheck(db, data):
    """Explicitly re-run a stored suggestion against its original basis."""
    case_id = journal.identifier(data.get('case'), 'case')
    row = db.execute('SELECT * FROM suggestion_case WHERE case_id=?', (case_id,)).fetchone()
    if row is None:
        raise ServiceError(404, 'suggestion_unknown', 'The requested completion case is missing')
    report = _recheck_stored(db, row)
    db.execute("UPDATE suggestion_case SET checked_at=CURRENT_TIMESTAMP, recheck_status=? "
               "WHERE case_id=?", (report['status'], case_id))
    return {'case': case_id, **report, 'suggestion': json.loads(row['response'])}


def list_cases(db, data):
    before = data.get('before')
    if before is not None:
        journal.identifier(before, 'before')
    limit = journal.integer(data.get('limit', 20), 1, 100, 'limit')
    rows = db.execute('''SELECT case_id,request,basis_version,basis_incidents,basis_digest,
        primary_mark,alternative_mark,status,recheck_status,created_at,checked_at
        FROM suggestion_case WHERE (? IS NULL OR case_id<?)
        ORDER BY case_id DESC LIMIT ?''', (before, before, limit + 1)).fetchall()
    cases = []
    for row in rows[:limit]:
        item = dict(row)
        item['request'] = json.loads(row['request'])
        cases.append(item)
    return {'cases': cases, 'next_before': rows[limit - 1]['case_id'] if len(rows) > limit else None}


def damaged_search(db, data, version=None):
    """Shape used by ``interpret-ledger-notation`` for an unreadable mark."""
    request = normalize_request(data)
    current = journal.current(db) if version is None else version
    cutoff = withdrawals.sequence(db)
    completion = build_suggestion(db, request, current, cutoff)
    return {'version': current, 'incident_sequence': cutoff,
            'outcome': 'damaged_notation_completion', 'completion': completion}


def completion_for_interpret(db, data, version, incident_sequence):
    request = normalize_request(data)
    return build_suggestion(db, request, version, incident_sequence)


# Function-level aliases for callers/tests that import the feature by other names.
suggest_completion = suggest
suggest_symbol_completion = suggest
complete_notation = suggest
recheck_suggestion = recheck
