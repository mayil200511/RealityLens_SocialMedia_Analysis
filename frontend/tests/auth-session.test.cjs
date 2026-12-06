const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const frontend = path.resolve(__dirname, '..');

function loadSession(sharedStorage = new Map(), options = {}) {
	const redirects = [];
	const sessionStorage = {
		getItem: key => sharedStorage.get(key) ?? null,
		setItem: (key, value) => sharedStorage.set(key, String(value)),
		removeItem: key => sharedStorage.delete(key),
	};
	const window = { REALITYLENS_API_BASE: options.apiBase || '', location: { pathname: options.pathname || '/dashboard.html', replace: value => redirects.push(value) } };
	const document = { cookie: options.cookie === undefined ? 'realitylens_csrf=csrf-value' : options.cookie };
	vm.runInNewContext(fs.readFileSync(path.join(frontend, 'scripts/auth-session.js'), 'utf8'), {
		window, sessionStorage, document, fetch: options.fetchImpl || globalThis.fetch,
		navigator: options.navigator,
	});
	return { session: window.RealityLensAuthSession, sessionStorage, redirects, sharedStorage };
}

test('access token remains available to a refreshed page in the same tab', () => {
	const storage = new Map();
	const firstPage = loadSession(storage);
	firstPage.sessionStorage.setItem(firstPage.session.TOKEN_KEY, 'valid-access');
	const refreshedPage = loadSession(storage);
	assert.equal(refreshedPage.session.getAccessToken(), 'valid-access');
	assert.deepEqual(refreshedPage.redirects, []);
});

test('only explicit invalid-session API errors invalidate the current token', () => {
	const { session } = loadSession();
	assert.equal(session.isInvalidSessionResponse({ status: 500 }, { error: { code: 'invalid_token' } }), false);
	assert.equal(session.isInvalidSessionResponse({ status: 401 }, { error: { code: 'http_401' } }), false);
	assert.equal(session.isInvalidSessionResponse({ status: 401 }, { error: { code: 'invalid_token' } }), true);
	assert.equal(session.isInvalidSessionResponse({ status: 401 }, { error: { code: 'not_authenticated' } }), true);
});

test('stale auth failures cannot clear a newer token and concurrent failures redirect once', () => {
	const context = loadSession();
	const { session, sessionStorage, redirects } = context;
	sessionStorage.setItem(session.TOKEN_KEY, 'new-sign-in');
	assert.equal(session.handleInvalidSession({ status: 401 }, { error: { code: 'invalid_token' } }, 'old-sign-in'), false);
	assert.equal(session.getAccessToken(), 'new-sign-in');
	assert.equal(session.handleInvalidSession({ status: 401 }, { error: { code: 'invalid_token' } }, 'new-sign-in'), true);
	assert.equal(session.handleInvalidSession({ status: 401 }, { error: { code: 'not_authenticated' } }, 'new-sign-in'), false);
	assert.equal(session.getAccessToken(), null);
	assert.deepEqual(redirects, ['auth.html']);
});

test('auth page routes a stored session to the dashboard for one authoritative check', () => {
	function bootAuth(fetchImpl) {
		const redirects = [];
		const listeners = {};
		const element = () => ({ hidden: false, textContent: '', classList: { toggle() {} }, addEventListener(name, cb) { listeners[name] = cb; }, setAttribute() {}, querySelector() { return null; } });
		const elements = new Map();
		const document = {
			body: element(),
			querySelectorAll() { return []; },
			getElementById(id) { if (!elements.has(id)) elements.set(id, element()); return elements.get(id); },
		};
		const storage = new Map([['realitylens_access_token', 'stored-token']]);
		const sessionStorage = {
			getItem: key => storage.get(key) ?? null,
			setItem: (key, value) => storage.set(key, String(value)),
			removeItem: key => storage.delete(key),
		};
		const window = { REALITYLENS_API_BASE: 'https://realitylens.test', location: { replace: value => redirects.push(value) } };
		const helperSource = fs.readFileSync(path.join(frontend, 'scripts/auth-session.js'), 'utf8');
		vm.runInNewContext(helperSource, { window, sessionStorage });
		vm.runInNewContext(fs.readFileSync(path.join(frontend, 'scripts/auth.js'), 'utf8'), {
			window, document, sessionStorage, fetch: fetchImpl, FormData: class {},
		});
		return { redirects, sessionStorage, listeners };
	}
	let calls = 0;
	const restored = bootAuth(async () => { calls += 1; throw new Error('should be checked only by the dashboard'); });
	assert.deepEqual(restored.redirects, ['dashboard.html']);
	assert.equal(restored.sessionStorage.getItem('realitylens_access_token'), 'stored-token');
	assert.equal(calls, 0);
});

test('dashboard restores validated view and analysis job only after session validation', async () => {
	class Element {
		constructor(dataset = {}) {
			this.dataset = dataset; this.hidden = false; this.disabled = false; this.classList = {
				contains: () => false, add() {}, remove() {}, toggle() {},
			}; this.listeners = {}; this.textContent = ''; this.children = [];
		}
		append(...items) { this.children.push(...items); }
		replaceChildren(...items) { this.children = [...items]; }
		addEventListener(name, callback) { this.listeners[name] = callback; }
		setAttribute() {}
		removeAttribute() {}
		querySelectorAll() { return []; }
	}
	const byId = new Map();
	const homeNav = new Element({ view: 'home' });
	const analysisNav = new Element({ view: 'new-analysis' });
	const profileName = new Element();
	const profileEmail = new Element();
	const events = {};
	const dispatched = [];
	const restoredAfterAuth = [];
	const document = {
		createElement() { return new Element(); },
		getElementById(id) { if (!byId.has(id)) byId.set(id, new Element()); return byId.get(id); },
		querySelectorAll(selector) {
			if (selector === '.nav a[data-view]' || selector === '.nav a[data-view], .nav a[data-drawer]') return [homeNav, analysisNav];
			if (selector === '[data-profile-name]') return [profileName];
			if (selector === '[data-profile-email]') return [profileEmail];
			return [];
		},
		addEventListener(name, callback) { events[name] = callback; },
		dispatchEvent(event) { dispatched.push(event); if (event.type === 'realitylens:restore-analysis') restoredAfterAuth.push(authResolved); events[event.type]?.(event); },
	};
	const originalUrl = 'https://realitylens.test/dashboard.html?view=new-analysis&job_id=123e4567-e89b-12d3-a456-426614174000';
	const historyCalls = [];
	const fetchCalls = [];
	const window = {
		REALITYLENS_API_BASE: 'https://realitylens.test',
		location: { href: originalUrl, replace(url) { historyCalls.push(['redirect', url]); } },
		history: { replaceState(_state, _title, url) { historyCalls.push(['route', String(url)]); } },
		addEventListener() {},
	};
	const authValues = new Map([['realitylens_access_token', 'valid-token']]);
	const sessionStorage = { getItem: key => authValues.get(key) ?? null, removeItem: key => authValues.delete(key) };
	const matchMedia = () => ({ matches: false });
	class CustomEvent { constructor(type, options) { this.type = type; this.detail = options.detail; } }
	let authResolved = false;
	vm.runInNewContext(fs.readFileSync(path.join(frontend, 'scripts/dashboard.js'), 'utf8'), {
		window, document, sessionStorage, matchMedia, CustomEvent,
		fetch: async (url, options) => { authResolved = true; fetchCalls.push({ url, options }); return { ok: true, status: 200, json: async () => ({ data: { name: 'Test User', email: 'test@example.com', is_verified: true } }) }; },
		Intl, Date, URL, URLSearchParams, setTimeout, clearTimeout,
	});
	await new Promise(resolve => setImmediate(resolve));
	assert.equal(authResolved, true);
	assert.equal(byId.get('new-analysis').hidden, false);
	assert.equal(byId.get('home').hidden, true);
	assert.equal(profileName.textContent, 'Test User');
	const restored = dispatched.find(event => event.type === 'realitylens:restore-analysis');
	assert.equal(restored.detail.jobId, '123e4567-e89b-12d3-a456-426614174000');
	assert.deepEqual(restoredAfterAuth, [true]);
	assert.equal(new URL(originalUrl).searchParams.get('view'), 'new-analysis');
	assert.equal(new URL(originalUrl).searchParams.get('job_id'), restored.detail.jobId);
	homeNav.listeners.click({ preventDefault() {} });
	const changedUrl = new URL(historyCalls.find(call => call[0] === 'route')[1]);
	assert.equal(changedUrl.searchParams.get('view'), 'home');
	assert.equal(changedUrl.searchParams.get('job_id'), restored.detail.jobId);
	byId.get('logoutButton').listeners.click();
	await new Promise(resolve => setImmediate(resolve));
	const logoutRequest = fetchCalls.find(call => call.url.endsWith('/api/v1/auth/logout'));
	assert.ok(logoutRequest);
	assert.equal(logoutRequest.options.credentials, 'include');
	assert.equal(authValues.has('realitylens_access_token'), false);
	assert.deepEqual(historyCalls.at(-1), ['redirect', '/']);
});

function response(status, payload) {
	return { status, ok: status >= 200 && status < 300, json: async () => payload, clone() { return response(status, payload); } };
}

test('expired access token refreshes with cookie credentials and retries the original request', async () => {
	const calls = [];
	const context = loadSession(new Map([['realitylens_access_token', 'expired-token']]), {
		fetchImpl: async (url, options) => {
			calls.push({ url, options });
			if (url.endsWith('/auth/refresh')) return response(200, { data: { access_token: 'fresh-token' } });
			if (options.headers.Authorization === 'Bearer expired-token') return response(401, { error: { code: 'not_authenticated' } });
			return response(200, { data: { ok: true } });
		},
	});
	const result = await context.session.fetchAuthenticated('/api/v1/protected', { method: 'GET' });
	assert.equal(result.status, 200);
	assert.equal(calls.filter(call => call.url.endsWith('/auth/refresh')).length, 1);
	const refresh = calls.find(call => call.url.endsWith('/auth/refresh'));
	assert.equal(refresh.options.credentials, 'include');
	assert.equal(refresh.options.headers['X-CSRF-Token'], 'csrf-value');
	assert.equal(context.sessionStorage.getItem('realitylens_access_token'), 'fresh-token');
	assert.deepEqual([...context.sharedStorage.keys()], ['realitylens_access_token']);
});

test('simultaneous expired requests share one refresh operation', async () => {
	let releaseRefresh;
	const refreshGate = new Promise(resolve => { releaseRefresh = resolve; });
	let refreshCalls = 0;
	const context = loadSession(new Map([['realitylens_access_token', 'expired-token']]), {
		fetchImpl: async (url, options) => {
			if (url.endsWith('/auth/refresh')) {
				refreshCalls += 1;
				await refreshGate;
				return response(200, { data: { access_token: 'fresh-token' } });
			}
			return response(options.headers.Authorization === 'Bearer fresh-token' ? 200 : 401, { error: { code: 'not_authenticated' } });
		},
	});
	const first = context.session.fetchAuthenticated('/protected/retry-one');
	const second = context.session.fetchAuthenticated('/protected/retry-two');
	await new Promise(resolve => setImmediate(resolve));
	releaseRefresh();
	const results = await Promise.all([first, second]);
	assert.deepEqual(results.map(item => item.status), [200, 200]);
	assert.equal(refreshCalls, 1);
});

test('temporary refresh network failure preserves the access token and does not redirect', async () => {
	const context = loadSession(new Map([['realitylens_access_token', 'expired-token']]), {
		fetchImpl: async url => {
			if (url.endsWith('/auth/refresh')) throw new Error('temporary network failure');
			return response(401, { error: { code: 'invalid_token' } });
		},
	});
	await assert.rejects(context.session.fetchAuthenticated('/protected'), /Check your connection/);
	assert.equal(context.session.getAccessToken(), 'expired-token');
	assert.deepEqual(context.redirects, []);
});

test('revoked refresh session clears the access token and returns to login', async () => {
	const context = loadSession(new Map([['realitylens_access_token', 'revoked-token']]), {
		fetchImpl: async url => url.endsWith('/auth/refresh')
			? response(401, { error: { code: 'invalid_refresh_session' } })
			: response(401, { error: { code: 'not_authenticated' } }),
	});
	await assert.rejects(context.session.fetchAuthenticated('/protected'), /no longer valid/);
	assert.equal(context.session.getAccessToken(), null);
	assert.deepEqual(context.redirects, ['auth.html']);
});

test('page restoration can recover a session from its HttpOnly refresh cookie', async () => {
	let request;
	const context = loadSession(new Map(), {
		fetchImpl: async (url, options) => { request = { url, options }; return response(200, { data: { access_token: 'restored-token' } }); },
	});
	assert.equal(await context.session.restoreSession(), 'restored-token');
	assert.match(request.url, /\/api\/v1\/auth\/refresh$/);
	assert.equal(request.options.credentials, 'include');
	assert.equal(context.session.getAccessToken(), 'restored-token');
});

test('dashboard detects a replaced session when the previous browser returns to the tab', async () => {
	class Element {
		constructor(dataset = {}) { this.dataset = dataset; this.hidden = false; this.disabled = false; this.classList = { contains: () => false, add() {}, remove() {}, toggle() {} }; this.listeners = {}; this.textContent = ''; this.children = []; }
		append(...items) { this.children.push(...items); }
		replaceChildren(...items) { this.children = [...items]; }
		addEventListener(name, callback) { this.listeners[name] = callback; }
		setAttribute() {}
		removeAttribute() {}
		querySelectorAll() { return []; }
	}
	const byId = new Map();
	const homeNav = new Element({ view: 'home' });
	const analysisNav = new Element({ view: 'new-analysis' });
	const documentEvents = {};
	const document = {
		cookie: 'realitylens_csrf=old-session-csrf', visibilityState: 'visible',
		createElement() { return new Element(); },
		getElementById(id) { if (!byId.has(id)) byId.set(id, new Element()); return byId.get(id); },
		querySelectorAll(selector) { return selector === '.nav a[data-view]' || selector === '.nav a[data-view], .nav a[data-drawer]' ? [homeNav, analysisNav] : []; },
		addEventListener(name, callback) { documentEvents[name] = callback; }, dispatchEvent() {},
	};
	const redirects = [];
	const windowEvents = {};
	const window = {
		REALITYLENS_API_BASE: 'https://realitylens.test',
		location: { pathname: '/dashboard.html', href: 'https://realitylens.test/dashboard.html', replace: path => redirects.push(path) },
		history: { replaceState() {} },
		addEventListener(name, callback) { windowEvents[name] = callback; },
	};
	const values = new Map([['realitylens_access_token', 'revoked-access']]);
	const sessionStorage = { getItem: key => values.get(key) ?? null, setItem: (key, value) => values.set(key, String(value)), removeItem: key => values.delete(key) };
	let userChecks = 0;
	let refreshCalls = 0;
	const fetch = async url => {
		if (url.endsWith('/auth/refresh')) { refreshCalls += 1; return response(401, { error: { code: 'invalid_refresh_session' } }); }
		if (url.includes('/api/v1/analyses?')) return response(200, { data: { items: [], limit: 5, offset: 0 } });
		userChecks += 1;
		if (userChecks > 1) return response(401, { error: { code: 'not_authenticated' } });
		return response(200, { data: { name: 'Test User', email: 'test@example.com', is_verified: true } });
	};
	const matchMedia = () => ({ matches: false });
	let fakeNow = 100000;
	class FakeDate extends Date { static now() { fakeNow += 6000; return fakeNow; } }
	class CustomEvent { constructor(type, options) { this.type = type; this.detail = options.detail; } }
	const context = { window, document, sessionStorage, fetch, matchMedia, CustomEvent, Intl, Date: FakeDate, URL, URLSearchParams, setTimeout, clearTimeout };
	vm.runInNewContext(fs.readFileSync(path.join(frontend, 'scripts/auth-session.js'), 'utf8'), context);
	vm.runInNewContext(fs.readFileSync(path.join(frontend, 'scripts/dashboard.js'), 'utf8'), context);
	await new Promise(resolve => setImmediate(resolve));
	assert.equal(typeof windowEvents.focus, 'function');
	windowEvents.focus();
	await new Promise(resolve => setTimeout(resolve, 10));
	assert.equal(refreshCalls, 1);
	assert.equal(values.has('realitylens_access_token'), false);
	assert.deepEqual(redirects, ['auth.html']);
});
