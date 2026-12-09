"""One cron execution id reads back exactly the session it ran (and never a neighbour's).

The scheduler admits every fire under ``cron:<job>:<execution>``
(``persistence.authority.bindings.cron_request_id``) and the owner records that request id on the
session's admission row, so ``session_admissions`` is the durable execution-to-session link, written
at session creation by the scheduler. These prove the exact reader over it, and the call sites that
used to rebuild the join by scanning a job's newest runs and matching ``cron_execution_id``: such a
scan returns nothing as soon as the run falls out of the window, which the ledger's own history does
not do.
"""
import pytest

from cron import executions, jobs
from cron.run_sessions import run_session_id
from persistence.authority.bindings import cron_request_id
from persistence.authority.vocabulary import CRON_PRINCIPAL_ID
from tests.fakes.cron_owner import admit_fire, cron_owner
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_admission, seed_session, seed_usage


@pytest.fixture()
def owner(tmp_path, monkeypatch):
    """The default profile's gateway authority over a temp home, admitting real cron fires."""
    from hermes_cli import profiles

    home = tmp_path / '.hermes'
    (home / 'cron').mkdir(parents=True)
    monkeypatch.setattr(profiles, '_get_default_hermes_home', lambda: home)
    monkeypatch.setattr(profiles, '_get_profiles_root', lambda: home / 'profiles')
    authority = cron_owner(home, monkeypatch)
    yield authority
    from persistence_assembly import close_stores_under

    close_stores_under(home)


def _run_id(index):
    return f'{index:032x}'


def _session_id(index):
    return 'local-' + f'{index:064x}'


def _seed_run(store, job_id, index, *, started_at):
    """One finished run of *job_id*: its ``source='cron'`` session and the admission naming its fire."""
    sid = _session_id(index)
    seed_session(store, sid, 'cron')
    raw_holder(store)._execute_write(
        lambda conn: conn.execute('UPDATE sessions SET started_at=? WHERE id=?', (started_at, sid)))
    seed_admission(store, sid, cron_request_id(job_id, _run_id(index)), status='terminal', outcome='completed',
                   principal_id=CRON_PRINCIPAL_ID)
    return sid


@pytest.mark.asyncio
async def test_an_execution_reads_back_exactly_its_session(owner):
    job = jobs.create_job(prompt='report', schedule='every 1h', deliver='local')['id']
    other_job = jobs.create_job(prompt='other', schedule='every 1h', deliver='local')['id']
    first, first_execution = await admit_fire(owner, job)
    second, second_execution = await admit_fire(owner, job)
    await admit_fire(owner, other_job)

    store = owner.persistence
    assert run_session_id(store, job, first_execution) == first
    assert run_session_id(store, job, second_execution) == second
    # Neither an unknown execution nor the right execution under another job resolves to anything.
    assert run_session_id(store, job, 'f' * 32) is None
    assert run_session_id(store, other_job, first_execution) is None


def test_an_ambiguous_request_id_is_refused(owner):
    """Two sessions claiming one fire is not a guess: the join answers None, never a coin flip."""
    job = jobs.create_job(prompt='report', schedule='every 1h', deliver='local')['id']
    store = owner.persistence
    _seed_run(store, job, 1, started_at=1000.0)
    seed_session(store, 'local-' + 'e' * 64, 'cron')
    seed_admission(store, 'local-' + 'e' * 64, cron_request_id(job, _run_id(1)), status='terminal', outcome='completed',
                   principal_id=CRON_PRINCIPAL_ID)

    assert run_session_id(store, job, _run_id(1)) is None


def test_another_principals_admission_is_not_the_fires_session(owner):
    """Only the scheduler principal's admission names a fire's run; a same-key row of any other
    principal is somebody else's input, never this execution's transcript."""
    job = jobs.create_job(prompt='report', schedule='every 1h', deliver='local')['id']
    store = owner.persistence
    sid = _seed_run(store, job, 1, started_at=1000.0)
    seed_session(store, 'local-' + 'd' * 64, 'cron')
    seed_admission(store, 'local-' + 'd' * 64, cron_request_id(job, _run_id(1)), status='terminal', outcome='completed',
                   principal_id='api-client')

    assert run_session_id(store, job, _run_id(1)) == sid


def test_inbox_files_a_run_outside_the_newest_twenty(owner):
    """The oldest of 22 runs still files into its own session, not nothing and not a newer one."""
    from cron.inbox import INBOX_MARKER, file_run

    job = jobs.create_job(prompt='report', schedule='every 1h', deliver='local,inbox')['id']
    store = owner.persistence
    for index in range(22):
        _seed_run(store, job, index, started_at=1000.0 + index)

    assert file_run({'id': job, 'execution_id': _run_id(0)}, 'standup notes') is None

    with raw_holder(store)._read_ctx() as conn:
        marked = [row[0] for row in conn.execute(
            'SELECT id FROM sessions WHERE model_config LIKE ?', (f'%{INBOX_MARKER}%',))]
    assert marked == [_session_id(0)]


def test_run_session_usage_resolves_a_run_past_the_fifty_run_window(owner):
    """A manual run's completion line keeps its usage when 51 later runs exist for the same job."""
    from tools.cronjob_tools import _run_session_usage

    job = jobs.create_job(prompt='report', schedule='every 1h', deliver='local')['id']
    store = owner.persistence
    for index in range(52):
        _seed_run(store, job, index, started_at=1000.0 + index)
    seed_usage(store, _session_id(0), input_tokens=7, api_call_count=1, model='target-model')

    # Drop the run's own process so the reader opens its own handle on the temp home.
    assert _run_session_usage(job, _run_id(0)) == {'api_calls': 1, 'model': 'target-model'}


def test_cron_runs_prints_the_run_session(owner, capsys):
    """``hermes cron runs`` names the session, so an execution id from the ledger opens its transcript."""
    from hermes_cli.cron import cron_runs

    job = jobs.create_job(prompt='report', schedule='every 1h', deliver='local')['id']
    store = owner.persistence
    record = executions.create_execution(job, source='builtin')
    executions.finish_execution(record['id'], success=True)
    # The scheduler's request id IS the ledger row id, so this admission is that attempt's run.
    sid = _seed_run(store, job, 1, started_at=1000.0)
    seed_admission(store, sid, cron_request_id(job, record['id']), status='terminal', outcome='completed',
                   principal_id=CRON_PRINCIPAL_ID)

    cron_runs(job, limit=10)

    output = capsys.readouterr().out
    assert record['id'] in output
    assert f'session={sid}' in output


def test_cron_runs_still_lists_history_without_a_session_store(monkeypatch, tmp_path, capsys):
    """A profile with no readable state.db loses the session column, never its execution history."""
    from hermes_cli.cron import cron_runs

    home = tmp_path / 'bare-home'
    (home / 'cron').mkdir(parents=True)
    monkeypatch.setenv('HERMES_HOME', str(home))
    record = executions.create_execution('bare-job', source='builtin')

    cron_runs('bare-job', limit=5)

    output = capsys.readouterr().out
    assert record['id'] in output
    assert 'session=-' in output
