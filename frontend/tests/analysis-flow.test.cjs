const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {
	CURRENT_INTERPRETATION_VERSION,
	isCurrentInterpretation,
	buildConfirmationPayload,
	sameInterpretationSnapshot,
	formatServerError,
} = require('../scripts/analysis-flow.js');

const frontend = path.resolve(__dirname, '..');

function pollingHarness(fetchHandler) {
	class Element {
		constructor(tagName = 'div') {
			this.tagName = tagName; this.children = []; this.dataset = {}; this.listeners = {};
			this._textContent = ''; this.hidden = false; this.disabled = false; this.open = false;
		}
		set textContent(value) { this.children = []; this._textContent = String(value ?? ''); }
		get textContent() { return this._textContent + this.children.map(item => item.textContent).join(''); }
		append(...items) { for (const item of items) this.children.push(item); }
		replaceChildren(...items) { this.children = []; this._textContent = ''; this.append(...items); }
		addEventListener(name, callback) { this.listeners[name] = callback; }
		querySelectorAll() { return []; }
		setAttribute(name, value) { this[name] = value; if (name === 'class') this.className = value; }
		setAttributeNS(_namespace, name, value) { this[name] = value; }
		focus() {}
		showModal() { this.open = true; }
		close() { this.open = false; }
		scrollIntoView() {}
	}
	const elements = new Map();
	const dispatched = [];
	const documentListeners = {};
	const document = {
		getElementById(id) { if (!elements.has(id)) elements.set(id, new Element()); return elements.get(id); },
		createElement(tagName) { return new Element(tagName); },
		createElementNS(_namespace, tagName) { return new Element(tagName); },
		querySelectorAll() { return []; },
		addEventListener(name, callback) { (documentListeners[name] ||= []).push(callback); },
		dispatchEvent(event) { dispatched.push(event); for (const callback of documentListeners[event.type] || []) callback(event); },
	};
	let nextTimerId = 1;
	const timers = new Map();
	const setTimeout = (callback, delay) => {
		const id = nextTimerId++;
		timers.set(id, { callback, delay });
		return id;
	};
	const clearTimeout = id => timers.delete(id);
	const window = {
		REALITYLENS_API_BASE: 'https://realitylens.test',
		RealityLensAnalysisFlow: require('../scripts/analysis-flow.js'),
		RealityLensResultSummary: require('../scripts/result-summary.js'),
		location: { replace() {} },
	};
	const storedValues = new Map([['realitylens_access_token', 'test-access-token']]);
	const sessionStorage = {
		getItem: key => storedValues.get(key) ?? null,
		setItem: (key, value) => storedValues.set(key, String(value)),
		removeItem: key => storedValues.delete(key),
	};
	vm.runInNewContext(fs.readFileSync(path.join(frontend, 'scripts/auth-session.js'), 'utf8'), { window, sessionStorage, document, fetch: fetchHandler });
	const sourcePath = path.join(frontend, 'scripts/analysis.js');
	const original = fs.readFileSync(sourcePath, 'utf8');
	const source = original.replace(
		'queryForm.addEventListener(\'submit\', runUnderstanding);',
		"window.__pollTest = { setJobId: setCurrentJobId, refreshJobStatus, resetNewAnalysisWorkspace, currentJobId: () => currentJobId, pollActive: () => jobPollTimer !== null };\n\t\tqueryForm.addEventListener('submit', runUnderstanding);",
	);
	assert.notEqual(source, original, 'polling test hook insertion point should exist');
	class CustomEvent { constructor(type, options) { this.type = type; this.detail = options.detail; } }
	vm.runInNewContext(source, {
		window, document, CustomEvent,
		fetch: fetchHandler,
		sessionStorage,
		setTimeout, clearTimeout, Date, Intl, console,
	});
	return { window, document, elements, timers, storedValues, dispatched, getElement: id => document.getElementById(id), polling: window.__pollTest };
}

const apiResponse = data => ({ ok: true, status: 200, json: async () => ({ data }) });
const jobStatus = (status, attempt_count = 1) => ({ status, attempt_count });
const flushPromises = () => new Promise(resolve => global.setImmediate(resolve));

test('only the current version for the unchanged query can be confirmed', () => {
	const interpreted = {
		original_query: 'SpaceX owner',
		interpretation_version: CURRENT_INTERPRETATION_VERSION,
		subjects: [{ name: 'SpaceX', subject_type: 'company_or_brand', aliases: ['Space X'] }],
	};
	assert.equal(CURRENT_INTERPRETATION_VERSION, '6.2');
	assert.equal(isCurrentInterpretation(interpreted, 'SpaceX owner'), true);
	assert.equal(isCurrentInterpretation({ ...interpreted, interpretation_version: '6.1' }, 'SpaceX owner'), false);
	assert.equal(isCurrentInterpretation(interpreted, 'SpaceX launch'), false);
	assert.equal(isCurrentInterpretation(null, 'SpaceX owner'), false);
});

test('confirmation uses the interpreted subject snapshot and keeps owner as query wording', () => {
	const interpreted = {
		original_query: 'SpaceX owner',
		interpretation_version: CURRENT_INTERPRETATION_VERSION,
		subjects: [{ name: 'SpaceX', subject_type: 'company_or_brand', aliases: ['Space X'] }],
	};
	const payload = buildConfirmationPayload(interpreted, 'SpaceX owner', {
		intent: 'company_reputation',
		subjects: [{
			name: 'SpaceX', subject_type: 'company_or_brand', aliases: ['Space X'],
			context: null, aspects: [],
		}],
		context: null, aspects: [], time_period: null,
	});
	assert.equal(payload.original_query, 'SpaceX owner');
	assert.equal(payload.interpretation_version, '6.2');
	assert.deepEqual(payload.subjects[0], {
		name: 'SpaceX', subject_type: 'company_or_brand', aliases: ['Space X'],
		context: null, aspects: [],
	});
	assert.throws(() => buildConfirmationPayload(interpreted, 'SpaceX launch', {
		intent: 'company_reputation', subjects: [], aspects: [],
	}), /out of date/);
});

test('confirmation preserves an explicitly user-reviewed person subject', () => {
	const interpreted = {
		original_query: 'SpaceX owner',
		interpretation_version: CURRENT_INTERPRETATION_VERSION,
		subjects: [{ name: 'SpaceX', subject_type: 'company_or_brand', aliases: ['Space X'] }],
	};
	const payload = buildConfirmationPayload(interpreted, 'SpaceX owner', {
		intent: 'public_opinions',
		subjects: [{ name: 'Elon Musk', subject_type: 'person', aliases: [], context: null, aspects: [] }],
		context: null, aspects: [], time_period: null,
	});
	assert.deepEqual(payload.subjects[0], {
		name: 'Elon Musk', subject_type: 'person', aliases: [], context: null, aspects: [],
	});
});

test('saved draft must match the confirmed subject and version', () => {
	const confirmed = {
		original_query: 'SpaceX owner', intent: 'company_reputation',
		subjects: [{
			name: 'SpaceX', subject_type: 'company_or_brand', aliases: ['Space X'],
			confidence: 0.88, context: null, aspects: [],
		}], comparison_relationships: [], context: null, aspects: [],
		time_period: null, interpretation_version: '6.2',
	};
	assert.equal(sameInterpretationSnapshot(confirmed, structuredClone(confirmed)), true);
	const stale = structuredClone(confirmed);
	stale.subjects[0].name = 'spacex owner';
	stale.subjects[0].subject_type = 'person';
	assert.equal(sameInterpretationSnapshot(stale, confirmed), false);
});

test('validation errors name the missing confirmation field', () => {
	assert.equal(formatServerError({ error: {
		message: 'Request validation failed.',
		details: [{ field: 'body.interpretation_version', message: 'Field required' }],
	} }, 'Fallback'), 'Request validation failed. interpretation_version: Field required');
});

test('workspace loads the analysis-flow guard before the analysis controller', () => {
	const html = fs.readFileSync(path.join(frontend, 'dashboard.html'), 'utf8');
	assert.ok(html.indexOf('scripts/analysis-flow.js') < html.indexOf('scripts/analysis.js'));
	const source = fs.readFileSync(path.join(frontend, 'scripts/analysis.js'), 'utf8');
	assert.match(source, /analysisFlow\.buildConfirmationPayload\(interpretation/);
	assert.match(source, /analysisFlow\.isCurrentInterpretation\(interpretation, queryInput\.value\)/);
	assert.match(source, /sameInterpretationSnapshot\(/);
	assert.match(source, /understandingRequestId \+= 1/);
	assert.match(source, /const activeQuery = interpretation\?\.original_query \?\? pendingUnderstandingQuery/);
	assert.match(source, /statusTag\.dataset\.status = status/);
	assert.match(source, /resultData\.simulated === true/);
	assert.match(source, /coverage_status === 'partial'/);
	assert.match(source, /coverage_status === 'unavailable'/);
	assert.match(source, /addResultMetric\(list, 'Irrelevant records'/);
	assert.match(source, /\['wikipedia', 'Wikipedia background'\]/);
});

test('advanced multilingual sentiment is selectable, persisted, and rendered separately', () => {
	const html = fs.readFileSync(path.join(frontend, 'dashboard.html'), 'utf8');
	const source = fs.readFileSync(path.join(frontend, 'scripts/analysis.js'), 'utf8');
	assert.match(html, /name="analysis" value="multilingual_sentiment_analysis"/);
	assert.match(html, /Advanced Multilingual Sentiment Analysis \(Indic 36M\)/);
	assert.match(source, /'multilingual_sentiment_analysis'\]\s*\.filter\(value => checked\.has\(value\)\)/);
	assert.match(source, /youtube_indic_sentiment/);
	assert.match(source, /diagnostic_code/);
	assert.match(source, /language_counts/);
});

test('all six RSS result types have dedicated analysis-card rendering branches', () => {
	const source = fs.readFileSync(path.join(frontend, 'scripts/analysis.js'), 'utf8');
	for (const resultType of [
		'news_rss_sentiment', 'news_rss_engagement_unavailable', 'news_rss_topic',
		'news_rss_aspect_sentiment', 'news_rss_coverage', 'news_rss_trend',
	]) assert.ok(source.includes(`type === '${resultType}'`) || source.includes(`type === '${resultType}' ||`), `${resultType} rendering branch is missing`);
	assert.match(source, /statusLabels\[status\] \|\| status\.replaceAll\('_', ' '\)/);
	assert.match(source, /Samples: \$\{displayNumber\(metadata\.sample_count\)\}/);
	assert.match(source, /Coverage: \$\{String\(metadata\.coverage \|\| 'unavailable'\)/);
	assert.match(source, /Limitations: \$\{metadata\.limitations\.map/);
});

test('RSS coverage rendering includes date buckets, granularity, and missing publishers', () => {
	const source = fs.readFileSync(path.join(frontend, 'scripts/analysis.js'), 'utf8');
	const start = source.indexOf("} else if (type === 'news_rss_coverage') {");
	const end = source.indexOf("} else if (type === 'news_rss_trend'", start);
	assert.ok(start >= 0 && end > start);
	const coverageBranch = source.slice(start, end);
	assert.match(coverageBranch, /result\.missing_publisher_count/);
	assert.match(coverageBranch, /result\.date_granularity/);
	assert.match(coverageBranch, /result\.date_buckets \|\| \[\]/);
	assert.match(coverageBranch, /bucket\.period_start/);
	assert.match(coverageBranch, /bucket\.article_count/);
});

test('RSS topic trend series display their topic ID and leave other series unchanged', () => {
	const source = fs.readFileSync(path.join(frontend, 'scripts/analysis.js'), 'utf8');
	assert.match(source, /item\.metric === 'topic_article_count' && item\.topic_id/);
	assert.match(source, /topic \$\{item\.topic_id\}/);
	assert.match(source, /const topicLabel = item\.metric === 'topic_article_count'/);
});

test('RSS unavailable engagement and aspect results explain unavailability without invented metrics', () => {
	const source = fs.readFileSync(path.join(frontend, 'scripts/analysis.js'), 'utf8');
	const engagementStart = source.indexOf("} else if (type === 'news_rss_engagement_unavailable') {");
	const engagementEnd = source.indexOf("} else if (type === 'news_rss_topic'", engagementStart);
	const engagementBranch = source.slice(engagementStart, engagementEnd);
	assert.match(engagementBranch, /result\.unavailable_reason === 'rss_feeds_do_not_provide_audience_engagement_metrics'/);
	assert.match(engagementBranch, /RSS feeds do not provide audience engagement metrics\./);
	assert.doesNotMatch(engagementBranch, /like_count|comment_count|view_count|mean_likes|mean_comments|mean_views/);

	const aspectStart = source.indexOf("} else if (type === 'news_rss_aspect_sentiment'");
	const aspectEnd = source.indexOf("} else if (type === 'youtube_engagement')", aspectStart);
	const aspectBranch = source.slice(aspectStart, aspectEnd);
	assert.match(aspectBranch, /status === 'unavailable'/);
	assert.match(aspectBranch, /No aspect sentiment observations are available\./);
	const unavailableBlock = aspectBranch.slice(aspectBranch.indexOf("if (status === 'unavailable')"), aspectBranch.indexOf('} else {'));
	assert.doesNotMatch(unavailableBlock, /addSentimentMetrics|distribution|positive|neutral|negative/);
});

test('RSS changes preserve YouTube-specific rendering branches', () => {
	const source = fs.readFileSync(path.join(frontend, 'scripts/analysis.js'), 'utf8');
	assert.match(source, /type === 'youtube_engagement'/);
	assert.match(source, /type === 'news_rss_trend' \|\| type === 'youtube_trend'/);
	assert.match(source, /\['Views', 'view_count', 'count'\]/);
});

test('polling stops immediately for completed and failed jobs', async () => {
	let resultResolve;
	const calls = [];
	let status = 'pending';
	const harness = pollingHarness(async url => {
		calls.push(url);
		if (url.endsWith('/result')) return new Promise(resolve => { resultResolve = resolve; });
		const responseStatus = status;
		status = 'completed';
		return apiResponse(jobStatus(responseStatus));
	});
	harness.polling.setJobId('job-terminal');
	await harness.polling.refreshJobStatus();
	assert.equal(harness.timers.size, 1);
	const current = harness.polling.refreshJobStatus();
	await flushPromises();
	assert.equal(harness.timers.size, 0, 'completed state clears a previously scheduled poll before result loading');
	assert.equal(harness.polling.pollActive(), false);
	resultResolve(apiResponse({ result_data: { analysis_results: [] } }));
	await current;
	assert.deepEqual(calls.map(url => url.split('/').at(-1)), ['job-terminal', 'job-terminal', 'result']);

	status = 'pending';
	const failedHarness = pollingHarness(async () => apiResponse(jobStatus(status)));
	failedHarness.polling.setJobId('job-failed');
	await failedHarness.polling.refreshJobStatus();
	assert.equal(failedHarness.timers.size, 1);
	status = 'failed';
	await failedHarness.polling.refreshJobStatus();
	assert.equal(failedHarness.timers.size, 0);
	assert.equal(failedHarness.polling.pollActive(), false);
	assert.equal(failedHarness.elements.get('resultsStatusTag').textContent, 'Failed');
	assert.match(failedHarness.elements.get('resultsStateMessage').textContent, /processing error/i);
});

test('awaiting_execution remains in the five-second polling cycle', async () => {
	const harness = pollingHarness(async () => apiResponse(jobStatus('awaiting_execution')));
	harness.polling.setJobId('job-queued');
	await harness.polling.refreshJobStatus();
	assert.equal(harness.timers.size, 1);
	assert.equal([...harness.timers.values()][0].delay, 5000);
	assert.equal(harness.elements.get('jobStatusValue').textContent, 'awaiting_execution');
	assert.equal(harness.elements.get('resultsStatusTag').textContent, 'Processing');
	assert.match(harness.elements.get('resultsStateMessage').textContent, /Analysis is in progress/);
});

test('manual and automatic refreshes for one job share an in-flight request', async () => {
	let resolveStatus;
	let calls = 0;
	const harness = pollingHarness(async () => {
		calls += 1;
		return new Promise(resolve => { resolveStatus = resolve; });
	});
	harness.polling.setJobId('job-overlap');
	const automatic = harness.polling.refreshJobStatus(true);
	const manual = harness.polling.refreshJobStatus(false);
	assert.equal(calls, 1);
	resolveStatus(apiResponse(jobStatus('running')));
	await Promise.all([automatic, manual]);
	assert.equal(calls, 1);
	assert.equal(harness.timers.size, 1);
});

test('stale status responses from an earlier job cannot update the current job UI', async () => {
	let resolveOld;
	const calls = [];
	const harness = pollingHarness(url => {
		calls.push(url);
		if (url.endsWith('/job-old')) return new Promise(resolve => { resolveOld = resolve; });
		return Promise.resolve(apiResponse(jobStatus('running', 2)));
	});
	harness.polling.setJobId('job-old');
	const oldRequest = harness.polling.refreshJobStatus();
	harness.polling.setJobId('job-current');
	await harness.polling.refreshJobStatus();
	resolveOld(apiResponse(jobStatus('completed', 99)));
	await oldRequest;
	assert.equal(harness.elements.get('jobStatusValue').textContent, 'running');
	assert.equal(harness.elements.get('jobAttemptCount').textContent, 'Attempt 2');
	assert.deepEqual(calls.map(url => url.split('/').at(-1)), ['job-old', 'job-current']);
	assert.equal(harness.timers.size, 1);
});

test('polling continues through dashboard navigation without creating duplicate timers', async () => {
	const dashboardSource = fs.readFileSync(path.join(frontend, 'scripts/dashboard.js'), 'utf8');
	const showViewStart = dashboardSource.indexOf('function showView(');
	const showViewEnd = dashboardSource.indexOf('function bindWorkspaceEvents()', showViewStart);
	const showViewSource = dashboardSource.slice(showViewStart, showViewEnd);
	assert.match(showViewSource, /homeView\.hidden = currentView !== 'home'/);
	assert.match(showViewSource, /newAnalysisView\.hidden = !isAnalysis/);
	assert.match(showViewSource, /historyView\.hidden = !isHistory/);
	assert.match(showViewSource, /settingsView\.hidden = !isSettings/);
	assert.doesNotMatch(showViewSource, /jobPollTimer|refreshJobStatus|setTimeout|clearTimeout/);
	let calls = 0;
	const harness = pollingHarness(async () => {
		calls += 1;
		return apiResponse(jobStatus('running'));
	});
	harness.polling.setJobId('job-navigation');
	await harness.polling.refreshJobStatus();
	assert.equal(harness.timers.size, 1);
	// Dashboard navigation hides the analysis workspace; polling is page-scoped,
	// so hiding the view must neither cancel nor recreate its one scheduled timer.
	harness.getElement('new-analysis').hidden = true;
	harness.getElement('home').hidden = false;
	const [timerId, timer] = [...harness.timers.entries()][0];
	harness.timers.delete(timerId);
	timer.callback();
	await flushPromises();
	await flushPromises();
	assert.equal(calls, 2);
	assert.equal(harness.timers.size, 1);
	assert.equal([...harness.timers.values()][0].delay, 5000);
	harness.getElement('new-analysis').hidden = false;
	harness.getElement('home').hidden = true;
	assert.equal(harness.timers.size, 1, 'returning to analysis does not create a second poll timer');
});

test('status errors keep the existing manual retry path and do not leave a poll timer', async () => {
	let shouldFail = true;
	const harness = pollingHarness(async () => {
		if (shouldFail) throw new Error('offline');
		return apiResponse(jobStatus('pending'));
	});
	harness.polling.setJobId('job-retry');
	await harness.polling.refreshJobStatus();
	assert.equal(harness.elements.get('resultsStatusTag').textContent, 'Status error');
	assert.equal(harness.elements.get('retryResults').hidden, false);
	assert.equal(harness.timers.size, 0);
	shouldFail = false;
	await harness.polling.refreshJobStatus();
	assert.equal(harness.elements.get('jobStatusValue').textContent, 'pending');
	assert.equal(harness.timers.size, 1);
});

test('only genuine authentication errors clear the session from analysis requests', async () => {
	const invalid = pollingHarness(async () => ({
		ok: false, status: 401, json: async () => ({ error: { code: 'invalid_token', message: 'expired' } }),
	}));
	invalid.polling.setJobId('job-invalid-token');
	await invalid.polling.refreshJobStatus();
	assert.equal(invalid.storedValues.has('realitylens_access_token'), false);

	const unrelated = pollingHarness(async () => ({
		ok: false, status: 401, json: async () => ({ error: { code: 'http_401', message: 'not an auth failure' } }),
	}));
	unrelated.polling.setJobId('job-unrelated-401');
	await unrelated.polling.refreshJobStatus();
	assert.equal(unrelated.storedValues.get('realitylens_access_token'), 'test-access-token');
});

test('completed job fetch renders all RSS results and preserves YouTube cards', async () => {
	class Element {
		constructor(tagName = 'div') {
			this.tagName = tagName;
			this.children = [];
			this.dataset = {};
			this.listeners = {};
			this._textContent = '';
			this.hidden = false;
		}
		set textContent(value) { this.children = []; this._textContent = String(value ?? ''); }
		get textContent() { return this._textContent + this.children.map(item => item.textContent).join(''); }
		append(...items) { for (const item of items) this.children.push(item); }
		replaceChildren(...items) { this.children = []; this._textContent = ''; this.append(...items); }
		addEventListener(name, callback) { this.listeners[name] = callback; }
		querySelectorAll() { return []; }
		setAttribute(name, value) { this[name] = value; if (name === 'class') this.className = value; }
		setAttributeNS(_namespace, name, value) { this[name] = value; }
		focus() {}
		scrollIntoView() {}
	}

	const elements = new Map();
	const document = {
		getElementById(id) {
			if (!elements.has(id)) elements.set(id, new Element());
			return elements.get(id);
		},
		createElement(tagName) { return new Element(tagName); },
		createElementNS(_namespace, tagName) { return new Element(tagName); },
		querySelectorAll() { return []; },
		addEventListener() {},
	};
	const sentinelTitle = 'RAW RSS SENTINEL ARTICLE TITLE';
	const sentinelSummary = 'RAW RSS SENTINEL ARTICLE SUMMARY';
	const metadata = (status, coverage, sample_count, limitations = []) => ({
		subject_index: 0, subject_name: 'SpaceX', status, coverage, sample_count, limitations,
	});
	const trendPoints = [
		{ bucket_start: '2026-12-01T00:00:00Z', bucket_end: '2026-12-02T00:00:00Z', sample_count: 2, article_count: 1, value: 1 },
	];
	const analysisResults = [
		{ result_type: 'news_rss_sentiment', source: 'news_rss', analysis: 'sentiment_analysis', metadata: metadata('success', 'complete', 6, ['summary_only']), distribution: { positive_count: 4, neutral_count: 1, negative_count: 1, positive_share: 4 / 6, neutral_share: 1 / 6, negative_share: 1 / 6 } },
		{ result_type: 'news_rss_engagement_unavailable', source: 'news_rss', analysis: 'engagement_analysis', metadata: metadata('unavailable', 'unavailable', 0, ['metrics_not_provided_by_source']), unavailable_reason: 'rss_feeds_do_not_provide_audience_engagement_metrics' },
		{ result_type: 'news_rss_topic', source: 'news_rss', analysis: 'topic_analysis', metadata: metadata('success', 'complete', 6, ['summary_only']), topics: [{ topic_id: 'topic_0123456789abcdef', sample_count: 3, sample_share: 0.5 }] },
		{ result_type: 'news_rss_aspect_sentiment', source: 'news_rss', analysis: 'aspect_based_sentiment', metadata: metadata('unavailable', 'unavailable', 0, ['summary_only']), aspects: [] },
		{ result_type: 'news_rss_coverage', source: 'news_rss', analysis: 'coverage_analysis', metadata: metadata('success', 'complete', 6), dated_article_count: 6, missing_timestamp_count: 0, missing_publisher_count: 0, duplicate_count: 0, empty_count: 0, irrelevant_count: 0, date_granularity: 'day', date_buckets: [{ period_start: '2026-12-01', article_count: 2 }], publishers: [{ publisher_name: 'Example Publisher', article_count: 6, article_share: 1 }] },
		{ result_type: 'news_rss_trend', source: 'news_rss', analysis: 'trend_analysis', metadata: metadata('success', 'complete', 6, ['sampled_data_not_population']), granularity: 'day', missing_timestamp_count: 0, series: [
			{ metric: 'coverage_article_count', direction: 'stable', points: trendPoints },
			{ metric: 'topic_article_count', topic_id: 'topic_abcdef0123456789', direction: 'increasing', points: trendPoints },
		] },
		{ result_type: 'youtube_engagement', source: 'youtube', analysis: 'engagement_analysis', metadata: metadata('success', 'complete', 1), videos_with_views: 1, videos_with_likes: 1, videos_with_comments: 1, videos_with_like_rate: 1, videos_with_comment_rate: 1, videos_with_interaction_rate: 1, mean_views: 42, mean_likes: 7, mean_comments: 3, mean_likes_per_100_views: 16.67, mean_comments_per_100_views: 7.14, mean_interactions_per_100_views: 23.81, videos: [{ video_ordinal: 1, view_count: 100, like_count: 10, comment_count: 5, likes_per_100_views: 10, comments_per_100_views: 5, interactions_per_100_views: 15 }] },
		{ result_type: 'youtube_sentiment', source: 'youtube', analysis: 'sentiment_analysis', metadata: metadata('partial', 'partial', 5, ['small_sample']), distribution: { positive_count: 4, negative_count: 1, neutral_count: 0, positive_share: 0.8, negative_share: 0.2, neutral_share: 0 }, chart_distribution: { denominator: 5, unit: 'percent', categories: [{ label: 'positive', count: 4, percentage: 80 }, { label: 'negative', count: 1, percentage: 20 }, { label: 'neutral', count: 0, percentage: 0 }] }, per_video: [{ video_id: 'video-a', distribution: { denominator: 2, categories: [{ label: 'positive', count: 2, percentage: 100 }, { label: 'negative', count: 0, percentage: 0 }, { label: 'neutral', count: 0, percentage: 0 }] } }], processing_summary: { records_seen: 11, scored_count: 5, uncertain_count: 2, excluded_count: 2, unsupported_count: 1, failed_count: 0, unscored_count: 1, relevance_counts: { direct: 6, contextual: 2, uncertain: 2, irrelevant: 1 }, exclusion_counts: [{ reason: 'language_uncertain', count: 2 }] } },
		{ result_type: 'youtube_topic', source: 'youtube', analysis: 'topic_analysis', metadata: metadata('partial', 'partial', 5, ['small_sample']), topics: [{ topic_id: 'topic_abcdef0123456789', label: 'Palace Lights', sample_count: 3, sample_share: 0.6, comment_ids: ['c1', 'c2', 'c3'] }], unassigned_count: 2, unassigned_comment_ids: ['c4', 'c5'], exclusions: [{ reason: 'language_uncertain', count: 1 }] },
	];
	const metric = (value, unit = 'count', availability = 'available', reason = null) => ({ value, unit, availability, reason });
	analysisResults[6].overall_metrics = { views: metric(1000), likes: metric(120), total_video_comments: metric(300), total_interactions: metric(420), engagement_rate_percent: metric(42, 'percent'), collected_comments: metric(11) };
	analysisResults[6].videos[0] = { video_ordinal: 1, video_id: 'video-a', retrieved_at: '2026-12-02T12:00:00Z', view_count: 100, like_count: 10, comment_count: 30, likes_per_100_views: 10, comments_per_100_views: 30, interactions_per_100_views: 40, metrics: { views: metric(100), likes: metric(10), total_video_comments: metric(30), total_interactions: metric(40), engagement_rate_percent: metric(40, 'percent'), collected_comments: metric(11) } };
	const unavailableMetric = reason => metric(null, 'count', 'unavailable', reason);
	analysisResults.push(
		{ result_type: 'youtube_sentiment', source: 'youtube', analysis: 'sentiment_analysis', metadata: metadata('unavailable', 'unavailable', 0), distribution: null, chart_distribution: null, per_video: [], processing_summary: { records_seen: 11, scored_count: 0, uncertain_count: 0, excluded_count: 0, unsupported_count: 0, failed_count: 0, unscored_count: 11, relevance_counts: { direct: 0, contextual: 0, uncertain: 0, irrelevant: 0 }, exclusion_counts: [] } },
		{ result_type: 'youtube_engagement', source: 'youtube', analysis: 'engagement_analysis', metadata: metadata('unavailable', 'unavailable', 0), videos: [], overall_metrics: { views: unavailableMetric('missing_source_metric'), likes: unavailableMetric('missing_source_metric'), total_video_comments: unavailableMetric('missing_source_metric'), total_interactions: unavailableMetric('missing_source_metric'), engagement_rate_percent: metric(null, 'percent', 'unavailable', 'missing_source_metric'), collected_comments: unavailableMetric('collected_comments_not_provided') }, videos_with_views: 0, videos_with_likes: 0, videos_with_comments: 0, videos_with_like_rate: 0, videos_with_comment_rate: 0, videos_with_interaction_rate: 0 },
		{ result_type: 'youtube_topic', source: 'youtube', analysis: 'topic_analysis', metadata: metadata('unavailable', 'unavailable', 0), topics: [], unassigned_count: 0, unassigned_comment_ids: [], exclusions: [] },
	);
	const resultData = {
		selected_sources: ['youtube', 'news_rss'],
		source_outcomes: { youtube: { status: 'success', records_seen: 1, records_used: 1, error_codes: [] }, news_rss: { status: 'success', records_seen: 6, records_used: 6, error_codes: [] } },
		analysis_results: analysisResults,
		_test_transient_source_record: { title: sentinelTitle, description: sentinelSummary },
		coverage_status: 'complete', comparison_ready: false, comparative_summary: null,
	};
	const calls = [];
	const fetch = async (url, options) => {
		calls.push({ url, options });
		const payload = url.endsWith('/api/v1/analyses/job-rss')
			? { data: { status: 'completed', attempt_count: 1, completed_at: '2026-12-03T12:00:00Z' } }
			: { data: { id: 'result-id', job_id: 'job-rss', result_data: resultData, created_at: '2026-12-03T12:00:00Z' } };
		return { ok: true, status: 200, json: async () => payload };
	};
	const window = {
		REALITYLENS_API_BASE: 'https://realitylens.test',
		RealityLensAnalysisFlow: require('../scripts/analysis-flow.js'),
		RealityLensResultSummary: require('../scripts/result-summary.js'),
		location: { replace() {} },
	};
	const sourcePath = path.join(frontend, 'scripts/analysis.js');
	const source = fs.readFileSync(sourcePath, 'utf8').replace(
		'queryForm.addEventListener(\'submit\', runUnderstanding);',
		"window.__analysisTest = { setJobId(value) { currentJobId = value; }, setConfiguration(value) { currentJobConfiguration = value; }, refreshJobStatus, renderResultData };\n\t\tqueryForm.addEventListener('submit', runUnderstanding);",
	);
	assert.notEqual(source, fs.readFileSync(sourcePath, 'utf8'), 'test hook insertion point should exist');
	vm.runInNewContext(source, {
		window, document, fetch,
		sessionStorage: { getItem: key => key === 'realitylens_access_token' ? 'test-access-token' : null, removeItem() {} },
		setTimeout: () => 1, clearTimeout() {}, Date, Intl, console,
	});

	window.__analysisTest.setJobId('job-rss');
	await window.__analysisTest.refreshJobStatus();

	assert.deepEqual(calls.map(call => call.url), [
		'https://realitylens.test/api/v1/analyses/job-rss',
		'https://realitylens.test/api/v1/analyses/job-rss/result',
	]);
	assert.ok(calls.every(call => call.options.headers.Authorization === 'Bearer test-access-token'));
	const sourceResults = elements.get('sourceResults');
	assert.equal(sourceResults.children.length, 2);
	const [youtubeGroup, rssGroup] = sourceResults.children;
	const rssCards = rssGroup.children.filter(child => child.className === 'analysis-result-card');
	const youtubeCards = youtubeGroup.children.filter(child => child.className === 'analysis-result-card');
	assert.equal(rssCards.length, 6);
	assert.equal(youtubeCards.length, 6);
	const rssText = rssCards.map(card => card.textContent).join('\n');
	assert.match(rssText, /Date granularityday/);
	assert.match(rssText, /Publication date .*2/);
	assert.match(rssText, /topic article count.*topic topic_abcdef0123456789 directionincreasing/);
	assert.match(rssText, /RSS feeds do not provide audience engagement metrics\./);
	assert.match(rssText, /No aspect sentiment observations are available\./);
	assert.doesNotMatch(rssCards[1].textContent, /likes|comments|views|per 100/i);
	assert.doesNotMatch(rssCards[3].textContent, /Positive count|Neutral count|Negative count/);
	const youtubeText = youtubeCards.map(card => card.textContent).join('\n');
	assert.match(youtubeText, /Mean views42/);
	assert.match(youtubeText, /Sentiment distribution/);
	assert.match(youtubeText, /Per-video sentiment comparison/);
	assert.match(youtubeText, /Collected comments11/);
	assert.match(youtubeText, /Relevant comments \(direct \+ contextual\)8/);
	assert.match(youtubeText, /Uncertain comments2/);
	assert.match(youtubeText, /Excluded comments2/);
	assert.match(youtubeText, /Successfully scored comments5/);
	assert.match(youtubeText, /Palace Lights · frequency3/);
	assert.match(youtubeText, /Unassigned eligible comments2/);
	assert.match(youtubeText, /Overall Total video comments300/);
	assert.match(youtubeText, /Overall Collected comments for analysis11/);
	assert.match(youtubeText, /Video video-a: Total video comments30/);
	assert.match(youtubeText, /Video video-a: Engagement rate40.00%/);
	assert.doesNotMatch(youtubeText, /No comments were successfully scored; sentiment charts are unavailable\./);
	assert.doesNotMatch(youtubeText, /Overall ViewsUnavailable \(missing source metric\)/);
	assert.doesNotMatch(youtubeText, /Overall Collected comments for analysisUnavailable/);
	assert.doesNotMatch(youtubeText, /Topic groupsUnavailable/);
	assert.doesNotMatch(youtubeText, /c1|c2|c3/);
	assert.equal(elements.get('resultsStatusTag').textContent, 'Partially Completed');
	assert.match(youtubeText, /Insufficient data to generate reliable results\./);
	const unavailableSentiment = youtubeCards.find(card => card.children.some(child => child.className === 'result-status' && child.dataset.status === 'unavailable'));
	assert.ok(unavailableSentiment);
	assert.equal(unavailableSentiment.children.some(child => child.className === 'metric-list'), false);
	assert.equal(unavailableSentiment.children.some(child => child.tagName === 'svg'), false);
	const allSvg = [];
	const visit = node => { if (node.tagName === 'svg') allSvg.push(node); for (const child of node.children || []) visit(child); };
	visit(youtubeGroup);
	assert.ok(allSvg.some(svg => svg['aria-label'] === 'Sentiment percentages among successfully scored comments'));
	assert.ok(allSvg.some(svg => svg['aria-label'] === 'Sentiment percentages by video among successfully scored comments'));
	assert.ok(allSvg.some(svg => svg.children.some(child => child.tagName === 'rect' && child.className === 'result-chart-bar result-chart-positive')));
	assert.doesNotMatch(sourceResults.textContent, new RegExp(`${sentinelTitle}|${sentinelSummary}`));

	window.__analysisTest.setConfiguration({
		analyses: { sentiment_enabled: true, engagement_enabled: true, optional_analyses: ['topic_analysis'] },
	});
	window.__analysisTest.renderResultData({
		selected_sources: ['youtube', 'news_rss'],
		source_outcomes: {
			youtube: { status: 'success', records_seen: 2, records_used: 2, error_codes: [] },
			news_rss: { status: 'unavailable', records_seen: 0, records_used: 0, error_codes: ['policy_blocked'] },
		},
		analysis_results: [{
			result_type: 'youtube_sentiment', source: 'youtube', analysis: 'sentiment_analysis',
			metadata: metadata('success', 'complete', 2),
			distribution: { positive_count: 1, neutral_count: 1, negative_count: 0, positive_share: 0.5, neutral_share: 0.5, negative_share: 0 },
		}],
		coverage_status: 'partial',
		coverage_note: 'Source coverage is incomplete; do not treat this as a complete comparison.',
		comparative_summary: {
			summary_text: 'Available results remain visible.',
			generation_method: 'rule_based', status: 'fallback', fallback_reason: 'provider_failure',
		},
	});
	assert.equal(elements.get('resultsStatusTag').textContent, 'Partially Completed');
	assert.equal(elements.get('resultsStateMessage').textContent, 'AI Summary is currently unavailable. Other analysis results remain available.');
	assert.match(elements.get('resultComparisonNote').textContent, /Source comparison: Unavailable/);
	const missingSourceCard = elements.get('sourceResults').children[1].children.find(child => child.className === 'analysis-result-card');
	assert.match(missingSourceCard.textContent, /This analysis is unavailable due to source usage restrictions\./);
	assert.equal(elements.get('sourceResults').children[0].children.length, 4);

	const localResultPath = path.resolve(frontend, '../backend/temp/pipeline/datasets/youtube_mysore_palace_dashboard_validation/analysis_job_result.json');
	const localResult = JSON.parse(fs.readFileSync(localResultPath, 'utf8'));
	window.__analysisTest.renderResultData(localResult);
	const localYouTube = elements.get('sourceResults').children[0];
	const localCards = localYouTube.children.filter(child => child.className === 'analysis-result-card');
	assert.equal(localCards.length, 3);
	const localText = localCards.map(card => card.textContent).join('\n');
	assert.match(localText, /cbx-indic-sentiment-classifier-36M-v0.1/);
	assert.match(localText, /Sentiment distribution/);
	assert.match(localText, /Per-video sentiment comparison/);
	assert.match(localText, /Collected comments/);
	assert.match(localText, /Overall Engagement rate/);
	assert.match(localText, /Unassigned eligible comments/);
	assert.match(localText, /frequency/);
	assert.doesNotMatch(localText, /Very nice, Thanks for sharing/);

	window.__analysisTest.setConfiguration({
		analyses: { sentiment_enabled: true, engagement_enabled: false, optional_analyses: ['topic_analysis'] },
	});
	window.__analysisTest.renderResultData({
		selected_sources: ['youtube'],
		source_outcomes: { youtube: { status: 'success', records_seen: 3, records_used: 3, error_codes: [] } },
		analysis_results: [{
			result_type: 'youtube_sentiment', source: 'youtube', analysis: 'sentiment_analysis',
			metadata: metadata('success', 'complete', 3),
			distribution: { positive_count: 2, neutral_count: 1, negative_count: 0, positive_share: 2 / 3, neutral_share: 1 / 3, negative_share: 0 },
		}],
		coverage_status: 'complete',
		comparative_summary: null,
	});
	assert.equal(elements.get('resultsStatusTag').textContent, 'Partially Completed');
	const youtubeCardsAfterMissingModule = elements.get('sourceResults').children[0].children
		.filter(child => child.className === 'analysis-result-card');
	assert.equal(youtubeCardsAfterMissingModule.length, 2);
	assert.match(youtubeCardsAfterMissingModule[0].textContent, /Positive count2/);
	assert.match(youtubeCardsAfterMissingModule[1].textContent, /Topic analysis/i);
	assert.match(youtubeCardsAfterMissingModule[1].textContent, /No analysis result was returned for this source/);
});


test('completed job closes the progress modal and announces the result transition', async () => {
	const result = { schema_version: 1, selected_sources: ['youtube'], analysis_results: [], source_outcomes: {}, coverage_status: 'unavailable', coverage_note: 'No usable required-source records were collected; no comparison is available.', comparative_summary: null, source_comparisons: [] };
	const harness = pollingHarness(async url => url.endsWith('/result')
		? apiResponse({ result_data: result })
		: apiResponse({ ...jobStatus('completed'), completed_at: '2026-12-05T00:00:00Z' }));
	harness.polling.setJobId('job-complete');
	harness.getElement('progressDialog').showModal();
	await harness.polling.refreshJobStatus();
	assert.equal(harness.getElement('progressDialog').open, false);
	assert.equal(harness.getElement('analysisResults').hidden, false);
	assert.ok(harness.dispatched.some(event => event.type === 'realitylens:analysis-complete' && event.detail.jobId === 'job-complete'));
});

test('starting a new analysis clears a previously completed result workspace', async () => {
	const result = { selected_sources: [], source_outcomes: {}, analysis_results: [], coverage_status: 'unavailable', comparative_summary: null };
	const harness = pollingHarness(async url => url.endsWith('/result')
		? apiResponse({ result_data: result })
		: apiResponse(jobStatus('completed')));
	harness.polling.setJobId('job-previous');
	await harness.polling.refreshJobStatus();
	assert.equal(harness.polling.currentJobId(), 'job-previous');
	assert.equal(harness.getElement('analysisResults').hidden, false);
	harness.document.dispatchEvent(new (class { constructor() { this.type = 'realitylens:new-analysis'; this.detail = {}; } })());
	assert.equal(harness.polling.currentJobId(), null);
	assert.equal(harness.getElement('analysisResults').hidden, true);
	assert.equal(harness.getElement('resultsStatusTag').textContent, 'Queued');
});

