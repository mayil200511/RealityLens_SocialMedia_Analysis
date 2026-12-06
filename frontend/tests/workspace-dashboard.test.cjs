const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

class Element {
	constructor(tagName = 'div', dataset = {}) {
		this.tagName = tagName.toLowerCase(); this.dataset = dataset; this.children = []; this.listeners = {};
		this.attributes = {}; this.classList = { contains: () => false, add() {}, remove() {}, toggle() {} };
		this.hidden = false; this.disabled = false; this.textContent = ''; this.value = ''; this.checked = false;
		this.className = ''; this.type = ''; this.name = ''; this.min = ''; this.step = '';
	}
	addEventListener(name, callback) { this.listeners[name] = callback; }
	append(...items) { this.children.push(...items); }
	replaceChildren(...items) { this.children = [...items]; this.textContent = ''; }
	setAttribute(name, value) { this.attributes[name] = value; }
	getAttribute(name) { return this.attributes[name] ?? null; }
	removeAttribute(name) { delete this.attributes[name]; }
	focus() {}
	get elements() {
		const find = (node, name) => {
			for (const child of node.children) {
				if (child?.name === name) return child;
				if (child && typeof child === 'object') { const nested = find(child, name); if (nested) return nested; }
			}
			return null;
		};
		return { namedItem: name => find(this, name) };
	}
	get textContentValue() { return this.textContent + this.children.map(child => typeof child === 'string' ? child : child?.textContentValue || child?.textContent || '').join(''); }
}

function harness(fetchOverride = null) {
	const elements = new Map(); const documentEvents = {}; const dispatched = []; const calls = [];
	const make = (id, dataset = {}) => { const item = new Element('div', dataset); elements.set(id, item); return item; };
	const homeNav = new Element('a', { view: 'home' });
	const analysisNav = new Element('a', { view: 'new-analysis' });
	const settingsNav = new Element('a', { view: 'settings' });
	const profileName = new Element(); const profileEmail = new Element();
	const token = 'test-token';
	const sampling = { max_relevant_videos: 5, comments_per_video: 100, max_target_comments: 500 };
	const prefs = { youtube_sampling: { ...sampling }, analysis: { sentiment_enabled: true, engagement_enabled: true, optional_techniques: {
		keyword_extraction: false, topic_identification: true, aspect_based_sentiment: false, emotion_analysis: false, trend_analysis: true, text_similarity: false,
	} } };
	const jobs = [
		{ id: '123e4567-e89b-12d3-a456-426614174000', query: 'Public views of electric vehicles', confirmed_query: null, status: 'completed', created_at: '2026-12-01T10:00:00Z', configuration_snapshot: { interpretation: { subjects: [{ name: 'Electric vehicles' }] } } },
		{ id: '223e4567-e89b-12d3-a456-426614174000', query: 'Current transport study', confirmed_query: null, status: 'running', created_at: '2026-12-02T10:00:00Z' },
		{ id: '323e4567-e89b-12d3-a456-426614174000', query: 'Archived mobility report', confirmed_query: null, status: 'failed', created_at: '2026-12-03T10:00:00Z' },
	];
	const fetch = async (url, options = {}) => {
		calls.push({ url: String(url), options });
		if (fetchOverride) return fetchOverride(String(url), options);
		if (String(url).endsWith('/users/me')) return response({ name: 'Researcher Example', email: 'researcher@example.test', is_verified: true });
		if (String(url).endsWith('/analyses?limit=5&offset=0')) return response({ items: jobs.slice(0, 5), limit: 5, offset: 0 });
		if (String(url).endsWith('/analyses?limit=50&offset=0')) return response({ items: jobs, limit: 50, offset: 0 });
		if (String(url).endsWith('/users/me/settings') && options.method === 'GET') return response({ preferences: prefs });
		if (String(url).endsWith('/users/me/settings') && options.method === 'PUT') {
			const body = JSON.parse(options.body); Object.assign(prefs.youtube_sampling, body.youtube_sampling); Object.assign(prefs.analysis, body.analysis);
			return response({ preferences: prefs });
		}
		throw new Error(`Unexpected request: ${options.method} ${url}`);
	};
	const document = {
		getElementById(id) { return elements.get(id) || make(id); },
		createElement(tag) { return new Element(tag); },
		createTextNode(value) { return String(value); },
		querySelectorAll(selector) {
			if (selector === '.nav a[data-view], .nav a[data-drawer]' || selector === '.nav a[data-view]') return [homeNav, analysisNav, settingsNav];
			if (selector === '[data-profile-name]') return [profileName];
			if (selector === '[data-profile-email]') return [profileEmail];
			return [];
		},
		addEventListener(name, callback) { documentEvents[name] = callback; },
		dispatchEvent(event) { dispatched.push(event); documentEvents[event.type]?.(event); },
	};
	const layout = make('layout'); layout.classList.contains = () => false;
	const authGuard = make('authGuard'); const home = make('home'); const analysis = make('new-analysis');
	const history = make('history'); const settings = make('settings');
	const historyStatus = make('historyStatus'); const historyList = make('historyList');
	const historyLoadMore = make('historyLoadMore');
	const settingsStatus = make('settingsStatus'); const settingsContent = make('settingsContent');
	const profileToggle = make('profileToggle'); profileToggle.setAttribute = Element.prototype.setAttribute;
	const profileMenu = make('profileMenu'); const logout = make('logoutButton');
	const logoutError = make('logoutError');
	const all = { layout, authGuard, home, analysis, history, settings, historyStatus, historyList, historyLoadMore, settingsStatus, settingsContent, profileToggle, profileMenu, logout, logoutError };
	for (const [id, value] of Object.entries(all)) elements.set(id, value);
	const window = {
		REALITYLENS_API_BASE: 'https://realitylens.test',
		RealityLensAuthSession: { TOKEN_KEY: 'realitylens_access_token', getAccessToken: () => token, fetchAuthenticated: fetch },
		location: { href: 'https://realitylens.test/dashboard.html', replace() {} },
		history: { replaceState(_state, _title, url) { window.location.href = String(url); } },
		addEventListener() {},
	};
	const sessionStorage = { getItem: key => key === 'realitylens_access_token' ? token : null, removeItem() {} };
	class CustomEvent { constructor(type, options) { this.type = type; this.detail = options?.detail; } }
	vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../scripts/dashboard.js'), 'utf8'), {
		window, document, sessionStorage, fetch, CustomEvent,
		matchMedia: () => ({ matches: false }), Date, Intl, URL, URLSearchParams, setTimeout, clearTimeout,
	});
	return { elements, document, window, dispatched, calls, homeNav, analysisNav, settingsNav, prefs };
}

test('Home recent activity and History use real API records and restore the selected job route', async () => {
	const app = harness();
	await new Promise(resolve => setImmediate(resolve));
	const recent = app.elements.get('homeRecentAnalyses');
	assert.equal(recent.children.length, 3);
	assert.match(recent.children[0].textContentValue, /Electric vehicles/);
	assert.ok(app.calls.some(call => call.url.endsWith('/analyses?limit=5&offset=0')));
	app.elements.get('recentViewAll').listeners.click();
	await new Promise(resolve => setImmediate(resolve));
	assert.equal(app.elements.get('history').hidden, false);
	assert.equal(app.elements.get('historyList').children.length, 3);
	assert.match(app.elements.get('historyList').children[0].textContentValue, /Electric vehicles/);
	const open = app.elements.get('historyList').children[0].children.find(child => child.tagName === 'button');
	open.listeners.click();
	const restored = app.dispatched.find(event => event.type === 'realitylens:restore-analysis');
	assert.equal(restored.detail.jobId, '123e4567-e89b-12d3-a456-426614174000');
	assert.match(app.window.location.href, /view=new-analysis/);
});

test('Recent Analyses expands independently, shows all job outcomes, searches and opens saved jobs', async () => {
	const app = harness();
	await new Promise(resolve => setImmediate(resolve));
	const toggle = app.elements.get('recentToggle');
	toggle.listeners.click();
	await new Promise(resolve => setImmediate(resolve));
	assert.equal(toggle.getAttribute('aria-expanded'), 'true');
	assert.equal(app.elements.get('recentPanel').hidden, false);
	const list = app.elements.get('recentList');
	assert.equal(list.children.length, 3);
	assert.match(list.children[0].textContentValue, /Completed/);
	assert.match(list.children[1].textContentValue, /Processing/);
	assert.match(list.children[2].textContentValue, /Failed/);
	assert.ok(app.calls.some(call => call.url.endsWith('/analyses?limit=50&offset=0')));

	const search = app.elements.get('recentSearch');
	search.value = 'Archived';
	search.listeners.input();
	assert.equal(list.children.length, 1);
	list.children[0].listeners.click();
	const restored = app.dispatched.find(event => event.type === 'realitylens:restore-analysis');
	assert.equal(restored.detail.jobId, '323e4567-e89b-12d3-a456-426614174000');
	search.value = '';
	search.listeners.input();
	app.document.dispatchEvent({ type: 'realitylens:analysis-complete', detail: {
		jobId: '123e4567-e89b-12d3-a456-426614174000', outcome: 'Partially Completed',
	} });
	await new Promise(resolve => setImmediate(resolve));
	const partiallyCompleted = app.elements.get('recentList').children.find(item => item.textContentValue.includes('Electric vehicles'));
	assert.match(partiallyCompleted.textContentValue, /Partially Completed/);
});

test('Settings reads supported preferences and saves only the backend settings contract', async () => {
	const app = harness();
	await new Promise(resolve => setImmediate(resolve));
	app.settingsNav.listeners.click({ preventDefault() {} });
	await new Promise(resolve => setImmediate(resolve));
	assert.equal(app.elements.get('settings').hidden, false);
	const container = app.elements.get('settingsContent');
	const form = container.children.find(child => child.className === 'settings-form');
	assert.ok(form);
	assert.equal(form.id, 'settingsForm');
	assert.equal(app.elements.get('settingsSaveButton').disabled, false);
	assert.equal(form.elements.namedItem('max_relevant_videos').value, '5');
	assert.equal(form.elements.namedItem('topic_identification').checked, true);
	form.elements.namedItem('max_relevant_videos').value = '4';
	await form.listeners.submit({ preventDefault() {} });
	const saved = app.calls.find(call => call.options.method === 'PUT' && call.url.endsWith('/users/me/settings'));
	assert.ok(saved);
	const payload = JSON.parse(saved.options.body);
	assert.equal(payload.youtube_sampling.max_relevant_videos, 4);
	assert.equal(payload.analysis.optional_techniques.topic_identification, true);
	assert.equal(Object.hasOwn(payload.analysis.optional_techniques, 'multilingual_sentiment_analysis'), false);
});

test('Settings save failures remain visible and leave the top save control retryable', async () => {
	const settingsPreferences = {
		youtube_sampling: { max_relevant_videos: 5, comments_per_video: 100, max_target_comments: 500 },
		analysis: { sentiment_enabled: true, engagement_enabled: true, optional_techniques: { topic_identification: true } },
	};
	const app = harness(async (url, options) => {
		if (url.endsWith('/users/me')) return response({ name: 'Researcher Example', email: 'researcher@example.test', is_verified: true });
		if (url.endsWith('/users/me/settings') && options.method === 'GET') return response({ preferences: settingsPreferences });
		if (url.endsWith('/users/me/settings') && options.method === 'PUT') {
			return { ok: false, status: 503, json: async () => ({ error: { message: 'Settings could not be saved.' } }) };
		}
		throw new Error(`Unexpected request: ${options.method} ${url}`);
	});
	await new Promise(resolve => setImmediate(resolve));
	app.settingsNav.listeners.click({ preventDefault() {} });
	await new Promise(resolve => setImmediate(resolve));
	const form = app.elements.get('settingsContent').children[0];
	await form.listeners.submit({ preventDefault() {} });
	assert.match(form.children.at(-1).textContent, /could not be saved/i);
	assert.equal(app.elements.get('settingsSaveButton').disabled, false);
});

function response(data) { return { ok: true, status: 200, json: async () => ({ data }) }; }

test('sidebar order, recent-list scrolling and Settings save placement stay stable', () => {
	const html = fs.readFileSync(path.join(__dirname, '../dashboard.html'), 'utf8');
	const css = fs.readFileSync(path.join(__dirname, '../styles/dashboard.css'), 'utf8');
	const primaryNav = html.match(/<nav class="nav"[\s\S]*?<\/nav>/)[0];
	assert.deepEqual([...primaryNav.matchAll(/data-view="([^"]+)"/g)].map(match => match[1]), ['home', 'new-analysis', 'settings']);
	assert.ok(html.indexOf('data-view="settings"') < html.indexOf('class="sidebar-recent"'));
	assert.match(html, /id="recentToggle"[^>]*aria-controls="recentPanel"/);
	assert.match(css, /\.recent-list\s*\{[^}]*max-height:[^}]*overflow-y:\s*auto/s);
	assert.match(css, /\.settings-heading\s*\{[^}]*position:\s*sticky/s);
	assert.match(html, /id="settingsSaveButton"[^>]*form="settingsForm"/);
	assert.doesNotMatch(html, /workspace-settings-panel|Save preferences/);
});


test('landing navigation is minimal and has one primary workspace action', () => {
	const html = fs.readFileSync(path.join(__dirname, '../index.html'), 'utf8');
	assert.match(html, /href="#about">About</);
	assert.match(html, /href="#sources">Sources</);
	assert.match(html, /href="auth\.html">Sign In</);
	assert.equal((html.match(/Open Workspace/g) || []).length, 1);
	assert.doesNotMatch(html, /href="#services"|button-secondary|Explore source|View workspace/);
});

test('logout failure restores the button and shows an accessible retry message', async () => {
	const app = harness(async (url, options) => {
		if (url.endsWith('/users/me')) {
			return { ok: true, status: 200, json: async () => ({ data: { name: 'Researcher Example', email: 'researcher@example.test', is_verified: true } }) };
		}
		if (url.endsWith('/auth/logout')) {
			return { ok: false, status: 503, json: async () => ({ error: { message: 'Logout unavailable' } }) };
		}
		throw new Error(`Unexpected request: ${options.method} ${url}`);
	});
	await new Promise(resolve => setImmediate(resolve));
	const logout = app.elements.get('logoutButton');
	await logout.listeners.click();
	assert.equal(logout.disabled, false);
	const logoutError = app.elements.get('logoutError');
	assert.equal(logoutError.hidden, false);
	assert.match(logoutError.textContent, /retry/i);
});

test('workspace dialogs, responsive rules and accessible controls preserve the research UI contract', () => {
	const html = fs.readFileSync(path.join(__dirname, '../dashboard.html'), 'utf8');
	const dashboardCss = fs.readFileSync(path.join(__dirname, '../styles/dashboard.css'), 'utf8');
	const analysisCss = fs.readFileSync(path.join(__dirname, '../styles/analysis.css'), 'utf8');
	const dashboardJs = fs.readFileSync(path.join(__dirname, '../scripts/dashboard.js'), 'utf8');
	const ids = [...html.matchAll(/\bid="([^"]+)"/g)].map(match => match[1]);
	assert.equal(new Set(ids).size, ids.length, 'DOM IDs must remain unique for script bindings');
	assert.match(html, /id="queryInput"/);
	assert.match(html, /id="interpretationEditor"/);
	assert.match(html, /id="confirmationDialog"/);
	assert.match(html, /id="progressDialog"/);
	assert.match(html, /role="progressbar"[^>]*aria-valuetext="Progress is indeterminate"/);
	assert.doesNotMatch(html, /aria-valuenow=/);
	assert.match(dashboardCss, /@media \(max-width: 650px\)/);
	assert.match(dashboardCss, /@media \(prefers-reduced-motion: reduce\)/);
	assert.match(dashboardCss, /button:focus-visible/);
	assert.match(html, /id="history"/);
	assert.match(html, /id="settings"/);
	assert.doesNotMatch(html, /workspaceDrawer|drawerBackdrop|drawerClose/);
	assert.match(html, />Start Analysis<\/button>/);
	assert.doesNotMatch(html, /Confirm &amp; Start Analysis|reviewConfirmation/);
	assert.match(dashboardCss, /#0B1020|--navy:\s*#0B1020/);
	assert.match(analysisCss, /65fr\) minmax\(280px, 35fr\)/);
	assert.match(dashboardJs, /\.nav a\[data-view\]/);
	assert.doesNotMatch(html, /Total revenue|Active users|Revenue overview|Payment received/);
});
