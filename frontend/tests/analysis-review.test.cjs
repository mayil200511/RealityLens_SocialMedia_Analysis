const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const analysisFlow = require('../scripts/analysis-flow.js');

const script = fs.readFileSync(path.resolve(__dirname, '../scripts/analysis.js'), 'utf8');

class Element {
	constructor(tagName = 'div', id = '') {
		this.tagName = tagName.toLowerCase();
		this.id = id;
		this.children = [];
		this.dataset = {};
		this.listeners = {};
		this.attributes = {};
		this.value = '';
		this.textContent = '';
		this.innerHTML = '';
		this.className = '';
		this.hidden = false;
		this.disabled = false;
		this.checked = false;
		this.open = false;
	}

	addEventListener(name, callback) { this.listeners[name] = callback; }
	append(...items) { this.children.push(...items); }
	appendChild(item) { this.append(item); }
	replaceChildren(...items) { this.children = [...items]; }
	setAttribute(name, value) { this.attributes[name] = value; }
	focus() {}
	reportValidity() { return true; }
	showModal() { this.open = true; }
	close() { this.open = false; }
	scrollIntoView() {}

	querySelector(selector) {
		return this.querySelectorAll(selector)[0] || null;
	}

	querySelectorAll(selector) {
		const found = [];
		const matches = element => {
			const field = selector.match(/^\[data-field="([^"]+)"\]$/);
			if (field) return element.dataset.field === field[1];
			if (selector === '[data-subject]') return element.dataset.subject === 'true';
			if (selector === 'legend') return element.tagName === 'legend';
			if (selector === '.remove-subject') return element.className === 'remove-subject';
			return false;
		};
		const visit = element => {
			for (const child of element.children) {
				if (matches(child)) found.push(child);
				visit(child);
			}
		};
		visit(this);
		return found;
	}

	async click() {
		if (!this.disabled && this.listeners.click) return this.listeners.click({ preventDefault() {} });
	}
	async submit() {
		if (this.listeners.submit) return this.listeners.submit({ preventDefault() {} });
	}
	input() { if (this.listeners.input) this.listeners.input({ target: this }); }
}

function makeWorkspace(intent = 'company_reputation', fetchOverride = null) {
	const elements = new Map();
	const getElementById = id => {
		if (!elements.has(id)) elements.set(id, new Element('div', id));
		return elements.get(id);
	};
	const sources = [
		{ value: 'youtube', checked: true }, { value: 'news_rss', checked: true },
	];
	const analyses = [
		{ value: 'sentiment_analysis', checked: true }, { value: 'engagement_analysis', checked: true },
	];
	const queryResult = {
		original_query: 'SpaceX owner', intent,
		intended_question: 'SpaceX owner',
		subjects: [{
			name: 'SpaceX', subject_type: 'company_or_brand', aliases: ['Space X'],
			confidence: 0.88, context: null, aspects: [],
		}],
		context: null, aspects: [], comparison_relationships: [], time_period: null,
		interpretation_version: '6.2', recommended_analyses: [], enabled_analyses: [],
		confidence: 0.88, ambiguities: [], clarification_required: intent === 'unknown',
		clarification_questions: intent === 'unknown' ? ['Choose an intent.'] : [],
		confirmation_required: true,
	};
	const calls = [];
	const document = {
		getElementById,
		createElement: tag => new Element(tag),
		querySelectorAll(selector) {
			if (selector === 'input[name="source"]:checked') return sources;
			if (selector === 'input[name="analysis"]:checked') return analyses;
			return [];
		},
		addEventListener() {},
	};
	const window = { REALITYLENS_API_BASE: '', RealityLensAnalysisFlow: analysisFlow, location: { replace() {} } };
	const context = {
		window,
		document,
		sessionStorage: { getItem: () => 'test-token', removeItem() {} },
		fetch: async (url, options) => {
			calls.push({ url, method: options.method, body: options.body ? JSON.parse(options.body) : undefined });
			const result = fetchOverride ? await fetchOverride(url, options, queryResult) : queryResult;
			return result?.json ? result : { ok: true, status: 200, json: async () => ({ data: result }) };
		},
		Intl,
		Date,
		URL,
		setTimeout: () => 1,
		clearTimeout() {},
	};
	vm.runInNewContext(script, context);
	getElementById('queryInput').value = 'SpaceX owner';
	return { elements, getElementById, calls };
}

test('current query understanding opens the editable confirmation modal automatically', async () => {
	const { getElementById, calls } = makeWorkspace();
	await getElementById('queryForm').submit();
	assert.equal(getElementById('confirmationDialog').open, true);
	assert.equal(getElementById('confirmInterpretation').disabled, false);
	assert.equal(calls.length, 1);
	assert.equal(calls[0].url, '/api/v1/query-understanding');
});

test('confirmation summary uses the interpreted subject and current configuration state', async () => {
	const { getElementById } = makeWorkspace();
	await getElementById('queryForm').submit();
	const summary = getElementById('confirmationSummary');
	const text = summary.children.map(row => row.children.map(child => child.textContent).join(': ')).join('\n');
	assert.match(getElementById('confirmationQuestion').textContent, /Research question: SpaceX owner/);
	assert.match(text, /Intent: Company reputation/);
	assert.match(text, /Subjects: SpaceX \(Company or brand\)/);
	assert.match(text, /Overall context: None provided/);
	assert.match(text, /Time period: Not specified/);
	assert.match(text, /Selected sources: YouTube, News RSS/);
	assert.match(text, /Selected analyses: Sentiment, Engagement/);
	assert.match(text, /YouTube limitation: YouTube collection remains subject to verified policy approval/);
});

test('clarification-required interpretation opens the modal and blocks invalid confirmation', async () => {
	const { getElementById, calls } = makeWorkspace('unknown');
	await getElementById('queryForm').submit();
	assert.equal(getElementById('confirmationDialog').open, true);
	assert.equal(getElementById('confirmInterpretation').disabled, true);
	assert.match(getElementById('confirmationStatus').textContent, /Choose a specific intent/);
	assert.equal(calls.length, 1);
});

test('editing the research question closes review and requires a fresh interpretation', async () => {
	const { getElementById, calls } = makeWorkspace();
	await getElementById('queryForm').submit();
	const query = getElementById('queryInput');
	query.value = 'SpaceX launch';
	query.input();
	assert.equal(getElementById('interpretationEditor').hidden, true);
	assert.equal(getElementById('confirmationDialog').open, false);
	assert.equal(calls.length, 1);
});


test('one confirmation click persists the draft, starts it once and opens indeterminate progress', async () => {
	let draftAttempts = 0;
	const { getElementById, calls } = makeWorkspace('company_reputation', async (url, options, queryResult) => {
		if (url.endsWith('/query-understanding')) return queryResult;
		if (url.endsWith('/query-understanding/confirm')) return { confirmed_interpretation: queryResult, collection_started: false };
		if (url.endsWith('/users/me/settings')) return { preferences: { youtube_sampling: { max_relevant_videos: 5, comments_per_video: 100, max_target_comments: 500 } } };
		if (url.endsWith('/analysis-drafts') && options.method === 'POST') {
			draftAttempts += 1;
			return { id: 'draft-1', revision: 1, expires_at: '2026-12-06T00:00:00Z', configuration: { ...options.body ? JSON.parse(options.body).configuration : {}, youtube_sampling: { max_relevant_videos: 5, comments_per_video: 100, max_target_comments: 500 } } };
		}
		if (url.endsWith('/analysis-drafts/draft-1/start')) return { job_id: 'job-1', status: 'pending' };
		if (url.endsWith('/analyses/job-1')) return { status: 'pending', attempt_count: 1, created_at: '2026-12-05T00:00:00Z' };
		throw new Error(`Unexpected request: ${options.method} ${url}`);
	});
	await getElementById('queryForm').submit();
	assert.equal(getElementById('confirmationDialog').open, true);
	const editor = getElementById('interpretationEditor');
	assert.ok(getElementById('confirmationBody').children.includes(editor));
	const confirm = getElementById('confirmInterpretation');
	const first = confirm.click();
	const duplicate = confirm.click();
	await Promise.all([first, duplicate]);
	assert.equal(calls.filter(call => call.url.endsWith('/query-understanding/confirm')).length, 1);
	assert.equal(draftAttempts, 1);
	assert.equal(calls.filter(call => call.url.endsWith('/analysis-drafts/draft-1/start')).length, 1);
	assert.equal(getElementById('progressDialog').open, true);
	assert.match(getElementById('progressStatus').textContent, /Waiting for a worker/);
	assert.equal(getElementById('confirmationDialog').open, false);
});

test('draft creation failure can be retried without reconfirming interpretation', async () => {
	let draftAttempts = 0;
	let confirmAttempts = 0;
	const { getElementById, calls } = makeWorkspace('company_reputation', async (url, options, queryResult) => {
		if (url.endsWith('/query-understanding')) return queryResult;
		if (url.endsWith('/query-understanding/confirm')) { confirmAttempts += 1; return { confirmed_interpretation: queryResult, collection_started: false }; }
		if (url.endsWith('/users/me/settings')) return { preferences: { youtube_sampling: { max_relevant_videos: 5, comments_per_video: 100, max_target_comments: 500 } } };
		if (url.endsWith('/analysis-drafts') && options.method === 'POST') {
			draftAttempts += 1;
			if (draftAttempts === 1) return { ok: false, status: 503, json: async () => ({ error: { message: 'Draft service unavailable' } }) };
			return { id: 'draft-2', revision: 1, expires_at: '2026-12-06T00:00:00Z', configuration: { ...JSON.parse(options.body).configuration, youtube_sampling: { max_relevant_videos: 5, comments_per_video: 100, max_target_comments: 500 } } };
		}
		if (url.endsWith('/analysis-drafts/draft-2/start')) return { job_id: 'job-2', status: 'pending' };
		if (url.endsWith('/analyses/job-2')) return { status: 'pending', attempt_count: 1 };
		throw new Error(`Unexpected request: ${options.method} ${url}`);
	});
	await getElementById('queryForm').submit();
	await getElementById('confirmInterpretation').click();
	assert.equal(confirmAttempts, 1);
	assert.equal(getElementById('confirmationDialog').open, true);
	assert.match(getElementById('confirmationStatus').textContent, /could not be completed|unavailable/i);
	await getElementById('confirmInterpretation').click();
	assert.equal(confirmAttempts, 1);
	assert.equal(draftAttempts, 2);
	assert.equal(calls.filter(call => call.url.endsWith('/analysis-drafts/draft-2/start')).length, 1);
	assert.equal(getElementById('progressDialog').open, true);
});
