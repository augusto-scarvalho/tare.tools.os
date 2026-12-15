"""Reduce planner instructions for a narrow edit. No execution or review authority."""
from pathlib import Path, PurePosixPath
import re

from compute_plane.native_journal import regular
from compute_plane.native_models import encode


MIN_DELIVERY = .70
MIN_SCOPE = .85
MAX_INTERFACE_CHANGE = .30
COPY_QUESTIONS = {
    'localized': 'Does the user request a single localized edit to one passage of text?',
    'copy_only': 'Is the requested change purely editorial, preserving the meaning of the text?',
}
PYTHON_QUESTIONS = {
    'localized': 'Does the user request one localized correction to an existing function?',
    'example': 'Does the request specify a concrete example input together with its expected return value?',
    'text_only': 'Does the requested function transform an input string into an output string?',
    'interface_change': 'Does the user request a change to the public interface?',
}


def scope_questions(name):
    return PYTHON_QUESTIONS if name.endswith('.py') else COPY_QUESTIONS


def named_target(text):
    """One literal relative path. Ambiguous references keep standard planning."""
    if not text or len(text) > 512 or '\\' in text or '../' in text or '://' in text:
        return None
    names = set(re.findall(r'(?<![\w./:\\-])[\w-][\w./-]*\.\w+(?![\w/-])', text))
    if len(names) != 1:
        return None
    name = names.pop()
    path = PurePosixPath(name)
    supported = path.suffix.lower() in {'.md', '.rst', '.adoc'} or path.suffix == '.py'
    if supported and str(path) == name and all(not part.startswith('.') for part in path.parts):
        return name


def compact_target(conversation, repositories):
    """Use only a fresh, matching delivery assessment. Scores are heuristics, never permissions."""
    from .conversation_tasks import current, INTENT_JEV_MODEL
    task = current(conversation)
    if (not task or task['intent'] != 'deliver' or task.get('question') or len(repositories) != 1
            or conversation.get('turn', {}).get('relation') != 'new'):
        return None
    saved = conversation.get('assessment') or {}
    if not task.get('intent_input') or saved.get('boundary') != task['intent_input']:
        return None
    answer = (saved.get('result') or {}).get('assessment', {})
    scores = answer.get('scores')
    if not isinstance(scores, dict):
        return None
    name = answer.get('target') or answer.get('document')  # Older editorial assessments used document.
    if (answer.get('model') != INTENT_JEV_MODEL or answer.get('choice') != 'deliver'
            or not MIN_DELIVERY <= answer.get('probabilities', {}).get('deliver', 0) <= 1
            or not name or name != named_target(task['objective'])
            or name != named_target(' '.join([name, *task['criteria']]))):
        return None
    for key in scope_questions(name):
        p = scores.get(key)
        if type(p) not in (int, float):
            return None
        if key == 'interface_change':
            if not 0 <= p <= MAX_INTERFACE_CHANGE:
                return None
        elif not MIN_SCOPE <= p <= 1:
            return None
    try:
        path = regular(Path(next(iter(repositories.values()))) / name)
        if path.is_file() and 0 < path.stat().st_size <= 32768:
            return name
    except (OSError, ValueError):
        return None


def compact_brief(name, mission):
    from .conversation_tasks import BACKLOG_CHECK
    from .native_artifacts import EVERY_TASK_EXAMPLES
    # This built-in requires a JSON graph target. Keep all project-defined verifiers.
    checks = {k: v for k, v in mission['available_verifiers'].items() if k != BACKLOG_CHECK}
    if name.endswith('.py'):
        from .command_protection import sandbox_available
        focus = ('For a local string transformation fix, preserve the public interface and return one '
                 'concise executable task with literal target_paths. Include the exact input and expected '
                 'return value in its criteria. ')
        if sandbox_available():
            focus += (r'For an uncovered pure function put the requested case in top-level python_examples, '
                      r'e.g. [{"path":"sample.py","function":"first","args_json":"[\"abc\"]",'
                      r'"expected_json":"\"a\""}]. Use synthetic values. ')
        else:
            focus += 'No sandbox. Omit python_examples. '
    else:
        focus = ('For a localized copy edit, return one concise executable task with literal target_paths '
                 'and the exact before/after text. ')
    return (
        f'Plan only. Read {name} once and cite its observed hash. {focus}'
        'Preserve all user criteria and project instructions. If more work is necessary, cover it in full. '
        'Coordinator notes and findings are advisory. Use only applicable available_verifiers keys and '
        'existing test_paths, otherwise empty lists. Do not edit files. '
        + EVERY_TASK_EXAMPLES + '\n' + encode({**mission, 'available_verifiers': checks}))
