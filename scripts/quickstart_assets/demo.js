'use strict';

const element = (id) => document.getElementById(id);

if (element('login-error') && new URLSearchParams(location.search).has('failed')) {
    element('login-error').hidden = false;
    element('code').setAttribute('aria-invalid', 'true');
    element('code').setAttribute('aria-describedby', 'code-help login-error');
}

const connect = element('connect');
if (connect) {
    function openRuntimeInstructions() {
        if (location.hash === '#connect') connect.open = true;
    }
    window.addEventListener('hashchange', openRuntimeInstructions);
    openRuntimeInstructions();
}

if (element('dashboard')) {
    const action = element('action');
    const result = element('result');
    const error = element('error');
    let next = null;
    const stages = {
        ready: {
            step: 'test', title: 'Regression test', action: 'Run regression test', next: 'test',
            instruction: 'Add a test for an order of exactly $50 and run the test suite.',
            result: 'Ready to run the test suite',
        },
        red: {
            step: 'fix', title: 'Apply the fix', action: 'Apply fix and rerun', next: 'fix',
            instruction: 'Include orders at the $50 threshold, then rerun the same tests.',
            result: 'Regression test failed at exactly $50',
        },
        green: {
            step: 'review', title: 'Review the patch', action: 'Inspect Git diff',
            instruction: 'Check the threshold change and the new regression test before a merge.',
            result: 'All 3 tests passed',
        },
    };

    function render(state) {
        const stage = stages[state.phase];
        next = stage.next;
        element('activity-title').textContent = stage.title;
        element('step-copy').textContent = stage.instruction;
        action.textContent = stage.action;
        result.textContent = stage.result;
        result.dataset.phase = state.phase;
        for (const step of ['test', 'fix', 'review']) {
            const item = element(`step-${step}`);
            if (step === stage.step) item.setAttribute('aria-current', 'step');
            else item.removeAttribute('aria-current');
        }
        element('test-worker').textContent = state.red ? 'Reproduced the bug at exactly $50.' : 'Ready to test the $50 boundary.';
        element('fix-worker').textContent = state.green ? 'Applied the fix. All tests passed.'
            : state.red ? 'Ready to fix the threshold.' : 'Waiting for the failing test.';
        for (const report of ['red', 'green']) {
            const panel = element(`${report}-report`);
            panel.hidden = !state[report];
            panel.open = state.phase === report;
            element(report).textContent = state[report];
        }
        element('diff-empty').hidden = Boolean(state.diff);
        const diff = element('diff');
        diff.hidden = !state.diff;
        diff.replaceChildren();
        if (state.diff) {
            for (const line of state.diff.trimEnd().split('\n')) {
                const row = document.createElement('span');
                row.className = line.startsWith('+++') || line.startsWith('---') ? 'metadata'
                    : line.startsWith('+') ? 'addition' : line.startsWith('-') ? 'deletion'
                    : line.startsWith('@@') ? 'hunk' : 'context-line';
                row.textContent = `${line}\n`;
                diff.append(row);
            }
        }
    }

    async function update(step) {
        action.disabled = true;
        error.hidden = true;
        try {
            const response = await fetch(`/api/${step || 'state'}`, { method: step ? 'POST' : 'GET' });
            if (!response.ok) throw new Error(await response.text() || 'Reload the page to sign in again.');
            render(await response.json());
        } catch (problem) {
            error.textContent = problem.message;
            error.hidden = false;
            if (!step) {
                next = 'reload';
                action.textContent = 'Reload dashboard';
                result.textContent = 'Could not load the demo';
            }
        } finally {
            action.disabled = false;
            if (step) action.focus();
        }
    }

    action.addEventListener('click', () => {
        if (next === 'reload') location.reload();
        else if (next) update(next);
        else element('review-title').focus();
    });
    update();
}
