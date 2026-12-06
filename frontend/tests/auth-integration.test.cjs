const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const frontend = path.resolve(__dirname, '..');

test('Back to home link uses the public landing route instead of index.html', () => {
	const html = fs.readFileSync(path.join(frontend, 'auth.html'), 'utf8');
	assert.match(html, /<a class="back-link" href="\/">Back to home/);
	assert.doesNotMatch(html, /href="index\.html"/);
});

class Element {
	constructor(dataset = {}) {
		this.dataset = dataset; this.hidden = false; this.disabled = false; this.textContent = '';
		this.listeners = {}; this.attributes = {}; this.classList = { toggle() {} };
		this.firstChild = { textContent: '' };
		this.focused = false;
	}
	addEventListener(name, callback) { this.listeners[name] = callback; }
	setAttribute(name, value) { this.attributes[name] = value; }
	focus() { this.focused = true; }
	reset() { this.values = {}; }
	reportValidity() { return true; }
	querySelector(selector) {
		if (selector === 'button[type="submit"]') return this.submitButton || (this.submitButton = new Element());
		if (selector === '[name="password"]') return this.passwordInput || (this.passwordInput = new Element());
		return null;
	}
}

function authHarness(fetchImpl, initialToken = null) {
	const byId = new Map();
	const get = id => { if (!byId.has(id)) byId.set(id, new Element()); return byId.get(id); };
	for (const id of ['authTabs', 'otpEmailLabel', 'otpKicker', 'otpHeading', 'otpPrompt', 'otpSubmitButton', 'otpCode', 'backToRegister', 'resendOtp', 'authError', 'authNotice']) get(id);
	get('otpPrompt').firstChild = { textContent: '' };
	const loginForm = new Element(); loginForm.values = { email: 'person@example.com', password: 'good-password' };
	const registerForm = new Element(); registerForm.values = {};
	const otpForm = new Element(); otpForm.values = { otp: '123456' };
	byId.set('loginForm', loginForm); byId.set('registerForm', registerForm); byId.set('otpForm', otpForm);
	const tabs = [new Element({ view: 'login' }), new Element({ view: 'register' })];
	const panels = [new Element({ panel: 'login' }), new Element({ panel: 'register' }), new Element({ panel: 'otp' })];
	const storage = new Map();
	if (initialToken) storage.set('realitylens_access_token', initialToken);
	const sessionStorage = {
		getItem: key => storage.get(key) ?? null,
		setItem: (key, value) => storage.set(key, String(value)),
		removeItem: key => storage.delete(key),
	};
	const redirects = [];
	const window = {
		REALITYLENS_API_BASE: 'https://realitylens.test',
		location: { pathname: '/auth.html', replace: value => redirects.push(value), assign: value => redirects.push(value) },
		RealityLensAuthSession: {
			getAccessToken: () => sessionStorage.getItem('realitylens_access_token'),
			setAccessToken: token => sessionStorage.setItem('realitylens_access_token', token),
		},
	};
	const document = {
		body: new Element(),
		querySelectorAll(selector) { return selector === '.auth-tab' ? tabs : selector === '[data-panel]' ? panels : selector === '[data-view]' ? tabs : []; },
		getElementById: get,
	};
	class FormDataMock { constructor(form) { this.values = form.values; } get(key) { return this.values[key]; } }
	vm.runInNewContext(fs.readFileSync(path.join(frontend, 'scripts/auth.js'), 'utf8'), {
		window, document, sessionStorage, fetch: fetchImpl, FormData: FormDataMock,
	});
	return { byId, loginForm, otpForm, sessionStorage, redirects, tabs, panels };
}

function jsonResponse(status, data) {
	return { ok: status >= 200 && status < 300, status, json: async () => ({ data }) };
}

async function submit(form) {
	await form.listeners.submit({ preventDefault() {} });
}

test('authentication tabs support arrow, Home and End keyboard navigation', () => {
	const harness = authHarness(async () => jsonResponse(200, { access_token: 'unused' }));
	harness.tabs[0].listeners.keydown({ key: 'ArrowRight', preventDefault() {} });
	assert.equal(harness.tabs[0].attributes['aria-selected'], 'false');
	assert.equal(harness.tabs[1].attributes['aria-selected'], 'true');
	assert.equal(harness.tabs[1].tabIndex, 0);
	assert.equal(harness.tabs[1].focused, true);
	harness.tabs[1].listeners.keydown({ key: 'Home', preventDefault() {} });
	assert.equal(harness.tabs[0].focused, true);
	harness.tabs[0].listeners.keydown({ key: 'End', preventDefault() {} });
	assert.equal(harness.tabs[1].focused, true);
});

test('first login accepts the token response and includes cookies for the backend session', async () => {
	let request;
	const harness = authHarness(async (url, options) => {
		request = { url, options };
		return jsonResponse(200, { access_token: 'first-access', expires_in: 900, user: { id: 'u1' } });
	});
	await submit(harness.loginForm);
	assert.match(request.url, /\/api\/v1\/auth\/login$/);
	assert.equal(request.options.credentials, 'include');
	assert.equal(JSON.parse(request.options.body).email, 'person@example.com');
	assert.equal(harness.sessionStorage.getItem('realitylens_access_token'), 'first-access');
	assert.deepEqual(harness.redirects, ['dashboard.html']);
});

test('second login challenge stays on the auth page and OTP verification replaces the session', async () => {
	const requests = [];
	const harness = authHarness(async (url, options) => {
		requests.push({ url, options });
		return url.endsWith('/login')
			? jsonResponse(202, { status: 'otp_required', challenge_id: 'challenge-1', expires_in: 600 })
			: jsonResponse(200, { access_token: 'replacement-access', expires_in: 900, user: { id: 'u1' } });
	});
	await submit(harness.loginForm);
	assert.equal(harness.panels.find(panel => panel.dataset.panel === 'otp').hidden, false);
	assert.equal(harness.sessionStorage.getItem('realitylens_access_token'), null);
	assert.deepEqual(harness.redirects, []);
	assert.match(harness.byId.get('authNotice').textContent, /remains active until this code is verified/);
	await submit(harness.otpForm);
	assert.match(requests[1].url, /\/api\/v1\/auth\/login\/verify$/);
	assert.deepEqual(JSON.parse(requests[1].options.body), { challenge_id: 'challenge-1', otp: '123456' });
	assert.equal(harness.sessionStorage.getItem('realitylens_access_token'), 'replacement-access');
	assert.deepEqual(harness.redirects, ['dashboard.html']);
});

test('incorrect sign-in OTP stays in verification and does not create a replacement token', async () => {
	const harness = authHarness(async url => url.endsWith('/login')
		? jsonResponse(202, { status: 'otp_required', challenge_id: 'challenge-2', expires_in: 600 })
		: { ok: false, status: 401, json: async () => ({ error: { message: 'Verification code is invalid or expired.' } }) });
	await submit(harness.loginForm);
	await submit(harness.otpForm);
	assert.equal(harness.sessionStorage.getItem('realitylens_access_token'), null);
	assert.match(harness.byId.get('authError').textContent, /invalid or expired/);
	assert.deepEqual(harness.redirects, []);
});
