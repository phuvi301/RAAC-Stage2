"""Local level selection: L1, L2 and L4 run through the shared Engine, L3 through its chain graph."""
import json
import sys
from pathlib import Path

import httpx
import pytest
from test_lifecycle_loop import FINAL
from test_token_streaming import sse_response

from raac.harness.layer1_lifecycle import ApprovalDecision
from raac.llm.client import LLMClient
from raac.llm.config import LLMConfig
from raac.mas_cli import DemoError, run_local


@pytest.mark.asyncio
@pytest.mark.parametrize('level', ['L1', 'L2', 'L4'])
@pytest.mark.parametrize('approved', [True, False])
async def test_local_engine_levels_with_streamed_http_and_real_approved_tests(tmp_path, monkeypatch, level, approved):
    workspace = tmp_path / 'workspace'
    (workspace / 'tests').mkdir(parents=True)
    (workspace / 'value.py').write_text('VALUE = 1\n')
    (workspace / 'tests/test_value.py').write_text('import unittest\nfrom pathlib import Path\nfrom value import VALUE\nclass TestValue(unittest.TestCase):\n def test_value(self):\n  Path("ran").touch()\n  self.assertEqual(VALUE, 2)\n')
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'artifacts'))
    called, approvals, events = [], [], []
    edited = tested = False

    def respond(request):
        nonlocal edited, tested
        payload = json.loads(request.content)
        assert payload['stream'] is True
        system = payload['messages'][0]['content'].replace('**', '')
        role = next(name for name in ('Router', 'Team Lead', 'Advisor', 'Analyst', 'Planner', 'Coder', 'Tester', 'Security Reviewer', 'Reviewer') if system.startswith('You are the ' + name))
        called.append(role)
        calls = None
        if role == 'Router':
            output = {'selected_roles': ['Coder', 'Tester'], 'skipped': [
                {'role': r, 'reason': 'Small focused change'} for r in ('Analyst', 'Planner', 'Security Reviewer', 'Reviewer')], 'reason': 'Run code and tests'}
        elif role == 'Team Lead':
            brief = {'title': 'Value advisor', 'mission': 'Find users of VALUE', 'guidance': 'Search the repo', 'gap': 'None surveys it'}
            output = {'action': 'run', 'team': [{'id': 'value_advisor', 'role': 'Advisor', 'brief': brief},
                *({'id': r.lower(), 'role': r, 'brief': None} for r in ('Coder', 'Tester', 'Reviewer'))],
                'order': ['value_advisor', 'coder', 'tester', 'reviewer'], 'reason': 'Small change', 'evidence': []}
        elif role == 'Advisor':
            assert 'Mission: Find users of VALUE' in system
            output = {'summary': 'Only the test uses it', 'advice': []}
        elif role == 'Analyst':
            output = FINAL
        elif role == 'Planner':
            output = {'steps': [{'id': 1, 'description': 'Set VALUE to 2', 'files': ['value.py'], 'ac_ids': ['AC1']}],
                      'interface_contracts': {}}
        elif role == 'Coder' and not edited:
            edited = True
            output = None
            calls = [{'id': 'edit', 'type': 'function', 'function': {'name': 'edit_file',
                'arguments': json.dumps({'path': 'value.py', 'content': 'VALUE = 2\n'})}}]
        elif role == 'Coder':
            output = {'summary': 'Implementation saved', 'blockers': []}
        elif role == 'Tester' and not tested:
            tested = True
            output = None
            calls = [{'id': 'test', 'type': 'function', 'function': {'name': 'run_tests',
                'arguments': json.dumps({'command': [sys.executable, '-m', 'unittest', 'discover', '-s', 'tests']})}}]
        elif role == 'Tester':
            output = {'covered_ac_ids': ['AC1'], 'failure_scope': 'none', 'notes': []}
        else:
            output = {'decision': 'approve', 'summary': 'Observed tests pass', 'comments': [], 'covered_ac_ids': ['AC1']}
        return sse_response({'model': 'fixture', 'choices': [{'message': {'role': 'assistant',
            'content': output if isinstance(output, str) else json.dumps(output) if output is not None else None,
            **({'tool_calls': calls} if calls else {})}, 'finish_reason': 'tool_calls' if calls else 'stop'}],
            'usage': {'prompt_tokens': 10, 'completion_tokens': 5}})

    async def approve(request):
        if not approvals:
            assert not (workspace / 'ran').exists()
        approvals.append(request['tool'])
        return ApprovalDecision(**{k: request[k] for k in ('invocation_id', 'revision', 'operation_id', 'arguments_hash')}, approve=approved)

    monkeypatch.setattr('raac.mas_cli.load_llm_config', lambda *a, **kw: LLMConfig(model='fixture'))
    monkeypatch.setattr('raac.mas_cli.LLMClient', lambda config, *, log_path: LLMClient(config, log_path=log_path, transport=httpx.MockTransport(respond)))
    profile = {'security': {'score': 1, 'confidence': 0.9}}
    result = await run_local(workspace, 'Set VALUE to 2', level=level, stream=True, approval_handler=approve,
                             event_handler=events.append, requirement_profile=profile)
    from raac import mas_cli
    assert (Path(mas_cli.__file__).resolve().parents[2] / 'results' / result['run_id'] / 'result.json').is_file()
    if not approved:
        assert result['status'] == 'aborted' and result['verdict'] != 'PASS'
        assert approvals == ['run_tests'] and not (workspace / 'ran').exists()
        return
    assert result['level'] == level and result['verdict'] == 'PASS', result.get('error')
    assert (workspace / 'value.py').read_text() == 'VALUE = 2\n'
    assert approvals.count('run_tests') == 1 and result['usage']['usage_complete']
    assert result['provenance']['effective_config']['level'] == level
    assert any(e['event'] == 'llm_stream_ended' and e['completed'] for e in events)
    assert not any(e.get('level') == 'L3' for e in events)
    if level == 'L1':
        assert set(called) == {'Analyst', 'Planner', 'Coder', 'Tester', 'Reviewer'}
    elif level == 'L4':
        assert set(called) == {'Team Lead', 'Advisor', 'Coder', 'Tester', 'Reviewer'}
        assert result['formation_used'] is True and result['created_roles'][0]['id'] == 'value_advisor'
        assert result['provenance']['effective_config']['level_config']['topology'] == 'team-formation'
        formed = next(e for e in events if e['event'] == 'team_formed')
        assert formed['reason'] == 'Small change' and formed['run_id'] == result['run_id']
        assert sum(e['event'] == 'round_planned' for e in events) == 1
    else:
        assert set(called) == {'Router', 'Coder', 'Tester'}
        assert sum(e['event'] == 'agent_skipped' for e in events) == 4
        assert result['requirement_profile'] == profile


@pytest.mark.asyncio
async def test_invalid_level_fails_before_model_configuration(tmp_path, monkeypatch):
    monkeypatch.setattr('raac.mas_cli.load_llm_config', lambda *a, **kw: pytest.fail('Invalid level reached config'))
    with pytest.raises(DemoError, match='Local level'):
        await run_local(tmp_path, 'test', level='L5')


@pytest.mark.asyncio
@pytest.mark.parametrize('level', ['L2', 'L4'])
@pytest.mark.parametrize('profile', [None, {}])
async def test_profile_levels_refuse_to_run_without_a_profile(tmp_path, monkeypatch, level, profile):
    from raac import mas_cli
    results = Path(mas_cli.__file__).resolve().parents[2] / 'results'
    before = set(results.iterdir()) if results.is_dir() else set()

    def unexpected(*args, **kwargs):
        raise AssertionError('no model client may be built')

    monkeypatch.setattr('raac.mas_cli.LLMClient', unexpected)
    monkeypatch.setattr('raac.mas_cli.load_llm_config', unexpected)
    with pytest.raises(DemoError, match='Requirement Analyzer'):
        await run_local(tmp_path, 'Set VALUE to 2', level=level, requirement_profile=profile)
    assert (set(results.iterdir()) if results.is_dir() else set()) == before


@pytest.mark.parametrize('level', ['L2', 'L4'])
def test_run_local_cli_offers_only_l1_and_l3(level, tmp_path, monkeypatch):
    from raac import mas_cli

    def unexpected(*args, **kwargs):
        raise AssertionError('no model client may be built')

    monkeypatch.setattr('raac.mas_cli.LLMClient', unexpected)
    monkeypatch.setattr('raac.mas_cli.load_llm_config', unexpected)
    with pytest.raises(SystemExit):
        mas_cli.main(['run-local', '--workspace', str(tmp_path), '--prompt', 'x', '--level', level])


@pytest.mark.asyncio
async def test_pilot_selects_levels(tmp_path, monkeypatch):
    pytest.importorskip('textual')
    from textual.widgets import Select

    from raac.tui import app as app_module
    from raac.tui.app import MASApp
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'artifacts'))
    app = MASApp(workspace=tmp_path / 'workspace', prompt='Mock request')
    app.workspace.mkdir()
    async with app.run_test(size=(100, 30)) as pilot:
        assert app.dashboard.query_one('#level', Select).value == 'L3'
        for level in ('L1', 'L3'):
            app.set_level(level)
            await pilot.pause()
            assert app.dashboard.query_one('#topology', Select).disabled == (level != 'L3')
        app.set_level('L3')
        await pilot.pause()
        app.dashboard.query_one('#level', Select).focus()
        await pilot.press('enter', 'up', 'enter')
        assert app.dashboard.query_one('#level', Select).value == 'L1'
        assert [value for _, value in app_module.LEVEL_CHOICES] == ['L1', 'L3']
        await pilot.resize_terminal(60, 20)
        await pilot.pause()
        app.action_level()
        await pilot.pause()
        assert len(app.screen_stack) == 2
        await pilot.press('escape')
        app.bridge.busy = True
        app.update_level_controls()
        assert app.dashboard.query_one('#level', Select).disabled
        app.bridge.busy = False
