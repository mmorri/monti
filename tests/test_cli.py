import io
import json
from types import SimpleNamespace

import pytest

from model_router.agent import TerminalAgent
from model_router.classifier import Classifier
from model_router.cli import main
from model_router.config import RouterConfig
from model_router.errors import ReloginRequired
from model_router.gateway import retryable_failure
from model_router.http import HttpStatusError
from model_router.permissions import PermissionConfig, PermissionEngine
from model_router.providers.anthropic import to_messages_payload, _non_stream_chunks as anthropic_chunks
from model_router.providers.base import ChatChunk, ChatRequest
from model_router.providers.openai_compat import _stream_chunks, _non_stream_chunks
from model_router.router import Router
from model_router.sandbox import bwrap_available
from model_router.tools import TOOLS, WorkspaceTools


class Transport:
    def __init__(self, events):
        self.events = events

    def run(self):
        for event in self.events:
            if isinstance(event, Exception):
                raise event
            yield event


def agent_with(tmp_path, responses, *, input_fn=lambda _: 'n', yes=False,
               permission_preset=None):
    requests, logs = [], []

    class Gateway:
        def chat(self, provider, request):
            # Snapshot the messages; the real agent appends in-place.
            requests.append(json.loads(json.dumps(request.messages)))
            return Transport(responses.pop(0)), lambda: Transport(responses.pop(0))

    def _note_failure(candidate, exc):
        # Production logic minus the cooldown write (the fake gateway has none).
        if isinstance(exc, ReloginRequired):
            return True, candidate.provider
        if retryable_failure(exc):
            return True, None
        return False, None

    config = RouterConfig()
    app = SimpleNamespace(config=config, gateway=Gateway(),
                          router=Router(config, Classifier()),
                          requests=SimpleNamespace(append=logs.append),
                          available=lambda provider: True,
                          _note_failure=_note_failure)
    agent = TerminalAgent(app, tmp_path, output=io.StringIO(), diagnostic=io.StringIO(),
                          input_fn=input_fn, yes=yes,
                          permission_preset=permission_preset)
    return agent, requests, logs


def tool_events(name='read_file', arguments='{"path":"hello.txt"}'):
    # Real providers send the arguments in separate deltas.
    return [ChatChunk(kind='tool_call', tool_call={'index': 0, 'id': 'call-1',
                'function': {'name': name, 'arguments': arguments[:8]}}),
            ChatChunk(kind='tool_call', tool_call={'index': 0,
                'function': {'arguments': arguments[8:]}}),
            ChatChunk(kind='finish', finish_reason='tool_calls')]


def test_agent_tool_loop_and_conversation(tmp_path):
    (tmp_path / 'hello.txt').write_text('world')
    agent, requests, logs = agent_with(tmp_path, [tool_events(),
        [ChatChunk(kind='delta', text='Found world.')],
        [ChatChunk(kind='delta', text='Follow-up.')]])
    agent.turn('read hello.txt')
    assert requests[1][-1] == {'role': 'tool', 'tool_call_id': 'call-1', 'content': 'world'}
    assert requests[1][-2]['tool_calls'][0]['function']['arguments'] == '{"path":"hello.txt"}'
    assert agent.output.getvalue() == 'Found world.\n'
    agent.turn('explain it')
    assert requests[2][-2]['content'] == 'Found world.'
    assert logs[0]['tool_calls'] == 1


def test_agent_approval_denied_then_continues(tmp_path):
    # Default preset auto-allows workspace writes; use request_review to test Ask.
    agent, requests, _ = agent_with(
        tmp_path,
        [tool_events('write_file', '{"path":"hello.txt","content":"changed"}'),
         [ChatChunk(kind='delta', text='Denied.')]],
        permission_preset='request_review')
    agent.turn('edit a file')
    assert not (tmp_path / 'hello.txt').exists()
    assert requests[1][-1]['content'].startswith('Denied by user')


def test_workspace_paths_and_approved_write(tmp_path):
    engine = PermissionEngine(
        PermissionConfig(preset='default'),
        workspace=tmp_path, sandbox_available=bwrap_available())
    tools = WorkspaceTools(tmp_path, lambda _: True, permissions=engine)
    assert tools.execute('write_file', '{"path":"a/b.txt","content":"ok"}') == 'Wrote a/b.txt'
    assert tools.execute('read_file', '{"path":"a/b.txt"}') == 'ok'
    # Outside workspace asks; deny leaves it blocked.
    denied = WorkspaceTools(tmp_path, lambda _: False, permissions=PermissionEngine(
        PermissionConfig(preset='default'), workspace=tmp_path,
        sandbox_available=False))
    outside = tmp_path.parent / f'outside-{tmp_path.name}.txt'
    outside.write_text('nope')
    try:
        assert denied.execute(
            'read_file', json.dumps({'path': str(outside)})
        ).startswith('Denied by user')
    finally:
        outside.unlink(missing_ok=True)
    (tmp_path / 'link').symlink_to(tmp_path.parent)
    # Symlink escape is outside the workspace → Ask; deny blocks it.
    assert denied.execute('write_file', '{"path":"link/outside","content":"x"}').startswith(
        ('Denied by user', 'Error:', 'Blocked'))
    assert tools.execute('write_file', '{"path":".git/config","content":"x"}').startswith('Error:')
    assert tools.execute('read_file', '[]').startswith('Error:')


def test_shell_runs_in_workspace_and_reports_exit(tmp_path):
    engine = PermissionEngine(
        PermissionConfig(preset='default'),
        workspace=tmp_path, sandbox_available=bwrap_available())
    tools = WorkspaceTools(tmp_path, lambda _: True, permissions=engine)
    result = tools.execute('run_shell', '{"command":"pwd; exit 7"}')
    assert 'Exit code: 7' in result and str(tmp_path) in result
    # Force Ask for shell via request_review (no sandbox auto-allow).
    ask_engine = PermissionEngine(
        PermissionConfig(preset='request_review'),
        workspace=tmp_path, sandbox_available=False)
    assert WorkspaceTools(tmp_path, lambda _: False, permissions=ask_engine).execute(
        'run_shell', '{"command":"touch denied"}').startswith('Denied by user')
    assert not (tmp_path / 'denied').exists()


def test_edit_file_unique_ambiguous_and_missing(tmp_path):
    tools = WorkspaceTools(tmp_path, lambda _: True)
    (tmp_path / 'a.txt').write_text('alpha beta gamma\nbeta again\n')
    edit_out = tools.execute('edit_file', '{"path":"a.txt","old":"beta gamma","new":"BETA"}')
    assert edit_out.startswith('Edited a.txt (1 replacement(s))')
    assert '-alpha beta gamma' in edit_out and '+alpha BETA' in edit_out
    assert (tmp_path / 'a.txt').read_text() == 'alpha BETA\nbeta again\n'
    # 'beta' now appears once -> unique replace succeeds without replace_all
    assert tools.execute('edit_file', '{"path":"a.txt","old":"beta again","new":"x"}') \
        .startswith('Edited a.txt (1 replacement(s))')
    (tmp_path / 'c.txt').write_text('dup dup\n')
    assert tools.execute('edit_file', '{"path":"c.txt","old":"dup","new":"x"}') \
        .startswith('Error:')
    assert tools.execute('edit_file', '{"path":"c.txt","old":"nope","new":"x"}') \
        .startswith('Error:')
    assert tools.execute('edit_file',
        '{"path":"c.txt","old":"dup","new":"x","replace_all":true}').startswith(
        'Edited c.txt (2 replacement(s))')
    denied = WorkspaceTools(
        tmp_path, lambda _: False,
        permissions=PermissionEngine(
            PermissionConfig(preset='request_review'),
            workspace=tmp_path, sandbox_available=False))
    (tmp_path / 'b.txt').write_text('keep me')
    assert denied.execute('edit_file',
        '{"path":"b.txt","old":"keep","new":"change"}').startswith('Denied by user')
    assert (tmp_path / 'b.txt').read_text() == 'keep me'


def test_find_and_grep_skip_hidden_and_respect_scope(tmp_path):
    (tmp_path / 'src').mkdir()
    (tmp_path / 'src' / 'app.py').write_text('def main():\n    return TARGET\n')
    (tmp_path / 'notes.md').write_text('mention TARGET too')
    (tmp_path / '.secret').write_text('TARGET hidden')
    tools = WorkspaceTools(tmp_path, lambda _: True)
    found = tools.execute('find_files', '{"pattern":"*.py"}')
    assert found == 'src/app.py' and 'notes.md' not in found
    grep = tools.execute('grep_files', '{"pattern":"TARGET"}')
    assert 'src/app.py:2' in grep and 'notes.md:1' in grep and '.secret' not in grep
    scoped = tools.execute('grep_files', '{"pattern":"TARGET","path":"src"}')
    assert 'src/app.py:2' in scoped and 'notes.md' not in scoped
    py_only = tools.execute('grep_files', '{"pattern":"TARGET","glob":"*.md"}')
    assert 'notes.md:1' in py_only and 'app.py' not in py_only
    assert tools.execute('grep_files', '{"pattern":"["}').startswith('Error:')
    assert tools.execute('grep_files', '{"pattern":"nothing-matches"}') == 'no matches'


def test_agent_walks_ladder_on_wallet_failure(tmp_path):
    class Gateway:
        def __init__(self):
            self.calls = []

        def chat(self, provider, request):
            from model_router.providers.base import ChatChunk
            self.calls.append((provider, request.model))
            if provider == 'kimi':
                return Transport([HttpStatusError('POST', 'https://x.invalid', 503)]), None
            return Transport([ChatChunk(kind='delta', text='recovered.')]), None

    config = RouterConfig()  # moderate[0]=kimi, high[0]=muse
    app = SimpleNamespace(config=config, gateway=Gateway(),
                          router=Router(config, Classifier()),
                          requests=SimpleNamespace(append=lambda _r: None),
                          available=lambda provider: True,
                          _note_failure=lambda candidate, exc: (
                              (True, None) if retryable_failure(exc) else (False, None)))
    agent = TerminalAgent(app, tmp_path, output=io.StringIO(), diagnostic=io.StringIO(),
                          input_fn=lambda _: 'n', yes=True)
    # Chitchat is easy → everyday; kimi 503s there, then moderate kimi, then high muse.
    agent.turn('hello')
    assert agent.output.getvalue() == 'recovered.\n'
    providers = [call[0] for call in app.gateway.calls]
    assert providers == ['kimi', 'kimi', 'muse']
    assert app.gateway.calls[0][1] == config.tiers["everyday"][0].model
    assert app.gateway.calls[1][1] == config.tiers["moderate"][0].model
    assert app.gateway.calls[2][1] == config.tiers["high"][0].model
    diag = agent.diagnostic.getvalue()
    assert 'trying next wallet' in diag
    # Announce once per shift (everyday→moderate→high), not every tool step.
    assert diag.count('[everyday → kimi/') == 1
    assert diag.count('[moderate → kimi/') == 1
    assert diag.count('[high → muse/') == 1


def test_route_banner_only_on_shift(tmp_path):
    from model_router.providers.base import ChatChunk

    class Gateway:
        def chat(self, provider, request):
            return Transport([ChatChunk(kind='delta', text='ok.')]), None

    config = RouterConfig()
    app = SimpleNamespace(config=config, gateway=Gateway(),
                          router=Router(config, Classifier()),
                          requests=SimpleNamespace(append=lambda _r: None),
                          available=lambda provider: True,
                          _note_failure=lambda candidate, exc: (False, None))
    agent = TerminalAgent(app, tmp_path, output=io.StringIO(), diagnostic=io.StringIO(),
                          input_fn=lambda _: 'n', yes=True)
    agent.turn('hello')
    agent.turn('are you ready?')
    diag = agent.diagnostic.getvalue()
    # Same everyday wallet across two turns → one banner total.
    assert diag.count('[everyday → kimi/') == 1


def test_agent_401_retry_and_second_401(tmp_path):
    error = HttpStatusError('POST', 'https://provider.invalid', 401)
    agent, _, _ = agent_with(tmp_path, [[error], [ChatChunk(kind='delta', text='ok')]])
    agent.turn('hello')
    assert agent.output.getvalue() == 'ok\n'
    # A dead grant rotates through every wallet (2 pops per wallet: initial
    # transport + 401 reopen) before surfacing RELOGIN_REQUIRED.
    agent, _, _ = agent_with(tmp_path, [[error]] * 6)
    with pytest.raises(ReloginRequired, match='RELOGIN_REQUIRED:anthropic'):
        agent.turn('hello')


def test_agent_does_not_retry_after_output(tmp_path):
    error = HttpStatusError('POST', 'https://provider.invalid', 401)
    agent, requests, _ = agent_with(tmp_path, [[ChatChunk(kind='delta', text='partial'), error]])
    with pytest.raises(HttpStatusError):
        agent.turn('hello')
    assert len(requests) == 1


def test_openai_tool_events_both_response_modes():
    call = {'id': 'call-1', 'type': 'function', 'function': {'name': 'read_file', 'arguments': '{}'}}
    stream = list(_stream_chunks({'choices': [{'delta': {'tool_calls': [{'index': 0, **call}]}}]}))
    nonstream = list(_non_stream_chunks({'choices': [{'message': {'tool_calls': [call]},
                                                     'finish_reason': 'tool_calls'}]}))
    assert stream[0].tool_call == nonstream[0].tool_call
    assert nonstream[-1].finish_reason == 'tool_calls'


def test_anthropic_tool_exchange_translation():
    request = ChatRequest(model='claude', messages=[
        {'role': 'assistant', 'content': None, 'tool_calls': [
            {'id': 'c1', 'function': {'name': 'read_file', 'arguments': '{"path":"x"}'}},
            {'id': 'c2', 'function': {'name': 'read_file', 'arguments': '{"path":"y"}'}}]},
        {'role': 'tool', 'tool_call_id': 'c1', 'content': 'one'},
        {'role': 'tool', 'tool_call_id': 'c2', 'content': 'two'},
    ], tools=TOOLS)
    payload = to_messages_payload(request)
    assert payload['messages'][0]['content'][0]['input'] == {'path': 'x'}
    assert len(payload['messages']) == 2
    assert [b['tool_use_id'] for b in payload['messages'][1]['content']] == ['c1', 'c2']
    assert payload['tools'][0]['name'] == 'list_files'
    chunks = list(anthropic_chunks({'content': [{'type': 'tool_use', 'id': 'c1',
        'name': 'read_file', 'input': {'path': 'x'}}], 'stop_reason': 'tool_use'}))
    assert chunks[0].tool_call['function']['arguments'] == '{"path": "x"}'
    assert chunks[-1].finish_reason == 'tool_calls'


def test_latest_task_and_pinned_mode_skip_classifier():
    seen = []
    ambiguous = 'Please think carefully about the following situation and advise. ' + (
        'context note ' * 40)
    router = Router(RouterConfig(), Classifier(model_fn=lambda text: seen.append(text) or 'easy'))
    messages = [{'role': 'system', 'content': 'architecture design ' * 300},
                {'role': 'user', 'content': ambiguous}]
    assert router.route(messages, 'router-auto')[0].tier == 'everyday'
    # Orchestrator classifies the bare latest user turn (no system pollution).
    assert seen == [ambiguous]
    router.route(messages, 'router-high')
    assert len(seen) == 1
    assert Classifier(model_fn=lambda _: 'invalid').classify('design a system').verdict == 'hard'


def test_weak_first_starts_unescalated_and_does_not_recount_history():
    router = Router(RouterConfig(), Classifier())
    messages = [{'role': 'user', 'content': 'design architecture'}]
    route, _ = router.route(messages, '', 'weak-first-escalate', 's')
    assert route.tier == 'very_high' and not route.escalated
    messages.append({'role': 'tool', 'content': 'Error: failed'})
    for _ in range(4):
        route, _ = router.route(messages, '', 'weak-first-escalate', 's')
        assert route.tier == 'very_high' and not route.escalated


def test_config_discovery_cwd_then_home(monkeypatch, tmp_path):
    from model_router import cli

    empty_cwd = tmp_path / "cwd"
    empty_cwd.mkdir()
    monkeypatch.chdir(empty_cwd)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home" / ".config" / "model-router").mkdir(parents=True)
    user_cfg = tmp_path / "home" / ".config" / "model-router" / "config.yaml"
    user_cfg.write_text("tiers:\n  everyday: [{provider: muse, model: m}]\n"
                        "  moderate: [{provider: muse, model: m}]\n"
                        "  high: [{provider: muse, model: m}]\n"
                        "  very_high: [{provider: muse, model: m}]\n")
    assert cli._config_path(None) == user_cfg
    # ./config.yaml in cwd wins over the user config
    (empty_cwd / "config.yaml").write_text("port: 9999\n")
    assert cli._config_path(None) == empty_cwd / "config.yaml"
    assert cli.load_config(None).port == 9999
    # explicit beats both
    assert cli._config_path(str(user_cfg)) == user_cfg


def test_interactive_commands_and_error_recovery(tmp_path):
    prompts = iter(['/mode high', 'hello', '/clear', '/exit'])
    agent, _, _ = agent_with(tmp_path, [[HttpStatusError('POST', 'https://x.invalid', 500)],
                                        [HttpStatusError('POST', 'https://x.invalid', 500)]],
                              input_fn=lambda _: next(prompts))
    assert agent.run() == 0
    assert agent.mode == 'high-only' and len(agent.messages) == 1
    assert 'Error:' in agent.diagnostic.getvalue()


def test_cli_dispatch_default_and_prompt(monkeypatch):
    seen = []
    monkeypatch.setattr('model_router.cli.cmd_chat', lambda args: seen.append(args) or 0)
    assert main([]) == 0
    assert seen[-1].prompt == []
    assert main(['fix the tests', '--mode', 'moderate', '--yes']) == 0
    assert seen[-1].prompt == ['fix the tests'] and seen[-1].yes


def test_escalation_counts_errors_across_tool_rounds():
    router = Router(RouterConfig(), Classifier())
    messages = [{"role": "user", "content": "do it"}]
    for i in range(3):
        messages.extend([{"role": "assistant", "content": None},
                         {"role": "tool", "content": f"Error: failed {i}"}])
        route, _ = router.route(messages, "", "weak-first-escalate", "s")
        # easy → everyday; after threshold, escalate one rung → moderate.
        assert route.tier == ("moderate" if i == 2 else "everyday")


def test_cli_one_shot_with_piped_context(tmp_path, monkeypatch, capsys):
    from model_router.proxy import ProxyApp
    from model_router.store import TokenStore, Credentials

    store = TokenStore(tmp_path / 'tokens')
    store.save('kimi', Credentials(access='test'))
    config = RouterConfig()
    app = ProxyApp(config, store=store, log_dir=tmp_path / 'logs')
    requests = []

    class Provider:
        def needs_refresh(self, creds):
            return False

        def open_chat(self, creds, request):
            requests.append(request)
            return Transport([ChatChunk(kind='delta', text='Explanation.')])

    app.gateway._providers['kimi'] = Provider()
    # The fake app needs the pool-aware helpers the agent now uses.
    from model_router.gateway import retryable_failure as _retryable
    app.available = lambda provider: True
    app._note_failure = lambda candidate, exc: ((True, None) if _retryable(exc)
                                                else (False, None))
    monkeypatch.setattr('model_router.proxy.ProxyApp', lambda _: app)
    monkeypatch.setattr('sys.stdin', io.StringIO('Error: example failure'))
    assert main(['--workspace', str(tmp_path), '--mode', 'moderate', 'explain this']) == 0
    captured = capsys.readouterr()
    assert captured.out == 'Explanation.\n'
    assert 'kimi/kimi-for-coding' in captured.err
    assert requests[-1].messages[1]['content'] == 'explain this\n\nError: example failure'


def test_anthropic_streamed_tool_arguments(monkeypatch):
    from model_router.providers.anthropic import AnthropicTransport

    events = [
        ('message_start', {'message': {'usage': {'input_tokens': 10}}}),
        ('content_block_start', {'index': 0, 'content_block':
            {'type': 'tool_use', 'id': 'c1', 'name': 'read_file', 'input': {}}}),
        ('content_block_delta', {'index': 0, 'delta':
            {'type': 'input_json_delta', 'partial_json': '{"path":"x"}'}}),
        ('message_delta', {'delta': {'stop_reason': 'tool_use'}, 'usage': {'output_tokens': 5}}),
        ('message_stop', {}),
    ]
    raw = ''.join(f'event: {name}\ndata: {json.dumps(data)}\n\n' for name, data in events).encode()
    monkeypatch.setattr('urllib.request.urlopen', lambda *_a, **_k: io.BytesIO(raw))
    chunks = list(AnthropicTransport('test', ChatRequest(messages=[], model='claude')).run())
    assert chunks[0].tool_call['id'] == 'c1'
    assert chunks[1].tool_call['function']['arguments'] == '{"path":"x"}'
    assert chunks[-2].usage == {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15}
    assert chunks[-1].finish_reason == 'tool_calls'


def test_anthropic_zero_based_tool_indices_and_developer_role(monkeypatch):
    from model_router.providers.anthropic import AnthropicTransport

    # Text block at index 0, tool_use at index 1, zero-arg tool_use at index 2.
    events = [
        ('message_start', {'message': {'usage': {'input_tokens': 5, 'cache_read_input_tokens': 2}}}),
        ('content_block_start', {'index': 0, 'content_block': {'type': 'text', 'text': ''}}),
        ('content_block_delta', {'index': 0, 'delta': {'type': 'text_delta', 'text': 'Checking.'}}),
        ('content_block_stop', {'index': 0}),
        ('content_block_start', {'index': 1, 'content_block':
            {'type': 'tool_use', 'id': 'c1', 'name': 'read_file', 'input': {}}}),
        ('content_block_delta', {'index': 1, 'delta':
            {'type': 'input_json_delta', 'partial_json': '{"path":"x"}'}}),
        ('content_block_stop', {'index': 1}),
        ('content_block_start', {'index': 2, 'content_block':
            {'type': 'tool_use', 'id': 'c2', 'name': 'list_files', 'input': {}}}),
        ('content_block_stop', {'index': 2}),
        ('message_delta', {'delta': {'stop_reason': 'tool_use'}, 'usage': {'output_tokens': 3}}),
        ('message_stop', {}),
    ]
    raw = ''.join(f'event: {name}\ndata: {json.dumps(data)}\n\n' for name, data in events).encode()
    monkeypatch.setattr('urllib.request.urlopen', lambda *_a, **_k: io.BytesIO(raw))
    chunks = list(AnthropicTransport('test', ChatRequest(messages=[], model='claude')).run())
    tool_chunks = [c.tool_call for c in chunks if c.kind == 'tool_call']
    assert tool_chunks[0]['index'] == 0 and tool_chunks[0]['id'] == 'c1'
    assert tool_chunks[1]['index'] == 0 and tool_chunks[1]['function']['arguments'] == '{"path":"x"}'
    assert tool_chunks[2]['index'] == 1 and tool_chunks[2]['id'] == 'c2'
    assert tool_chunks[3]['index'] == 1 and tool_chunks[3]['function']['arguments'] == '{}'
    usage_chunk = next(c for c in chunks if c.kind == 'usage')
    assert usage_chunk.usage == {'prompt_tokens': 7, 'completion_tokens': 3, 'total_tokens': 10}

    # Non-streaming also uses 0-based tool_call indices when text precedes tool_use.
    nonstream = list(anthropic_chunks({
        'content': [
            {'type': 'text', 'text': 'hi'},
            {'type': 'tool_use', 'id': 'c1', 'name': 'list_files', 'input': {}},
        ],
        'stop_reason': 'tool_use',
    }))
    tc = [c.tool_call for c in nonstream if c.kind == 'tool_call']
    assert len(tc) == 1 and tc[0]['index'] == 0

    # developer role maps to system, empty messages skipped, malformed tool args safe.
    payload = to_messages_payload(ChatRequest(model='claude', messages=[
        {'role': 'developer', 'content': 'rules'},
        {'role': 'user', 'content': ''},
        {'role': 'user', 'content': 'go'},
        {'role': 'assistant', 'content': None, 'tool_calls': [
            {'id': 'c1', 'function': {'name': 'read_file', 'arguments': 'not-json'}}]},
    ]))
    assert payload['system'] == 'rules'
    assert len(payload['messages']) == 2
    assert payload['messages'][1]['content'][0]['input'] == {'_raw': 'not-json'}


def test_agent_does_not_failover_after_partial_output_on_503(tmp_path):
    calls = []

    class Gateway:
        def chat(self, provider, request):
            calls.append(provider)
            return Transport([
                ChatChunk(kind='delta', text='partial '),
                HttpStatusError('POST', 'https://x.invalid', 503),
            ]), None

    config = RouterConfig()
    app = SimpleNamespace(config=config, gateway=Gateway(),
                          router=Router(config, Classifier()),
                          requests=SimpleNamespace(append=lambda _r: None),
                          available=lambda provider: True,
                          _note_failure=lambda candidate, exc: (True, None))
    agent = TerminalAgent(app, tmp_path, output=io.StringIO(), diagnostic=io.StringIO(),
                          input_fn=lambda _: 'n', yes=True)
    with pytest.raises(HttpStatusError):
        agent.turn('hello')
    assert len(calls) == 1
    assert agent.output.getvalue() == 'partial '


def test_cli_version_status_models_and_stats(tmp_path, monkeypatch, capsys):
    from model_router import cli
    from model_router.http import now_ms
    from model_router.store import Credentials, TokenStore

    with pytest.raises(SystemExit) as exc:
        main(['--version'])
    assert exc.value.code == 0
    assert 'monti ' in capsys.readouterr().out

    # Status shows expiry / plan-key state.
    store = TokenStore(tmp_path / 'tokens')
    store.save('kimi', Credentials(access='a', refresh='r', expires=now_ms() + 3_700_000,
                                   email='u@example.com'))
    store.save('zai', Credentials(access='p', extra={'plan': 'glm_coding'}))
    store.save('xai', Credentials(access='a', refresh='r', expires=1))
    monkeypatch.setattr(cli, '_store', lambda: store)
    assert main(['status']) == 0
    out = capsys.readouterr().out
    assert 'kimi: logged in (u@example.com) · valid (' in out
    assert 'zai: logged in · plan key' in out
    assert 'xai: logged in · expired (refreshable)' in out

    # Models deduplicates list_models calls across tiers and supports --all.
    cfg_path = tmp_path / 'config.yaml'
    cfg_path.write_text(
        'tiers:\n'
        '  everyday: [{provider: kimi, model: m1}]\n'
        '  moderate: [{provider: kimi, model: m2}]\n'
        '  high: [{provider: kimi, model: m3}]\n'
        '  very_high: [{provider: kimi, model: m4}]\n'
        'classifier:\n'
        '  - {provider: kimi, model: m1}\n')
    list_calls = []
    from model_router.providers import kimi as kimi_mod
    monkeypatch.setattr(kimi_mod.KimiProvider, 'list_models',
                        lambda self, creds: list_calls.append(1) or [f'mod-{i}' for i in range(12)])
    assert main(['models', '--config', str(cfg_path)]) == 0
    out = capsys.readouterr().out
    assert len(list_calls) == 1
    assert '+4 more; use --all' in out and 'classifier: kimi/m1' in out

    assert main(['models', '--config', str(cfg_path), '--all']) == 0
    out = capsys.readouterr().out
    assert 'mod-11' in out and '+4 more' not in out

    # Stats summarizes requests and classifications.
    log_dir = tmp_path / 'logs'
    log_dir.mkdir()
    (log_dir / 'requests.jsonl').write_text('\n'.join([
        json.dumps({'ok': True, 'tier': 'everyday', 'provider': 'zai', 'latency_ms': 100,
                    'usage': {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15}}),
        json.dumps({'ok': True, 'tier': 'high', 'provider': 'kimi', 'latency_ms': 400,
                    'attempts': [{'provider': 'zai', 'error': '429'}], 'escalated': True,
                    'usage': {'prompt_tokens': 20, 'completion_tokens': 10, 'total_tokens': 30}}),
        json.dumps({'ok': False, 'tier': 'very_high', 'provider': 'anthropic', 'latency_ms': 200}),
    ]) + '\n')
    (log_dir / 'classifications.jsonl').write_text('\n'.join([
        json.dumps({'verdict': 'trivial', 'source': 'model', 'latency_ms': 80}),
        json.dumps({'verdict': 'medium', 'source': 'heuristic', 'latency_ms': 0}),
    ]) + '\n')
    assert main(['stats', '--log-dir', str(log_dir)]) == 0
    out = capsys.readouterr().out
    assert '3 total · 2 ok · 1 failed · 1 rotated · 1 escalated' in out
    assert '45 total (30 prompt · 15 completion)' in out
    assert 'Classifier: 2 total' in out

    assert main(['stats', '--log-dir', str(log_dir), '--last', '1']) == 0
    out = capsys.readouterr().out
    assert '1 total · 0 ok · 1 failed' in out


def test_workspace_tools_symlinks_globs_and_read_slice(tmp_path):
    outside = tmp_path.parent / 'monti_outside_secret.txt'
    outside.write_text('OUTSIDE_SECRET_LINE\n')
    try:
        (tmp_path / 'src').mkdir()
        (tmp_path / 'src' / 'app.py').write_text('l1\nl2\nl3\nl4\nl5\n')
        (tmp_path / 'node_modules').mkdir()
        (tmp_path / 'node_modules' / 'pkg.js').write_text('OUTSIDE_SECRET_LINE\n')
        (tmp_path / 'leak.txt').symlink_to(outside)
        tools = WorkspaceTools(tmp_path, lambda _: True)

        # Symlink outside workspace and node_modules are never searched or listed.
        assert 'leak.txt' not in tools.execute('find_files', '{"pattern":"*"}')
        assert 'node_modules' not in tools.execute('find_files', '{"pattern":"*.js"}')
        assert tools.execute('grep_files', '{"pattern":"OUTSIDE_SECRET_LINE"}') == 'no matches'

        # Double-star glob matches direct child under src/.
        assert tools.execute('find_files', '{"pattern":"src/**/*.py"}') == 'src/app.py'

        # Line-range read_file works and validates bounds.
        sliced = tools.execute('read_file', '{"path":"src/app.py","offset":2,"limit":2}')
        assert sliced == '2: l2\n3: l3'
        assert tools.execute('read_file', '{"path":"src/app.py","offset":0}').startswith('Error:')
    finally:
        outside.unlink(missing_ok=True)


def test_cli_doctor_and_opencode(tmp_path, monkeypatch, capsys):
    from model_router import cli
    from model_router.providers import kimi as kimi_mod
    from model_router.store import Credentials, TokenStore

    cfg_path = tmp_path / 'config.yaml'
    cfg_path.write_text(
        'tiers:\n'
        '  everyday: [{provider: kimi, model: kimi-for-coding-highspeed}]\n'
        '  moderate: [{provider: kimi, model: kimi-for-coding}]\n'
        '  high: [{provider: kimi, model: k3}]\n'
        '  very_high: [{provider: kimi, model: unlisted-model}]\n'
        'classifier:\n'
        '  - {provider: kimi, model: kimi-for-coding-highspeed}\n'
        'port: 9123\n')

    # opencode snippet uses configured port and --port override.
    assert main(['opencode', '--config', str(cfg_path)]) == 0
    snippet = json.loads(capsys.readouterr().out)
    assert snippet['provider']['model-router']['options']['baseURL'] == 'http://127.0.0.1:9123/v1'
    assert 'router-auto' in snippet['provider']['model-router']['models']

    assert main(['opencode', '--config', str(cfg_path), '--port', '9999']) == 0
    snippet2 = json.loads(capsys.readouterr().out)
    assert snippet2['provider']['model-router']['options']['baseURL'] == 'http://127.0.0.1:9999/v1'

    # Doctor with empty store fails closed (exit 1).
    store = TokenStore(tmp_path / 'tokens')
    monkeypatch.setattr(cli, '_store', lambda: store)
    assert main(['doctor', '--config', str(cfg_path), '--no-catalog']) == 1
    out = capsys.readouterr().out
    assert '[FAIL] auth:' in out

    # Doctor with logged-in kimi warns on unlisted-model and passes --probe.
    store.save('kimi', Credentials(access='tok', refresh='ref', email='dev@example.com'))
    monkeypatch.setattr(kimi_mod.KimiProvider, 'list_models',
                        lambda self, creds: ['k3', 'kimi-for-coding', 'kimi-for-coding-highspeed'])
    monkeypatch.setattr(kimi_mod.KimiProvider, 'open_chat',
                        lambda self, creds, req: Transport([ChatChunk(kind='delta', text='ok')]))
    assert main(['doctor', '--config', str(cfg_path), '--probe']) == 0
    out = capsys.readouterr().out
    assert '[WARN] tier/very_high: kimi/unlisted-model not found in live catalog' in out
    assert '[OK]   probe/kimi/kimi-for-coding-highspeed:' in out
    assert '0 error(s)' in out
