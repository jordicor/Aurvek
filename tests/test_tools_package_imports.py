"""The actual app and worker imports register product tools without CLI side effects."""

import json
import os
from pathlib import Path
import subprocess
import sys


_PROBE = '''
import json, runpy, sys
guard = runpy.run_path('conftest.py')
try:
    if sys.argv[1] == 'app':
        import app
    else:
        import tasks
    assert 'tools' in sys.modules
    assert 'tasks' in sys.modules
    tools = sys.modules['tools']
    import dramatiq
    from pathlib import Path
    Path(sys.argv[2]).write_text(json.dumps({
        'actors': sorted(dramatiq.get_broker().actors),
        'actor_options': {name: actor.options for name, actor in dramatiq.get_broker().actors.items()},
        'tools': sorted(tool['function']['name'] for tool in tools.tools),
        'handlers': sorted(tools.function_handlers),
        'modules': sorted(name for name in sys.modules if name.startswith('tools.')),
    }), encoding='utf-8')
finally:
    guard['pytest_unconfigure'](None)
'''


def test_app_and_worker_register_the_same_tools_and_actors(tmp_path):
    snapshots = []
    for mode in ('worker', 'app'):
        output = tmp_path / (mode + '.json')
        result = subprocess.run(
            [sys.executable, '-B', '-c', _PROBE, mode, str(output)],
            cwd=Path(__file__).resolve().parents[1], env=dict(os.environ),
            capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 0, result.stderr
        snapshots.append(json.loads(output.read_text(encoding='utf-8')))
    worker, app = snapshots
    for key in ('actors', 'actor_options'):
        assert worker[key] == app[key], key
    # Web-only extensions register extra synchronous handlers during app import.
    # Every queue actor and every shared tool must still be available there.
    assert set(worker['tools']) <= set(app['tools'])
    assert set(worker['handlers']) <= set(app['handlers'])
    assert {'generate_image_task_actor', 'generate_video_task_actor',
            'generate_qr_code_task', 'watchdog_evaluate_task'} <= set(worker['actors'])
    assert {'generateImage', 'generateVideo', 'generateQRCode',
            'lookup_platform_help', 'query_perplexity'} <= set(worker['tools'])
    cli_modules = {'tools.cf_whitelist_admin_ips', 'tools.gptsub_doctor',
                   'tools.pilot_test', 'tools.remediate_historical_data', 'tools.test_all_tools'}
    for snapshot in snapshots:
        assert not cli_modules.intersection(snapshot['modules'])
